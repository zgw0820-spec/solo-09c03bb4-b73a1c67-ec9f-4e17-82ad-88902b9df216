#!/usr/bin/env python3
"""End-to-end batch dispatch demonstration against a running service.

Scenario (the post-monorepo-merge question from the on-call desk):

  * The bundled local monorepo has a pre-merge original commit O = HEAD~1
    (tag v1.0.0, d07cfde...) and a post-merge target commit T = HEAD
    (b8b6eff...).  At T:
      - components/web-console directory tree is byte-identical to O
        (tree OID ec2e335... on both sides)  -> REUSE the original job;
      - components/agent directory tree changed (agent v3)              ->
        DISPATCH a normal preparation job at T and return its new job id;
      - components/data-pipeline was retired                           ->
        the line gets reason target_directory_missing only;
      - a line that never had a current copy                           ->
        reason no_current_copy only.
  * While the batch is decided, a slow job for the reuse line was accepted
    just before the dispatch confirmation; the reuse guard must block that
    earlier job from replacing the pinned copy.  A job accepted AFTER the
    confirmation is then published under the original CAS rules.

The script drives the HTTP API with the Python standard library only and uses
the local Git repository solely to resolve the SHAs / expected tree OIDs.

Usage:
    python3 scripts/demo_dispatch.py [BASE_URL]
    BASE_URL defaults to http://127.0.0.1:8080 (docker compose mapping).

Environment:
    DISPATCH_DEMO_DELAY  seconds for the pre-confirmation slow job (default 7)
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_REPO = ROOT / "source-repo"

WEB = "components/web-console"
AGENT = "components/agent"
PIPELINE = "components/data-pipeline"

WEB_LINE = "dispatch-demo-web"
AGENT_LINE = "dispatch-demo-agent"
GONE_LINE = "dispatch-demo-gone"
EMPTY_LINE = "dispatch-demo-empty"

TERMINAL = {"succeeded", "failed", "superseded"}


class DemoFailure(Exception):
    pass


def call(base: str, method: str, path: str, body: dict | None = None,
         timeout: int = 330) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json"}, method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
        except Exception:  # noqa: BLE001
            payload = {}
        return exc.code, payload


def wait_job(base: str, job_id: str, timeout: int = 240) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, job = call(base, "GET", f"/api/v1/jobs/{job_id}", timeout=30)
        if status == 200 and job.get("status") in TERMINAL:
            return job
        time.sleep(0.3)
    raise DemoFailure(f"job {job_id} did not reach a terminal state in {timeout}s")


def prepare_wait(base: str, line: str, sha: str, path: str) -> dict:
    status, resp = call(base, "POST", "/api/v1/prepare", {
        "line_id": line, "sha": sha, "path": path,
        "wait": True, "wait_timeout": 300,
    })
    if status != 200 or resp.get("status") != "succeeded":
        raise DemoFailure(f"baseline prepare for {line} failed: status={status} resp={str(resp)[:500]}")
    return resp


def git(args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=str(SOURCE_REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, check=False,
    )
    if proc.returncode != 0:
        raise DemoFailure(f"git {' '.join(args)} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def tree_oid(sha: str, path: str) -> str | None:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "rev-parse", "--verify", "--quiet", f"{sha}:{path}"],
        cwd=str(SOURCE_REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return proc.stdout.strip() or None


def download_bytes(base: str, path: str) -> bytes:
    req = urllib.request.Request(base + path)
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def http_status(base: str, path: str, timeout: int = 60) -> int:
    """Status code for endpoints that return binary (gzip) payloads."""
    req = urllib.request.Request(base + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1)
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main() -> int:
    base = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8080")).rstrip("/")
    delay = float(os.environ.get("DISPATCH_DEMO_DELAY", "7"))
    failures: list[str] = []

    def expect(name: str, ok: bool, detail: str = "") -> None:
        print(f"    [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(f"{name}: {detail}")

    print("=" * 72)
    print(" Batch dispatch demonstration (monorepo merge reuse decision)")
    print(f" BASE_URL = {base}")
    print(f" SOURCE   = {SOURCE_REPO}")
    print("=" * 72)

    try:
        status, health = call(base, "GET", "/healthz", timeout=10)
        if status != 200:
            raise DemoFailure(f"health status {status}")
        print(f"[0] service ok; cache status={health.get('cache', {}).get('status')} "
              f"filter={health.get('cache', {}).get('partial_clone_filter')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[0] cannot reach service at {base}: {exc}\n"
              "    Start it with: docker compose up --build   (then rerun this script)")
        return 2

    target_sha = git(["rev-parse", "HEAD"])
    original_sha = git(["rev-parse", "HEAD~1"])
    print(f"[0] target commit  T (HEAD)   = {target_sha}")
    print(f"    original commit O (HEAD~1)= {original_sha}  (tag v1.0.0)")
    print(f"    tree {WEB:28s} O={tree_oid(original_sha, WEB)[:12]} T={tree_oid(target_sha, WEB)[:12]}")
    print(f"    tree {AGENT:28s} O={tree_oid(original_sha, AGENT)[:12]} T={tree_oid(target_sha, AGENT)[:12]}")
    print(f"    tree {PIPELINE:28s} O={tree_oid(original_sha, PIPELINE)[:12]} "
          f"T={tree_oid(target_sha, PIPELINE) or '<missing>'}")

    # ------------------------------------------------------------------ phase 1
    print("\n[1] Publish the current copies at the ORIGINAL commit O ...")
    web0 = prepare_wait(base, WEB_LINE, original_sha, WEB)
    agent0 = prepare_wait(base, AGENT_LINE, original_sha, AGENT)
    gone0 = prepare_wait(base, GONE_LINE, original_sha, PIPELINE)
    web_job = web0["job_id"]
    agent_old_job = agent0["job_id"]
    print(f"    {WEB_LINE:24s} current job {web_job} (seq={web0.get('seq')})")
    print(f"    {AGENT_LINE:24s} current job {agent_old_job} (seq={agent0.get('seq')})")
    print(f"    {GONE_LINE:24s} current job {gone0['job_id']} (seq={gone0.get('seq')})")
    print(f"    {EMPTY_LINE:24s} has no copy on purpose")

    # ------------------------------------------------------------------ phase 2
    print(f"\n[2] Accept a slow job for the web line BEFORE the reuse confirmation "
          f"(delay={delay:g}s) ...")
    status, slow = call(base, "POST", "/api/v1/prepare", {
        "line_id": WEB_LINE, "sha": original_sha, "path": WEB, "delay_seconds": delay,
    })
    if status != 202:
        raise DemoFailure(f"slow web job acceptance failed: {status} {slow}")
    slow_job_id = slow["job_id"]
    slow_seq = int(slow["seq"])
    print(f"    slow job accepted: {slow_job_id} seq={slow_seq} (status={slow['status']})")

    # ------------------------------------------------------------------ phase 3
    print("\n[3] POST /api/v1/dispatch with the full target SHA and the 4-line list ...")
    t0 = time.time()
    status, batch = call(base, "POST", "/api/v1/dispatch", {
        "sha": target_sha,
        "lines": [WEB_LINE, AGENT_LINE, GONE_LINE, EMPTY_LINE],
    }, timeout=120)
    elapsed = time.time() - t0
    if status != 200:
        raise DemoFailure(f"dispatch failed: status={status} body={str(batch)[:600]}")
    print(f"    batch_id={batch.get('batch_id')}  decided in {elapsed:.2f}s  "
          f"summary={batch.get('summary')}")
    by_line = {r["line_id"]: r for r in batch.get("results", [])}
    for line_id in (WEB_LINE, AGENT_LINE, GONE_LINE, EMPTY_LINE):
        r = by_line.get(line_id, {})
        if r.get("decision") == "reuse":
            print(f"    - {line_id:24s} REUSE   original job={r.get('job_id')} "
                  f"tree={str(r.get('target_tree'))[:12]} guard_wm="
                  f"{(r.get('reuse_guard') or {}).get('accepted_seq_watermark')}")
        elif r.get("decision") == "dispatch":
            print(f"    - {line_id:24s} DISPATCH new job={r.get('job_id')} seq={r.get('job_seq')} "
                  f"tree {str(r.get('original_tree'))[:12]} -> {str(r.get('target_tree'))[:12]}")
        else:
            print(f"    - {line_id:24s} {r.get('decision').upper():8s} reason={r.get('reason')}")

    rw = by_line[WEB_LINE]
    ra = by_line[AGENT_LINE]
    rg = by_line[GONE_LINE]
    re_empty = by_line[EMPTY_LINE]

    print("\n[4] Verify the batch decisions ...")
    expect("web line decision=reuse", rw.get("decision") == "reuse")
    expect("web returns the ORIGINAL job number", rw.get("job_id") == web_job,
           f"api={rw.get('job_id')} expected={web_job}")
    expect("web tree equal and matches local git",
           rw.get("tree_equal") is True
           and rw.get("original_tree") == tree_oid(original_sha, WEB)
           and rw.get("target_tree") == tree_oid(target_sha, WEB))
    expect("web guard watermark covers the slow pre-confirmation job",
           (rw.get("reuse_guard") or {}).get("accepted_seq_watermark") == slow_seq,
           f"guard={(rw.get('reuse_guard') or {}).get('accepted_seq_watermark')} slow_seq={slow_seq}")

    expect("agent line decision=dispatch", ra.get("decision") == "dispatch")
    agent_new_job = ra.get("job_id")
    expect("agent returns a NEW job number (not the old one)",
           bool(agent_new_job) and agent_new_job != agent_old_job
           and ra.get("original_job_id") == agent_old_job)
    expect("agent tree changed and matches local git",
           ra.get("tree_equal") is False
           and ra.get("original_tree") == tree_oid(original_sha, AGENT)
           and ra.get("target_tree") == tree_oid(target_sha, AGENT))

    expect("retired-pipeline line skipped with target_directory_missing",
           rg.get("decision") == "skipped" and rg.get("reason") == "target_directory_missing")
    expect("never-prepared line skipped with no_current_copy",
           re_empty.get("decision") == "skipped" and re_empty.get("reason") == "no_current_copy")

    # ------------------------------------------------------------------ phase 4
    print("\n[5] Wait for the dispatched agent job (normal preparation flow) ...")
    agent_job = wait_job(base, agent_new_job)
    print(f"    new agent job terminal: {agent_job.get('status')} published={agent_job.get('published')}")
    expect("dispatched agent job succeeded", agent_job.get("status") == "succeeded",
           agent_job.get("error") or "")
    _s, cur_agent = call(base, "GET", f"/api/v1/lines/{AGENT_LINE}/current")
    ca = cur_agent.get("current") or {}
    expect("agent current pointer is the new job at T",
           ca.get("job_id") == agent_new_job and ca.get("sha") == target_sha,
           f"cur={ca.get('job_id')} sha={str(ca.get('sha'))[:12]}")

    print("    Downloading the new agent archive and checking post-merge v3 content ...")
    archive_bytes = download_bytes(base, f"/api/v1/lines/{AGENT_LINE}/current/download")
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        member = tf.extractfile("git-copy/components/agent/agent.py")
        agent_py = member.read() if member else b""
        info_member = tf.extractfile("PREPARE_INFO.json")
        info = json.loads(info_member.read().decode()) if info_member else {}
    expect("agent archive contains VERSION = 3.0.0", b'VERSION = "3.0.0"' in agent_py)
    expect("agent PREPARE_INFO pins target T", info.get("sha") == target_sha)

    # ------------------------------------------------------------------ phase 5
    print(f"\n[6] Wait for the slow web job (seq={slow_seq}) to finish; the reuse "
          f"guard must block it ...")
    slow_job = wait_job(base, slow_job_id, timeout=180)
    print(f"    slow job terminal: status={slow_job.get('status')} "
          f"published={slow_job.get('published')} block_reason={slow_job.get('publish_block_reason')}")
    expect("slow earlier job is superseded and unpublished",
           slow_job.get("status") == "superseded" and slow_job.get("published") is False)
    expect("slow job blocked specifically by the reuse guard",
           slow_job.get("publish_block_reason") == "reuse_guard",
           str(slow_job.get("publish_block_reason")))

    _s, cur_web = call(base, "GET", f"/api/v1/lines/{WEB_LINE}/current")
    cw = cur_web.get("current") or {}
    guard = cur_web.get("reuse_guard") or {}
    print(f"    web current remains: {cw.get('job_id')} (seq={cw.get('seq')}); "
          f"guard pinned={guard.get('pinned_job_id')} wm={guard.get('accepted_seq_watermark')}")
    expect("pinned original web job still the current copy", cw.get("job_id") == web_job,
           f"current={cw.get('job_id')} expected={web_job}")
    expect("line record guard still pins the original job", guard.get("pinned_job_id") == web_job)

    dl_status = http_status(base, f"/api/v1/jobs/{slow_job_id}/download", timeout=60)
    expect("blocked slow job archive still downloadable by job id", dl_status == 200, f"status={dl_status}")

    # ------------------------------------------------------------------ phase 6
    print("\n[7] Accept a NEW web job AFTER reuse confirmation; original rules apply ...")
    after = prepare_wait(base, WEB_LINE, target_sha, WEB)
    after_job = after["job_id"]
    print(f"    post-confirmation job {after_job} seq={after.get('seq')} "
          f"status={after.get('status')} published={after.get('published')}")
    expect("post-confirmation job succeeded and published",
           after.get("status") == "succeeded" and after.get("published") is True)
    _s, cur_web2 = call(base, "GET", f"/api/v1/lines/{WEB_LINE}/current")
    cw2 = cur_web2.get("current") or {}
    expect("later-accepted job becomes current per original CAS rules",
           cw2.get("job_id") == after_job and int(cw2.get("seq", 0)) == slow_seq + 1
           and cw2.get("sha") == target_sha,
           f"current={cw2.get('job_id')} seq={cw2.get('seq')}")

    # ------------------------------------------------------------------ summary
    print("\n" + "=" * 72)
    if failures:
        print(f"DISPATCH DEMO FAILED with {len(failures)} issue(s):")
        for item in failures:
            print(f"  - {item}")
        print("=" * 72)
        return 1
    print("DISPATCH DEMO VERIFIED:")
    print("  * same batch: web-console tree identical -> reused original job "
          f"{web_job};")
    print(f"  * same batch: agent tree changed -> dispatched new job {agent_new_job} "
          "and published at T;")
    print("  * missing-current / missing-target lines reported reasons only;")
    print("  * the pre-confirmation slow job was blocked by the reuse guard and "
          "could not replace the pinned copy;")
    print("  * the post-confirmation job published under the original rules.")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    sys.exit(main())
