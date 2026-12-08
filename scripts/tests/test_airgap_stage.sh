#!/bin/bash
# Regression test for the air-gap staging bug found by Copilot in PR #129: install_p4prom.sh
# deleted the staged monitor_locks.py before fetch_repo_script looked for it, which fails when the
# installer runs from the destination directory (where check_for_updates.sh puts the scripts).
# Needs no root and touches nothing outside a temp directory.
set -uo pipefail
scripts=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
fails=0
check() { local d=$1; shift; if "$@"; then echo "ok   - $d"; else echo "FAIL - $d"; fails=$((fails+1)); fi; }

# 1. fetch_repo_script with source and destination the same directory must keep the file
mkdir -p "$work/bin" "$work/other"
echo 'staged' > "$work/bin/monitor_locks.py"
res=$(cd "$work/bin" && bash -c "source '$scripts/p4prom_common.sh'; SCRIPT_DIR='$work/bin'; local_tarballs_dir='$work/bin'; fetch_repo_script monitor_locks.py '$work/bin'; echo rc=\$?" 2>&1)
check "same-directory fetch succeeds" grep -q 'rc=0' <<<"$res"
check "same-directory fetch keeps the staged file" [ "$(cat "$work/bin/monitor_locks.py")" = staged ]

# 2. a different destination gets a copy, overwriting an older file
echo 'old' > "$work/other/monitor_locks.py"
bash -c "source '$scripts/p4prom_common.sh'; SCRIPT_DIR='$work/bin'; local_tarballs_dir='$work/bin'; fetch_repo_script monitor_locks.py '$work/other'" >/dev/null 2>&1
check "different destination is overwritten from the staged copy" [ "$(cat "$work/other/monitor_locks.py")" = staged ]

# 3. the installer must not delete a script before fetching it
check "install_p4prom.sh does not rm the script before fetch_repo_script" \
    bash -c "! grep -n 'rm \"\$scriptname\"' '$scripts/install_p4prom.sh'"

[[ $fails -eq 0 ]] && echo "PASS: air-gap staging" || { echo "FAILED: $fails"; exit 1; }
