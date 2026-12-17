#!/bin/bash
# Run the full suite on this Mac and post the result on the checked-out commit as a GitHub
# status. The commit must be pushed, and the worktree clean, so the result is about exactly
# what GitHub has. Exits with the suite's own status.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

sha=$(git rev-parse HEAD)
is_exact() {
    local changes
    changes=$(git status --porcelain --untracked-files=normal) &&
        [[ -z $changes && $(git rev-parse HEAD) == "$sha" ]]
}

is_exact || { echo "commit or remove your changes first: the result is posted on a commit" >&2; exit 2; }
gh api "repos/{owner}/{repo}/commits/$sha" --silent || { echo "push $sha first" >&2; exit 2; }

log=$(mktemp)
trap 'rm -f "$log"' EXIT
trap 'exit 130' INT
unset PYTEST_ADDOPTS
code=0
"${PYTHON:-/Users/andrew/anaconda3/bin/python}" -m pytest tests -q 2>&1 | tee "$log" || code=$?

is_exact || { echo "the worktree changed during the run, so nothing was posted" >&2; exit 2; }
[[ $code == 0 ]] && state=success || state=failure
gh api "repos/{owner}/{repo}/statuses/$sha" --silent -f state="$state" \
    -f context="tests on Andrew's Mac" -f description="$(tail -n 1 "$log" | cut -c1-140)"
echo "posted $state on $sha"
exit "$code"
