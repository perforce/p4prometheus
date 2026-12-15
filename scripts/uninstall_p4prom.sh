#!/bin/bash
# Removes what install_p4prom.sh installed on a P4 Server: node_exporter, p4prometheus,
# p4metrics and the p4monitor_locks timer, with their systemd units and the updater state file.
# This is the p4d-server counterpart of uninstall_prom_graf.sh (monitoring server).
#
# Safe by default: it asks for confirmation, supports --dry-run, and keeps your configuration
# and collected metrics unless you ask for them to be removed too. It never contacts p4d and
# never downloads anything, so it works on an install that is broken or half finished.

set -u
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMMON_LIB="${SCRIPT_DIR}/p4prom_common.sh"
if [[ ! -f "$COMMON_LIB" ]]; then
    echo "Error: common library missing: $COMMON_LIB"
    echo "Copy p4prom_common.sh into the same directory as this script (it is not downloaded here)."
    exit 1
fi
# shellcheck source=p4prom_common.sh
source "$COMMON_LIB" || { echo "Error: Failed to source common library $COMMON_LIB"; exit 1; }

# Defaults, as used by install_p4prom.sh. The state file written by the installer
# (p4prom_install.env) overrides them; command line options override both.
metrics_root=/hxlogs/metrics
metrics_link="${UN_METRICS_LINK:-/p4/metrics}"   # override is for the sandbox tests only
local_bin_dir=/usr/local/bin

# ============================================================

function usage
{
    declare errorMessage=${2:-Unset}

    if [[ "$errorMessage" != Unset ]]; then
        echo -e "\\n\\nUsage Error:\\n\\n$errorMessage\\n\\n" >&2
    fi

# tag::includeManual[]
    echo "USAGE for uninstall_p4prom.sh:

uninstall_p4prom.sh [-nosdp] [-c <config_dir>] [-b <bin_dir>] [-m <metrics_root>]
        [--remove-config] [--remove-data] [--purge] [--dry-run] [--yes]

or

uninstall_p4prom.sh -h

Removes what install_p4prom.sh installed on this P4 Server:
 - the node_exporter, p4prometheus, p4metrics and p4monitor_locks systemd units
   (and vmagent, if it was installed with -push), stopped and disabled
 - their binaries and the HMS wrapper scripts, monitor_locks.py, p4monitor_locks.sh,
   check_for_updates.sh and the files it downloaded
 - the metrics symlink (SDP) and the updater state file (p4prom_install.env)

Kept unless you ask otherwise:
 - configuration (p4prometheus.yaml, p4metrics.yaml, p4monitor_locks.yaml and the .env
   files holding notification secrets): --remove-config
 - collected metrics (*.prom files in the metrics directory): --remove-data
 - --purge is --remove-config and --remove-data together.

Never removed (listed at the end of the run if relevant): the OS users the installer
created, packages such as jq, commented-out legacy cron entries, SDP log rotation
changes, and the AWS CLI.

Options:
    -nosdp                Host does not use SDP (config in /etc/p4prometheus unless -c is given).
    -c <config_dir>       Config directory. Default: /p4/common/site/config (SDP) or /etc/p4prometheus.
    -b <bin_dir>          Binary directory used at install time. Default: from the state file, else /usr/local/bin.
    -m <metrics_root>     Metrics directory used at install time. Default: from the state file, else /hxlogs/metrics.
    --remove-config       Also remove the configuration and secrets files.
    --remove-data         Also remove the collected metrics (*.prom files).
    --purge               Same as --remove-config --remove-data.
    --dry-run             Show what would be removed and change nothing.
    --yes                 Do not prompt for confirmation (needed when there is no terminal).
    -h                    Display this message.

Must be run as root or via sudo. Run with --dry-run first.

Examples:
./uninstall_p4prom.sh --dry-run
./uninstall_p4prom.sh
./uninstall_p4prom.sh --purge --yes
./uninstall_p4prom.sh -nosdp -c /p4/p4prometheus --dry-run

"
# end::includeManual[]
}

# Command Line Processing

declare -i shiftArgs=0
declare -i UseSDP=1
declare -i RemoveConfig=0
declare -i RemoveData=0
declare -i DryRun=0
declare -i AssumeYes=0
declare p4prom_config_dir=""
declare opt_bin_dir=""
declare opt_metrics_root=""

while [[ $# -gt 0 ]]; do
    case $1 in
        (-h) usage -h; exit 1;;
        (-nosdp) UseSDP=0;;
        (-c) [[ $# -ge 2 ]] || { usage -h "Option -c needs a value."; exit 1; }; p4prom_config_dir="$2"; shiftArgs=1;;
        (-b) [[ $# -ge 2 ]] || { usage -h "Option -b needs a value."; exit 1; }; opt_bin_dir="$2"; shiftArgs=1;;
        (-m) [[ $# -ge 2 ]] || { usage -h "Option -m needs a value."; exit 1; }; opt_metrics_root="$2"; shiftArgs=1;;
        (--remove-config) RemoveConfig=1;;
        (--remove-data) RemoveData=1;;
        (--purge) RemoveConfig=1; RemoveData=1;;
        (--dry-run|--dry.run) DryRun=1;;
        (--yes|-y) AssumeYes=1;;
        (-*) usage -h "Unknown command line option ($1)."; exit 1;;
        (*) usage -h "Unexpected argument ($1). This script takes no instance number."; exit 1;;
    esac
    shift; while [[ "$shiftArgs" -gt 0 ]]; do
        shiftArgs=$shiftArgs-1
        shift
    done
done

if [[ $(id -u) -ne 0 ]]; then
    echo "$0 can only be run as root or via sudo"
    exit 1
fi

# ------------------------------------------------------------
# Work out where everything was installed.

if [[ -z "$p4prom_config_dir" ]]; then
    if [[ $UseSDP -eq 1 ]]; then
        p4prom_config_dir="/p4/common/site/config"
    else
        p4prom_config_dir="/etc/p4prometheus"
    fi
fi
state_file="${p4prom_config_dir}/p4prom_install.env"

state_use_sdp=$(un_state_value "$state_file" USE_SDP)
if [[ -f "$state_file" ]]; then
    msg "Reading install state from $state_file"
    st=$(un_state_value "$state_file" LOCAL_BIN_DIR);   [[ -n "$st" ]] && local_bin_dir=$st
    st=$(un_state_value "$state_file" METRICS_ROOT);    [[ -n "$st" ]] && metrics_root=$st
    p4prom_bin_dir=$(un_state_value "$state_file" P4PROM_BIN_DIR)
else
    msg "No install state file at $state_file; using defaults and any options given."
    p4prom_bin_dir=""
fi
[[ -n "$opt_bin_dir" ]] && local_bin_dir=$opt_bin_dir
[[ -n "$opt_metrics_root" ]] && metrics_root=$opt_metrics_root
if [[ -z "$p4prom_bin_dir" ]]; then
    if [[ $UseSDP -eq 1 ]]; then p4prom_bin_dir="/p4/common/site/bin"; else p4prom_bin_dir="$p4prom_config_dir"; fi
fi
if [[ -n "$state_use_sdp" && "$state_use_sdp" != "$UseSDP" ]]; then
    msg "Warning: the state file says USE_SDP=${state_use_sdp}, but this run used UseSDP=${UseSDP}. Check -nosdp and -c."
fi

# These are directories files are removed from, not removed themselves; each removal is
# checked again by the un_* helpers. Here only reject values that cannot be right.
for p in "$local_bin_dir" "$metrics_root" "$p4prom_config_dir" "$p4prom_bin_dir"; do
    [[ "$p" == /?* && "$p" != *..* && "$p" != *[[:space:]]* ]] || bail "Not an absolute directory path: '$p'"
done

# Files that check_for_updates.sh downloaded into the bin directory are recorded in its
# .update_config file (github_file_sha_<name>=<sha>). Only those are removed, so unrelated files
# with the same names are never touched. Anything in the directory this script runs from is left alone.
mapfile -t downloaded_files < <(
    { [[ -f "${p4prom_bin_dir}/.update_config" ]] && \
        sed -n 's/^github_file_sha_\([a-zA-Z0-9_][a-zA-Z0-9_.-]*\)=.*/\1/p' "${p4prom_bin_dir}/.update_config"; } || true
)

skip_if_ours() {
    # True when the file is inside the directory this script runs from.
    local f=$1 real
    real=$(readlink -f "$f" 2>/dev/null) || return 1
    [[ "$(dirname "$real")" == "$SCRIPT_DIR" ]]
}

# node_exporter is shared with the monitoring-server role (install_prom_graf.sh) and the P4 Proxy
# role (install_p4proxyprom.sh). On a host that has either, leave it for that role's uninstaller so
# this run cannot stop its metrics.
shared_node_exporter=0
sd="${UN_SYSTEMD_DIR:-/etc/systemd/system}"   # override is for the sandbox tests only
if [[ -f "$sd/prometheus.service" || -f "$sd/victoria-metrics.service" || -f "$sd/p4proxyprometheus.service" ]]; then
    shared_node_exporter=1
fi

remove_everything() {
    UN_COUNT=0
    msg "Services:"
    local svc
    for svc in p4monitor_locks p4metrics p4prometheus node_exporter vmagent; do
        if [[ "$svc" == node_exporter && $shared_node_exporter -eq 1 ]]; then
            msg "  skipped: node_exporter is also used by another role on this host (monitoring stack or P4 Proxy); uninstall that role to remove it"
            continue
        fi
        un_unit "$svc"
    done
    un_finish_units

    msg "Binaries and scripts:"
    local f
    for f in node_exporter p4prometheus p4metrics p4prometheus-start.sh p4metrics-start.sh vmagent-prod; do
        [[ "$f" == node_exporter && $shared_node_exporter -eq 1 ]] && continue
        un_file "${local_bin_dir}/${f}"
        un_selinux_context "${local_bin_dir}/${f}"
    done
    local d
    for d in "$p4prom_bin_dir" "$local_bin_dir"; do
        for f in monitor_locks.py p4monitor_locks.sh check_for_updates.sh .update_config; do
            skip_if_ours "${d}/${f}" && continue
            un_file "${d}/${f}"
            un_selinux_context "$(readlink -f "$d" 2>/dev/null)/${f}"
        done
    done
    un_dir "${p4prom_bin_dir}/.venv"
    un_dir "${p4prom_bin_dir}/save"
    for f in "${downloaded_files[@]}"; do
        skip_if_ours "${p4prom_bin_dir}/${f}" && continue
        [[ "$f" == monitor_locks.py || "$f" == p4monitor_locks.sh || "$f" == check_for_updates.sh ]] && continue
        un_file "${p4prom_bin_dir}/${f}"
    done

    msg "Metrics link and install state:"
    # Only the SDP installer creates this link; remove it only if it points at our metrics directory.
    if [[ $UseSDP -eq 1 && -L "$metrics_link" \
            && "$(readlink -f "$metrics_link")" == "$(readlink -f "$metrics_root")" ]]; then
        un_file "$metrics_link"
    fi
    un_file "$state_file"

    if [[ $RemoveConfig -eq 1 ]]; then
        msg "Configuration and secrets (--remove-config):"
        for f in p4prometheus.yaml p4metrics.yaml p4metrics.env p4monitor_locks.yaml p4monitor_locks.env; do
            un_file "${p4prom_config_dir}/${f}"
        done
        for f in "${p4prom_config_dir}"/p4prometheus.*.yml "${p4prom_config_dir}"/p4metrics.*.yml; do
            [[ -e "$f" ]] && un_file "$f"
        done
        un_dir /var/vmagent
        [[ $UseSDP -eq 1 ]] || un_rmdir_if_empty "$p4prom_config_dir"
    fi

    if [[ $RemoveData -eq 1 ]]; then
        msg "Collected metrics (--remove-data):"
        if [[ -d "$metrics_root" ]]; then
            for f in "${metrics_root}"/*.prom "${metrics_root}"/*.prom.*; do
                [[ -e "$f" ]] && un_file "$f"
            done
            un_rmdir_if_empty "$metrics_root"
        fi
    fi

    if [[ $UN_COUNT -eq 0 ]]; then
        msg "  (nothing found to remove)"
    fi
}

msg ""
msg "uninstall_p4prom.sh: this will remove the P4Prometheus components from this P4 Server."
if [[ $UseSDP -eq 1 ]]; then
    msg "  Mode: SDP (config: ${p4prom_config_dir})"
else
    msg "  Mode: no SDP (config: ${p4prom_config_dir})"
fi
[[ $RemoveConfig -eq 1 ]] || msg "  Configuration and secrets in ${p4prom_config_dir} will be KEPT (use --remove-config to remove them)."
[[ $RemoveData -eq 1 ]] || msg "  Collected metrics in ${metrics_root} will be KEPT (use --remove-data to remove them)."
msg ""

UN_MODE="plan"
remove_everything

if [[ $UN_COUNT -eq 0 ]]; then
    msg ""
    msg "Nothing to do."
    exit 0
fi

if [[ $DryRun -eq 1 ]]; then
    msg ""
    msg "Dry run: nothing was changed."
    exit 0
fi

msg ""
un_confirm "$AssumeYes"

msg ""
msg "Removing:"
UN_MODE="run"
remove_everything

msg ""
msg "Done. Left in place on purpose:"
[[ $RemoveConfig -eq 1 ]] || msg "  - configuration and secrets in ${p4prom_config_dir} (a later install_p4prom.sh run reuses them)"
[[ $RemoveData -eq 1 ]] || msg "  - collected metrics in ${metrics_root}"
msg "  - the node_exporter OS user (remove with: userdel node_exporter), and packages such as jq"
msg "  - cron entries that install_p4prom.sh commented out (they are marked 'replaced by systemd services/timers')"
msg "  - SDP log rotation changes and the AWS CLI, if install_p4prom.sh touched them"
msg ""
msg "To install again: ./install_p4prom.sh <instance> (re-pass any -b / -m / -c options you used)."
