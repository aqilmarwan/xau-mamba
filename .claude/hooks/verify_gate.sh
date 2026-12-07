#!/usr/bin/env bash
# TaskCompleted quality gate: a task can only be marked complete if `make verify` passes.
# Exit 2 blocks completion and sends the failure output back to the agent as feedback.
set -uo pipefail

cat > /dev/null   # consume the hook's JSON input; the gate runs the same checks for every task

cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0

# Before the lead has created the scaffold there is nothing to verify yet.
if [[ ! -f pyproject.toml || ! -f Makefile ]]; then
  echo "verify_gate: no pyproject.toml/Makefile yet; skipping (Wave 0 scaffold pending)." >&2
  exit 0
fi

LOG="$(mktemp -t verify_gate.XXXXXX)"
if make verify > "$LOG" 2>&1; then
  echo "verify_gate: make verify passed." >&2
  rm -f "$LOG"
  exit 0
fi

{
  echo "BLOCKED: 'make verify' failed, so this task can't be marked complete."
  echo "Fix the failures in files you own, or message the owner/lead if they're in someone else's files."
  echo "Do not weaken or skip tests. Last 60 lines of output:"
  echo "----------------------------------------------------------------"
  tail -n 60 "$LOG"
} >&2
rm -f "$LOG"
exit 2
