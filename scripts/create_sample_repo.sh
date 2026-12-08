#!/usr/bin/env bash
#
# create_sample_repo.sh - build the bundled local monorepo used by the
# docker-compose stack, the sample API requests, the batch dispatch demo and
# the self-test.
#
# The repository contains four commits on `main`:
#   1. initial layout (web-console v1, agent v1, data-pipeline v1, tools, libs)
#   2. web-console health endpoint + shared-common v2
#   3. agent 2.0.0 + pipeline tuning, tag v1.0.0  (pre-merge original commit O)
#   4. post-monorepo-merge target commit T: agent 3.0.0 changes the agent
#      directory tree, data-pipeline is retired (its directory disappears),
#      while components/web-console is untouched (its tree OID is identical to
#      commit 3) -- exactly the reuse-vs-dispatch batch scenario.
# Several components include an executable script, internal and cross-directory
# symlinks and a file whose name contains a space - everything needed to
# exercise sparse checkout, mode-bit and symlink preservation and SHA pinning.
#
# Usage: scripts/create_sample_repo.sh [--keep]
#   --keep  do not recreate an existing source-repo/
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO="${ROOT}/source-repo"

if [[ "${1:-}" == "--keep" && -d "${REPO}/.git" ]]; then
  echo "[create-sample-repo] keeping existing ${REPO}"
  exit 0
fi

echo "[create-sample-repo] recreating ${REPO}"
rm -rf "${REPO}"
mkdir -p "${REPO}"
cd "${REPO}"

git init -q -b main
git config user.name "Sample Monorepo Builder"
git config user.email "sample-builder@example.local"
git config commit.gpgsign false
# Enable partial-clone filtering and SHA wants on the *server* side when this
# directory is served over file:// (the service also sets these via env).
git config uploadpack.allowFilter true
git config uploadpack.allowReachableSHA1InWant true
git config uploadpack.allowAnySHA1InWant true

export GIT_AUTHOR_NAME="Sample Monorepo Builder"
export GIT_AUTHOR_EMAIL="sample-builder@example.local"
export GIT_COMMITTER_NAME="Sample Monorepo Builder"
export GIT_COMMITTER_EMAIL="sample-builder@example.local"

write() { # <path> <content...>  (content read from stdin if omitted)
  local path="$1"; shift
  mkdir -p "$(dirname "${path}")"
  if [[ $# -gt 0 ]]; then printf '%s\n' "$@" > "${path}"; else cat > "${path}"; fi
}

# ---------------------------------------------------------------- commit 1
export GIT_AUTHOR_DATE="2026-11-01T09:00:00+0800"
export GIT_COMMITTER_DATE="2026-11-01T09:00:00+0800"

write README.md <<'EOF'
# Sample Monorepo

Demo monorepo for the source-preparation service. It contains several
independently buildable components under `components/` and shared libraries
under `libs/`. The preparation API lets a build line fetch only one component
at a pinned commit SHA.
EOF

write libs/common/README.md <<'EOF'
# shared-common

Shared helpers used by components. This directory is intentionally OUTSIDE
most component sparse-checkout cones; symlinks from components may point here.
EOF

write libs/common/src/util.py <<'EOF'
"""Shared utility functions (version 1)."""


def greet(name: str) -> str:
    return f"hello {name} from shared-common v1"
EOF

write components/web-console/README.md <<'EOF'
# web-console

Frontend console component. Build entry point: `bin/build.sh`.
EOF

write components/web-console/src/app.py <<'EOF'
"""web-console application (version 1)."""


def main() -> str:
    return "web-console v1"


if __name__ == "__main__":
    print(main())
EOF

write components/web-console/static/index.html <<'EOF'
<!doctype html><title>web-console</title><h1>web-console v1</h1>
EOF

write components/web-console/bin/build.sh <<'EOF'
#!/bin/sh
# Build script for web-console (version 1). Executable bit is tracked by git.
set -eu
echo "building web-console v1"
EOF
chmod 755 components/web-console/bin/build.sh
ln -s build.sh components/web-console/bin/run
# Symlink whose target lives outside the component directory (and outside the
# sparse cone of components/web-console). The link itself must be preserved.
ln -s ../../libs/common/README.md components/web-console/link-common

write components/agent/README.md <<'EOF'
# agent

Build agent component.
EOF

write components/agent/agent.py <<'EOF'
"""Build agent (version 1)."""

VERSION = "1.0.0"


def run() -> str:
    return f"agent {VERSION} running"
EOF

write components/agent/bin/run.sh <<'EOF'
#!/bin/sh
echo "agent run v1"
EOF
chmod 755 components/agent/bin/run.sh
ln -s run.sh components/agent/bin/runner-link

write components/data-pipeline/README.md <<'EOF'
# data-pipeline

Data processing component. Contains a config file with a space in its name.
EOF

write components/data-pipeline/pipeline.py <<'EOF'
"""Data pipeline (version 1)."""


def process(records):
    return [r * 2 for r in records]
EOF

write "components/data-pipeline/config/production settings.yaml" <<'EOF'
pipeline:
  workers: 4
  version: 1
EOF

write tools/ci-check.sh <<'EOF'
#!/bin/sh
echo "ci check v1"
EOF
chmod 755 tools/ci-check.sh

git add -A
git commit -q -m "feat: initial monorepo with web-console, agent, data-pipeline"

# ---------------------------------------------------------------- commit 2
export GIT_AUTHOR_DATE="2026-11-15T09:00:00+0800"
export GIT_COMMITTER_DATE="2026-11-15T09:00:00+0800"

write components/web-console/src/app.py <<'EOF'
"""web-console application (version 2, health endpoint)."""


def health() -> dict[str, str]:
    return {"status": "ok", "version": "2"}


def main() -> str:
    return "web-console v2"


if __name__ == "__main__":
    print(main())
EOF

write components/web-console/bin/build.sh <<'EOF'
#!/bin/sh
# Build script for web-console (version 2).
set -eu
echo "building web-console v2"
EOF
chmod 755 components/web-console/bin/build.sh

write components/web-console/static/health.html <<'EOF'
<!doctype html><title>health</title><h1>web-console health v2</h1>
EOF

write libs/common/src/util.py <<'EOF'
"""Shared utility functions (version 2)."""


def greet(name: str) -> str:
    return f"hello {name} from shared-common v2"


def farewell(name: str) -> str:
    return f"bye {name}"
EOF

git add -A
git commit -q -m "feat(web-console): add health endpoint; bump shared-common"

# ---------------------------------------------------------------- commit 3
export GIT_AUTHOR_DATE="2026-12-01T09:00:00+0800"
export GIT_COMMITTER_DATE="2026-12-01T09:00:00+0800"

write components/agent/agent.py <<'EOF'
"""Build agent (version 2)."""

VERSION = "2.0.0"


def run() -> str:
    return f"agent {VERSION} running"
EOF

write "components/data-pipeline/config/production settings.yaml" <<'EOF'
pipeline:
  workers: 8
  version: 2
EOF

write components/web-console/RELEASE_NOTES.md <<'EOF'
# web-console release notes

- v2: health endpoint
- pinned in sample scenarios at HEAD
EOF

git add -A
git commit -q -m "chore(agent): bump to 2.0.0; pipeline config tuning"
git tag v1.0.0

# ---------------------------------------------------------------- commit 4
# Post-monorepo-merge target commit used by the batch dispatch feature
# (POST /api/v1/dispatch) and scripts/demo_dispatch.py.
#   * components/agent changes            -> its directory tree differs from O
#                                            (commit 3): dispatch a new job;
#   * components/data-pipeline is removed -> target directory missing: report
#                                            a per-line reason only;
#   * components/web-console is untouched -> its directory tree OID is equal
#                                            to commit 3: reuse the old job.
export GIT_AUTHOR_DATE="2026-12-08T10:30:00+0800"
export GIT_COMMITTER_DATE="2026-12-08T10:30:00+0800"

write components/agent/agent.py <<'EOF'
"""Build agent (version 3, post-monorepo merge)."""

VERSION = "3.0.0"


def run() -> str:
    return f"agent {VERSION} running (merged monorepo)"
EOF

write components/agent/bin/run.sh <<'EOF'
#!/bin/sh
echo "agent run v3 (post-merge)"
EOF
chmod 755 components/agent/bin/run.sh

git rm -q -r components/data-pipeline

git add -A
git commit -q -m "merge: post-monorepo consolidation; agent v3, retire data-pipeline"

unset GIT_AUTHOR_DATE GIT_COMMITTER_DATE

echo "[create-sample-repo] done at ${REPO}"
echo "  HEAD    = $(git -C "${REPO}" rev-parse HEAD)   # post-merge target T"
echo "  HEAD~1  = $(git -C "${REPO}" rev-parse HEAD~1)  # pre-merge O (v1.0.0)"
echo "  HEAD~2  = $(git -C "${REPO}" rev-parse HEAD~2)"
echo "  HEAD~3  = $(git -C "${REPO}" rev-parse HEAD~3)"
echo "  tag     = v1.0.0 -> $(git -C "${REPO}" rev-parse v1.0.0^{commit})"
