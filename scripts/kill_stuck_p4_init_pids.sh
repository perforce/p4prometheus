#!/usr/bin/env bash
# Terminate surplus p4 monitor Init() processes. Intended for the perforce crontab.

# shellcheck disable=SC2128
if [[ -z "${BASH_VERSINFO}" ]] || [[ -z "${BASH_VERSINFO[0]}" ]] || [[ ${BASH_VERSINFO[0]} -lt 4 ]]; then
    echo "This script requires Bash version >= 4";
    exit 1;
fi

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: kill_stuck_p4_init_pids.sh [instance] [--dry-run]

Keeps the first nine Init() entries from `p4 monitor` sorted by field seven and
sends SIGTERM to the remaining process IDs. When an SDP instance is supplied,
its p4_vars environment is loaded before running p4.

Examples:
  kill_stuck_p4_init_pids.sh 1 --dry-run
  kill_stuck_p4_init_pids.sh 1

For crontab:
*/5 * * * * /p4/common/site/bin/kill_stuck_p4_init_pids.sh ${INSTANCE} >> /p4/${INSTANCE}/logs/kill_stuck_p4_init_pids.log 2>&1

EOF
}

instance=""
dry_run=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            dry_run=true
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            usage >&2
            exit 1
            ;;
        *)
            [[ -z "$instance" ]] || {
                usage >&2
                exit 1
            }
            instance="$1"
            ;;
    esac
    shift
done

if [[ -n "$instance" ]]; then
    # shellcheck disable=SC1091
    source /p4/common/bin/p4_vars "$instance"
fi

# Init() processes from `p4 monitor` output:
#
# 2552515 I unknown    00:07:33 Init() unknown
# 2553343 I unknown    00:06:33 Init() unknown
# 2554316 I unknown    00:05:32 Init() unknown
#
mapfile -t process_ids < <(
    "${P4BIN:-p4}" monitor show -al | grep -E ' I unknown .* Init\(\) unknown' | sort -k 4,4 | tail -n +10 | awk '$1 ~ /^[0-9]+$/ { print $1 }' || true
)

if [[ ${#process_ids[@]} -eq 0 ]]; then
    exit 0
fi

printf '%s: Excess p4 Init() process IDs: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${process_ids[*]}"

if [[ "$dry_run" == true ]]; then
    exit 0
fi

kill "${process_ids[@]}"
