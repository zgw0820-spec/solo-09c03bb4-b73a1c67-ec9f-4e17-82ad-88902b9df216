"""Unit tests for the batch dispatch decision loop and reuse guard.

Hermetic: the Git tree comparator is injected as a fake so the race / watermark
semantics are deterministic without a source repository.  The real Git tree
comparison is exercised end-to-end by scripts/self_test.py (T7/T8).

Run from the repository root::

    PYTHONPATH=.pydeps:. python3 -m unittest tests.test_dispatch -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if (ROOT / ".pydeps").exists() and str(ROOT / ".pydeps") not in sys.path:
    sys.path.insert(0, str(ROOT / ".pydeps"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.dispatch import (  # noqa: E402
    DECISION_DISPATCH,
    DECISION_REUSE,
    DECISION_SKIPPED,
    decide_line,
    run_dispatch,
)
from app.models import DispatchRequest  # noqa: E402
from app.store import Store  # noqa: E402

O_SHA = "d07cfde823953cfbac1116bac2111f43ad7efbe9"
T_SHA = "b8b6eff7ada3e07a3e94264cf8f3b9f8365cfdce"
WEB = "components/web-console"
AGENT = "components/agent"


def equal_comp(orig: str, path: str, target: str, tree: str = "tree-oid-1") -> dict:
    return {
        "status": "equal",
        "tree_equal": True,
        "original_sha": orig,
        "target_sha": target,
        "path": path,
        "original_tree": tree,
        "target_tree": tree,
        "detail": "identical",
    }


def changed_comp(orig: str, path: str, target: str) -> dict:
    return {
        "status": "changed",
        "tree_equal": False,
        "original_sha": orig,
        "target_sha": target,
        "path": path,
        "original_tree": "old-tree",
        "target_tree": "new-tree",
        "detail": "changed",
    }


def missing_target_comp(orig: str, path: str, target: str) -> dict:
    return {
        "status": "target_directory_missing",
        "tree_equal": False,
        "original_sha": orig,
        "target_sha": target,
        "path": path,
        "original_tree": "old-tree",
        "target_tree": None,
        "detail": "gone at target",
    }


class TestDispatchRequest(unittest.TestCase):
    def test_primary_shape_and_full_sha(self):
        req = DispatchRequest.model_validate({
            "sha": T_SHA.upper(),
            "lines": ["line-a", {"line_id": "line-b"}, "line-a"],
        })
        self.assertEqual(req.sha, T_SHA)  # lower-cased
        self.assertEqual([item.line_id for item in req.lines], ["line-a", "line-b"])

    def test_aliases_and_comma_string(self):
        req = DispatchRequest.model_validate({
            "target_sha": T_SHA,
            "line_ids": "x-one, x-two",
        })
        self.assertEqual(req.sha, T_SHA)
        self.assertEqual([i.line_id for i in req.lines], ["x-one", "x-two"])

    def test_alias_objects_accept_line_keys(self):
        req = DispatchRequest.model_validate({
            "commit_sha": T_SHA,
            "build_lines": [{"build_line": "bl-1"}, {"line": "bl-2"}],
        })
        self.assertEqual([i.line_id for i in req.lines], ["bl-1", "bl-2"])

    def test_short_sha_rejected(self):
        with self.assertRaises(Exception):
            DispatchRequest.model_validate({"sha": "d07cfde82395", "lines": ["a"]})

    def test_empty_lines_rejected(self):
        with self.assertRaises(Exception):
            DispatchRequest.model_validate({"sha": T_SHA, "lines": []})
        with self.assertRaises(Exception):
            DispatchRequest.model_validate({"sha": T_SHA, "lines": ["bad/line"]})


class TestReuseGuardPublishCas(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "state")

    def tearDown(self):
        self._tmp.cleanup()

    def _publication(self, job: dict, sha: str, path: str = WEB) -> dict:
        return {
            "job_id": job["id"], "line_id": job["line_id"], "seq": job["seq"],
            "sha": sha, "path": path,
            "archive_path": f"/tmp/{job['id']}.tar.gz",
            "archive_name": f"{job['id']}.tar.gz",
            "archive_size": 1, "archive_sha256": "a" * 64,
        }

    def _published_line(self, line_id: str = "L", sha: str = O_SHA, path: str = WEB):
        job = self.store.create_job(line_id=line_id, sha=sha, path=path, delay_seconds=0)
        outcome = self.store.publish(job["id"], self._publication(job, sha, path))
        self.assertEqual(outcome, "published")
        return job

    def test_guard_blocks_pre_confirmation_job_then_later_job_publishes(self):
        pinned = self._published_line()  # seq 1, current = pinned

        # Accepted before the reuse confirmation, still unpublished.
        earlier = self.store.create_job(line_id="L", sha=O_SHA, path=WEB, delay_seconds=0)
        self.assertEqual(earlier["seq"], 2)

        verdict = self.store.confirm_reuse(
            "L",
            expected_job_id=pinned["id"],
            expected_seq=1,
            guard={"target_sha": T_SHA, "original_sha": O_SHA, "path": WEB,
                   "original_tree": "t1", "target_tree": "t1", "tree_equal": True},
        )
        self.assertFalse(verdict["changed"])
        self.assertEqual(verdict["guard"]["accepted_seq_watermark"], 2)

        # The earlier in-flight job finishes and tries to publish.
        outcome = self.store.publish(earlier["id"], self._publication(earlier, O_SHA))
        self.assertEqual(outcome, "blocked_by_reuse")
        blocked = self.store.get_job(earlier["id"])
        self.assertEqual(blocked["status"], "superseded")
        self.assertFalse(blocked["published"])
        self.assertEqual(blocked["publish_block_reason"], "reuse_guard")

        # Pinned copy remains current.
        line = self.store.get_line("L")
        self.assertEqual(line["current"]["job_id"], pinned["id"])

        # A job accepted AFTER confirmation (seq 3) follows the original rules.
        later = self.store.create_job(line_id="L", sha=T_SHA, path=WEB, delay_seconds=0)
        self.assertEqual(later["seq"], 3)
        outcome = self.store.publish(later["id"], self._publication(later, T_SHA))
        self.assertEqual(outcome, "published")
        self.assertEqual(self.store.get_line("L")["current"]["job_id"], later["id"])

    def test_confirm_reuse_detects_pointer_replacement(self):
        first = self._published_line()
        replacement = self.store.create_job(line_id="L", sha=T_SHA, path=WEB, delay_seconds=0)
        self.store.publish(replacement["id"], self._publication(replacement, T_SHA))

        verdict = self.store.confirm_reuse(
            "L", expected_job_id=first["id"], expected_seq=1,
            guard={"target_sha": T_SHA, "original_sha": O_SHA, "path": WEB,
                   "original_tree": "t", "target_tree": "t", "tree_equal": True},
        )
        self.assertTrue(verdict["changed"])
        self.assertEqual(verdict["current"]["job_id"], replacement["id"])

    def test_seq_cas_precedes_guard_when_current_moved_higher(self):
        pinned = self._published_line()  # L seq 1, current = pinned
        earlier = self.store.create_job(line_id="L", sha=O_SHA, path=WEB, delay_seconds=0)  # seq 2
        self.store.confirm_reuse(
            "L",
            expected_job_id=pinned["id"], expected_seq=1,
            guard={"target_sha": T_SHA, "original_sha": O_SHA, "path": WEB,
                   "original_tree": "t", "target_tree": "t", "tree_equal": True},
        )  # watermark = 2

        # A post-confirmation job (seq 3) is accepted and publishes first.
        later = self.store.create_job(line_id="L", sha=T_SHA, path=WEB, delay_seconds=0)
        self.assertEqual(self.store.publish(later["id"], self._publication(later, T_SHA)), "published")

        # The earlier job now loses to the higher-seq current via the ordinary
        # CAS branch (plain superseded), and the pointer stays on `later`.
        outcome = self.store.publish(earlier["id"], self._publication(earlier, O_SHA))
        self.assertEqual(outcome, "superseded")
        blocked_job = self.store.get_job(earlier["id"])
        self.assertNotEqual(blocked_job.get("publish_block_reason"), "reuse_guard")
        self.assertEqual(self.store.get_line("L")["current"]["job_id"], later["id"])


class TestDecideLineLoop(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "state")
        self.submitted: list[str] = []

    def tearDown(self):
        self._tmp.cleanup()

    def _pub(self, job: dict, sha: str, path: str = WEB) -> dict:
        return {
            "job_id": job["id"], "line_id": job["line_id"], "seq": job["seq"],
            "sha": sha, "path": path, "archive_path": f"/tmp/{job['id']}.tar.gz",
            "archive_name": f"{job['id']}.tar.gz", "archive_size": 1,
            "archive_sha256": "b" * 64,
        }

    def _seed_current(self, line_id: str = "L", sha: str = O_SHA, path: str = WEB) -> dict:
        job = self.store.create_job(line_id=line_id, sha=sha, path=path, delay_seconds=0)
        assert self.store.publish(job["id"], self._pub(job, sha, path)) == "published"
        return job

    def test_equal_trees_returns_original_job_and_guard(self):
        current = self._seed_current()
        result = decide_line(
            self.store, self.submitted.append, "L", T_SHA,
            comparator=equal_comp, max_rejudge=3,
        )
        self.assertEqual(result["decision"], DECISION_REUSE)
        self.assertTrue(result["reusable"])
        self.assertEqual(result["job_id"], current["id"])
        self.assertEqual(result["original_sha"], O_SHA)
        self.assertTrue(result["tree_equal"])
        self.assertEqual(result["reuse_guard"]["accepted_seq_watermark"], 1)
        self.assertEqual(self.submitted, [])  # no new preparation job

    def test_replacement_during_comparison_triggers_rejudge(self):
        first = self._seed_current(sha=O_SHA)
        calls: list[tuple[str, str]] = []

        def comparator(orig: str, path: str, target: str) -> dict:
            calls.append((orig, path))
            if len(calls) == 1:
                # The current copy is replaced while the comparison is running.
                replacement = self.store.create_job(
                    line_id="L", sha=T_SHA, path=WEB, delay_seconds=0,
                )
                self.assertEqual(
                    self.store.publish(replacement["id"], self._pub(replacement, T_SHA)),
                    "published",
                )
                return equal_comp(orig, path, target, tree="tree-at-O")
            return equal_comp(orig, path, target, tree="tree-at-T")

        result = decide_line(
            self.store, self.submitted.append, "L", T_SHA,
            comparator=comparator, max_rejudge=3,
        )
        self.assertEqual(result["decision"], DECISION_REUSE, result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], O_SHA)       # first judgement used old copy
        self.assertEqual(calls[1][0], T_SHA)       # re-judged against new copy
        self.assertEqual(result["job_id"], self.store.get_line("L")["current"]["job_id"])
        self.assertEqual(result["job_id"], self.store.lines["L"]["reuse_guard"]["pinned_job_id"])
        self.assertEqual(self.submitted, [])

    def test_changed_trees_dispatches_prepare_job_with_current_path(self):
        current = self._seed_current(path=AGENT)
        result = decide_line(
            self.store, self.submitted.append, "L", T_SHA,
            comparator=changed_comp, max_rejudge=3,
        )
        self.assertEqual(result["decision"], DECISION_DISPATCH, result)
        self.assertFalse(result["reusable"])
        self.assertEqual(result["original_job_id"], current["id"])
        self.assertNotEqual(result["job_id"], current["id"])
        self.assertEqual(result["path"], AGENT)
        self.assertFalse(result["tree_equal"])
        self.assertEqual(self.submitted, [result["job_id"]])
        job = self.store.get_job(result["job_id"])
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["sha"], T_SHA)
        self.assertEqual(job["path"], AGENT)
        self.assertEqual(job["line_id"], "L")

    def test_missing_current_copy_reports_reason_only(self):
        result = decide_line(
            self.store, self.submitted.append, "never-line", T_SHA,
            comparator=equal_comp, max_rejudge=3,
        )
        self.assertEqual(result["decision"], DECISION_SKIPPED)
        self.assertEqual(result["reason"], "no_current_copy")
        self.assertEqual(self.submitted, [])

    def test_missing_target_directory_reports_reason(self):
        self._seed_current()
        result = decide_line(
            self.store, self.submitted.append, "L", T_SHA,
            comparator=missing_target_comp, max_rejudge=3,
        )
        self.assertEqual(result["decision"], DECISION_SKIPPED)
        self.assertEqual(result["reason"], "target_directory_missing")
        self.assertEqual(self.submitted, [])
        # Current untouched and no guard installed for a skipped line.
        self.assertNotIn("reuse_guard", self.store.get_line("L"))

    def test_comparator_exception_becomes_error_result(self):
        self._seed_current()

        def boom(orig: str, path: str, target: str) -> dict:
            raise RuntimeError("git blew up")

        result = decide_line(
            self.store, self.submitted.append, "L", T_SHA,
            comparator=boom, max_rejudge=3,
        )
        self.assertEqual(result["decision"], "error")
        self.assertEqual(result["reason"], "tree_compare_failed")
        self.assertIn("git blew up", result["detail"])


class TestRunDispatchBatch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "state")
        self.submitted: list[str] = []
        for line_id, sha, path in (
            ("batch-web", O_SHA, WEB),
            ("batch-agent", O_SHA, AGENT),
        ):
            job = self.store.create_job(line_id=line_id, sha=sha, path=path, delay_seconds=0)
            pub = {
                "job_id": job["id"], "line_id": line_id, "seq": job["seq"],
                "sha": sha, "path": path, "archive_path": f"/tmp/{job['id']}.tar.gz",
                "archive_name": f"{job['id']}.tar.gz", "archive_size": 1,
                "archive_sha256": "c" * 64,
            }
            self.store.publish(job["id"], pub)

    def tearDown(self):
        self._tmp.cleanup()

    def test_batch_mixes_reuse_dispatch_and_skip_in_request_order(self):
        def comparator(orig: str, path: str, target: str) -> dict:
            if path == AGENT:
                return changed_comp(orig, path, target)
            return equal_comp(orig, path, target)

        batch = run_dispatch(
            self.store, self.submitted.append, T_SHA,
            ["batch-web", "batch-agent", "batch-gone"],
            comparator=comparator,
        )
        self.assertEqual(batch["target_sha"], T_SHA)
        self.assertEqual(batch["total"], 3)
        self.assertEqual(batch["summary"], {"reuse": 1, "dispatch": 1, "skipped": 1, "error": 0})
        by_line = {r["line_id"]: r for r in batch["results"]}
        self.assertEqual([r["line_id"] for r in batch["results"]],
                         ["batch-web", "batch-agent", "batch-gone"])
        self.assertEqual(by_line["batch-web"]["decision"], DECISION_REUSE)
        self.assertEqual(by_line["batch-agent"]["decision"], DECISION_DISPATCH)
        self.assertEqual(by_line["batch-agent"]["job_id"], self.submitted[0])
        self.assertEqual(by_line["batch-gone"]["reason"], "no_current_copy")
        # The dispatched job is a real queued store job for the target SHA.
        new_job = self.store.get_job(by_line["batch-agent"]["job_id"])
        self.assertEqual(new_job["sha"], T_SHA)
        self.assertEqual(new_job["path"], AGENT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
