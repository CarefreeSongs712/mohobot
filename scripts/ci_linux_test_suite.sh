#!/usr/bin/env bash
# Run each Linux test gate independently so one failure does not erase later logs.
set -uo pipefail

mkdir -p artifacts
: > artifacts/test-summary.txt
printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?><testsuite name="pytest-not-started" tests="0" failures="0" errors="0" skipped="0" />' > artifacts/junit.xml
PYTHON_BIN=${PYTHON_BIN:-python}
RUN_LEGACY=${RUN_LEGACY:-false}
SKIP_DEPENDENCY_INSTALL=${SKIP_DEPENDENCY_INSTALL:-false}
failures=0
run_check() {
  local name=$1 limit=$2
  shift 2
  local log="artifacts/${name}.log" rc=0
  timeout --kill-after=30s "$limit" "$@" >"$log" 2>&1 || rc=$?
  printf '%-28s exit=%s\n' "$name" "$rc" | tee -a artifacts/test-summary.txt
  if [ "$rc" -ne 0 ]; then failures=$((failures + 1)); fi
}

if [ "$SKIP_DEPENDENCY_INSTALL" != true ]; then
  run_check dependency-install 10m "$PYTHON_BIN" -m pip install -r requirements-dev.txt
fi
run_check compileall 3m "$PYTHON_BIN" -m compileall -q main.py mohobot plugins review scripts tests
run_check pytest 8m "$PYTHON_BIN" -m pytest -q -n auto --dist loadfile \
  -o faulthandler_timeout=120 --junitxml=artifacts/junit.xml \
  tests --ignore=tests/test_concurrency.py \
  --ignore-glob='tests/test_friend_audit_fixes.py'
run_check friend-audit 3m "$PYTHON_BIN" -m pytest -q -p no:xdist \
  tests/test_friend_audit_fixes.py
run_check plugin-reload 2m "$PYTHON_BIN" tests/test_plugin_reload.py
run_check startup-smoke 3m "$PYTHON_BIN" tests/smoke_startup.py
run_check concurrency 5m "$PYTHON_BIN" tests/test_concurrency.py
if [ "$RUN_LEGACY" = true ]; then
  run_check legacy-runner 8m "$PYTHON_BIN" tests/_run_all.py
fi
printf '\nTotal failed checks: %s\n' "$failures" | tee -a artifacts/test-summary.txt
exit "$((failures > 0))"
