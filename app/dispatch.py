"""Batch dispatch for the post-monorepo-merge reuse question.

The on-call operator posts one target commit (full SHA) and a list of build
lines.  For every line that depends only on the contents of one component
directory we answer whether that line must re-prepare its source:

* the directory tree used by the line's **current published copy** (recorded
  in the current pointer as ``sha`` + ``path``) is compared between the
  copy's original commit O and the requested target commit T (Git tree OID
  equality via :func:`app.gitops.compare_directory_trees`);
* equal trees  -> the current copy already contains exactly the target
  directory contents: the response carries the **original job id**, and a
  reuse guard is installed so jobs accepted before this confirmation cannot
  replace that pinned copy (see :meth:`app.store.Store.confirm_reuse` and
  the guard branch of :meth:`app.store.Store.publish`);
* different trees -> the ordinary preparation flow is started for
  ``(T, current path)`` and the response carries the **new job id**;
* no current copy, missing target directory (or other unclassifiable tree
  situation) -> the line gets a per-line reason and nothing is dispatched;
  every other line is still processed.

Concurrency / race rules implemented here:

* Lines are decided on a small thread pool: a slow comparison for one line
  never blocks another line's acceptance or publication (those use the store
  lock only for short state mutations and the worker pool for preparation).
* The Git comparison runs lock-free (the cache sync has its own serialized
  lock inside gitops).  After comparing we atomically re-validate the
  current pointer while committing the reuse guard.  If the copy was replaced
  during the comparison, the line is re-judged against the new copy.
* The reuse guard's acceptance watermark is allocated inside the same store
  lock that linearizes job acceptance, so "accepted before confirmation" is
  exact; later jobs (higher seq) keep the original publish CAS rules.
"""

from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Sequence

from . import gitops
from .config import settings
from .store import Store, utc_now_iso

log = logging.getLogger("prep.dispatch")

# Per-line decision outcomes.
DECISION_REUSE = "reuse"
DECISION_DISPATCH = "dispatch"
DECISION_SKIPPED = "skipped"
DECISION_ERROR = "error"

# Reasons for a ``skipped`` / ``error`` line result.
REASON_NO_CURRENT_COPY = "no_current_copy"
REASON_CURRENT_RECORD_INVALID = "current_record_invalid"
REASON_TARGET_MISSING = gitops.TARGET_DIRECTORY_MISSING
REASON_TARGET_NOT_DIR = gitops.TARGET_PATH_NOT_DIRECTORY
REASON_ORIGINAL_MISSING = gitops.ORIGINAL_PATH_MISSING
REASON_ORIGINAL_NOT_DIR = gitops.ORIGINAL_PATH_NOT_DIRECTORY
REASON_TREE_CHANGED = gitops.TREE_CHANGED
REASON_CURRENT_RACING = "current_copy_replaced_repeatedly"
REASON_COMPARE_FAILED = "tree_compare_failed"

_SKIP_REASONS = {
    gitops.TARGET_DIRECTORY_MISSING: "target_directory_missing",
    gitops.TARGET_PATH_NOT_DIRECTORY: "target_path_not_directory",
    gitops.ORIGINAL_PATH_MISSING: "original_directory_missing",
    gitops.ORIGINAL_PATH_NOT_DIRECTORY: "original_path_not_directory",
}

Comparator = Callable[[str, str, str], dict[str, Any]]
Submitter = Callable[[str], None]


def _line_result(line_id: str, decision: str, **fields: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"line_id": line_id, "decision": decision}
    result.update(fields)
    return result


def decide_line(
    store: Store,
    submit: Submitter,
    line_id: str,
    target_sha: str,
    *,
    comparator: Comparator | None = None,
    max_rejudge: int | None = None,
) -> dict[str, Any]:
    """Decide one build line, implementing the replace-during-compare re-judge.

    ``comparator`` is injectable for deterministic unit tests; production uses
    :func:`app.gitops.compare_directory_trees`.  ``submit`` enqueues a newly
    created preparation job on the worker pool.
    """
    compare = comparator or gitops.compare_directory_trees
    attempts = 0
    max_attempts = max(1, max_rejudge or settings.dispatch_max_rejudge + 1)

    while True:
        attempts += 1
        line = store.get_line(line_id)
        current = (line or {}).get("current")
        if not current:
            return _line_result(
                line_id,
                DECISION_SKIPPED,
                reason=REASON_NO_CURRENT_COPY,
                detail=(
                    f"build line {line_id!r} has no published current copy; "
                    "call POST /api/v1/prepare for this line before dispatching"
                ),
            )

        expected_job_id = current.get("job_id")
        expected_seq = int(current.get("seq") or 0)
        original_sha = current.get("sha") or current.get("requested_sha") or ""
        path = current.get("path") or ""
        if not expected_job_id or not original_sha:
            return _line_result(
                line_id,
                DECISION_SKIPPED,
                reason=REASON_CURRENT_RECORD_INVALID,
                detail="current pointer is missing job_id or source SHA; cannot compare trees",
                current=current,
            )

        try:
            comp = compare(original_sha, path, target_sha)
        except Exception as exc:  # noqa: BLE001 - one line's git failure must not abort the batch
            log.warning("dispatch line=%s tree comparison failed: %s", line_id, exc)
            return _line_result(
                line_id,
                DECISION_ERROR,
                reason=REASON_COMPARE_FAILED,
                detail=f"{type(exc).__name__}: {str(exc)[:800]}",
                original_sha=original_sha,
                path=path,
                target_sha=target_sha,
            )

        comp_status = comp.get("status")
        if comp_status in _SKIP_REASONS:
            return _line_result(
                line_id,
                DECISION_SKIPPED,
                reason=_SKIP_REASONS[comp_status],
                detail=comp.get("detail"),
                path=comp.get("path", path),
                original_sha=comp.get("original_sha", original_sha),
                target_sha=comp.get("target_sha", target_sha),
                original_tree=comp.get("original_tree"),
                target_tree=comp.get("target_tree"),
            )

        if comp_status == gitops.TREE_CHANGED or not comp.get("tree_equal"):
            # Directory contents differ: follow the normal preparation flow,
            # using the exact directory the current copy was built from.
            if not store.current_matches(line_id, expected_job_id, expected_seq):
                if attempts >= max_attempts:
                    return _line_result(
                        line_id, DECISION_ERROR, reason=REASON_CURRENT_RACING,
                        detail="current copy kept being replaced during re-judgement",
                        path=path, target_sha=target_sha,
                    )
                log.info(
                    "dispatch line=%s current %s was replaced during comparison; re-judging",
                    line_id, expected_job_id,
                )
                continue

            job = store.create_job(
                line_id=line_id,
                sha=comp["target_sha"],
                path=comp.get("path") or path,
                delay_seconds=0.0,
            )
            submit(job["id"])
            log.info(
                "dispatch line=%s CHANGED tree %s->%s; dispatched new job=%s seq=%s",
                line_id, str(comp.get("original_tree", ""))[:12],
                str(comp.get("target_tree", ""))[:12], job["id"], job["seq"],
            )
            return _line_result(
                line_id,
                DECISION_DISPATCH,
                reusable=False,
                reason=REASON_TREE_CHANGED,
                detail=comp.get("detail"),
                job_id=job["id"],
                job_seq=int(job["seq"]),
                job_status=job["status"],
                job_url=f"/api/v1/jobs/{job['id']}",
                original_job_id=expected_job_id,
                original_seq=expected_seq,
                original_sha=comp.get("original_sha", original_sha),
                target_sha=comp.get("target_sha", target_sha),
                path=comp.get("path", path),
                original_tree=comp.get("original_tree"),
                target_tree=comp.get("target_tree"),
                tree_equal=False,
            )

        # Equal trees: atomically re-validate the pointer and commit the reuse
        # guard with the acceptance watermark.  If the pointer moved while we
        # were comparing, re-judge against the new copy.
        guard_payload = {
            "target_sha": comp["target_sha"],
            "original_sha": comp["original_sha"],
            "path": comp.get("path", path),
            "original_tree": comp["original_tree"],
            "target_tree": comp["target_tree"],
            "tree_equal": True,
        }
        verdict = store.confirm_reuse(
            line_id,
            expected_job_id=expected_job_id,
            expected_seq=expected_seq,
            guard=guard_payload,
        )
        if verdict.get("changed"):
            if attempts >= max_attempts:
                return _line_result(
                    line_id, DECISION_ERROR, reason=REASON_CURRENT_RACING,
                    detail="current copy kept being replaced before reuse confirmation",
                    path=path, target_sha=target_sha,
                )
            log.info(
                "dispatch line=%s current was replaced before reuse confirmation; re-judging",
                line_id,
            )
            continue

        guard = verdict["guard"]
        log.info(
            "dispatch line=%s REUSE job=%s (seq=%s) tree=%s watermark=%s",
            line_id, expected_job_id, expected_seq,
            str(comp.get("target_tree", ""))[:12],
            guard.get("accepted_seq_watermark"),
        )
        return _line_result(
            line_id,
            DECISION_REUSE,
            reusable=True,
            reason="directory_tree_identical",
            detail=comp.get("detail"),
            job_id=expected_job_id,
            job_seq=expected_seq,
            job_url=f"/api/v1/jobs/{expected_job_id}",
            current_download_url=f"/api/v1/lines/{line_id}/current/download",
            original_sha=comp.get("original_sha", original_sha),
            target_sha=comp.get("target_sha", target_sha),
            path=comp.get("path", path),
            original_tree=comp.get("original_tree"),
            target_tree=comp.get("target_tree"),
            tree_equal=True,
            reuse_guard={
                "pinned_job_id": guard["pinned_job_id"],
                "pinned_seq": guard["pinned_seq"],
                "accepted_seq_watermark": guard["accepted_seq_watermark"],
                "confirmed_at": guard["confirmed_at"],
            },
        )


def run_dispatch(
    store: Store,
    submit: Submitter,
    target_sha: str,
    line_ids: Sequence[str],
    *,
    comparator: Comparator | None = None,
) -> dict[str, Any]:
    """Decide every line in ``line_ids`` concurrently and assemble the batch."""
    batch_id = "disp_" + uuid.uuid4().hex[:16]
    started_at = utc_now_iso()
    unique_lines = list(dict.fromkeys(line_ids))
    workers = max(1, min(len(unique_lines), settings.dispatch_concurrency))

    results_by_line: dict[str, dict[str, Any]] = {}
    results_lock = threading.Lock()

    def _work(line_id: str) -> None:
        try:
            result = decide_line(store, submit, line_id, target_sha, comparator=comparator)
        except Exception as exc:  # noqa: BLE001 - defensive: batch stays alive
            log.exception("dispatch line=%s crashed", line_id)
            result = _line_result(
                line_id, DECISION_ERROR, reason=REASON_COMPARE_FAILED,
                detail=f"{type(exc).__name__}: {str(exc)[:800]}",
            )
        with results_lock:
            results_by_line[line_id] = result

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dispatch-line") as pool:
        futures = [pool.submit(_work, line_id) for line_id in unique_lines]
        for future in futures:
            future.result()  # _work already captures all exceptions

    results = [results_by_line[line_id] for line_id in unique_lines]
    summary = {DECISION_REUSE: 0, DECISION_DISPATCH: 0, DECISION_SKIPPED: 0, DECISION_ERROR: 0}
    for result in results:
        summary[result["decision"]] = summary.get(result["decision"], 0) + 1

    log.info(
        "dispatch batch=%s target=%s lines=%d summary=%s",
        batch_id, target_sha[:12], len(unique_lines), summary,
    )
    return {
        "batch_id": batch_id,
        "received_at": started_at,
        "completed_at": utc_now_iso(),
        "target_sha": target_sha,
        "total": len(results),
        "summary": summary,
        "results": results,
    }
