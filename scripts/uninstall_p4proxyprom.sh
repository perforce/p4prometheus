#!/bin/bash
# Removes what install_p4proxyprom.sh installed on a P4 Proxy host: p4proxyprometheus and, if the
# installer put it there, node_exporter, with their systemd units and the install state file.
# This is the proxy counterpart of uninstall_p4prom.sh and uninstall_prom_graf.sh.
#
# Safe by default: it asks for confirmation, supports --dry-run, and keeps your configuration and
# collected metrics unless you ask for them to be removed too. It never contacts the proxy and never
# downloads anything, so it works on an install that is broken or half finished.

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

# Defaults, as used by install_p4proxyprom.sh. The state file written by the installer
# (p4proxyprom_install.env) overrides them; command line options override both.
config_dir=/etc/p4prometheus
bin_dir=/usr/local/bin
metrics_dir=/var/metrics
systemd_dir="${UN_SYSTEMD_DIR:-/etc/systemd/system}"   # override is for the sandbox tests only

# ============================================================

function usage
{
    declare errorMessage=${2:-Unset}

    if [[ "$errorMessage" != Unset ]]; then
        echo -e "\\n\\nUsage Error:\\n\\n$errorMessage\\n\\n" >&2
    fi

# tag::includeManual[]
    echo "USAGE for uninstall_p4proxyprom.sh:

uninstall_p4proxyprom.sh [-c <config_dir>] [-b <bin_dir>] [-m <metrics_dir>]
        [--remove-config] [--remove-data] [--purge] [--dry-run] [--yes]

or

uninstall_p4proxyprom.sh -h

Removes what install_p4proxyprom.sh installed on this P4 Proxy host:
 - the p4proxyprometheus systemd service, stopped and disabled, and its binary
 - node_exporter (service and binary), but only if install_p4proxyprom.sh installed it
   (the install state records this) and no other role on the host still uses it
 - the install state file (p4proxyprom_install.env)

Kept unless you ask otherwise:
 - configuration (p4proxyprometheus.yaml): --remove-config
 - collected metrics (the p4_proxy*.prom files in the metrics directory): --remove-data
 - --purge is --remove-config and --remove-data together.

install_p4proxyprom.sh refuses to run while p4proxyprometheus.yaml exists, so to install again
after an uninstall, use --purge (or --remove-config), or move that file aside.

Never removed: the node_exporter OS user, a node_exporter that was already on the host before
the proxy installer ran, and the proxy itself (p4p).

Options:
    -c <config_dir>       Config directory used at install time. Default: /etc/p4prometheus.
    -b <bin_dir>          Binary directory used at install time. Default: from the state file, else /usr/local/bin.
    -m <metrics_dir>      Metrics directory used at install time. Default: from the state file, else /var/metrics.
    --remove-config       Also remove the proxy configuration file.
    --remove-data         Also remove the collected proxy metrics (p4_proxy*.prom).
    --purge               Same as --remove-config --remove-data.
    --dry-run             Show what would be removed and change nothing.
    --yes                 Do not prompt for confirmation (needed when there is no terminal).
    -h                    Display this message.

Must be run as root or via sudo. Run with --dry-run first.

Examples:
./uninstall_p4proxyprom.sh --dry-run
./uninstall_p4proxyprom.sh
./uninstall_p4proxyprom.sh --purge --yes
./uninstall_p4proxyprom.sh -c /p4/p4prometheus --dry-run

"
# end::includeManual[]
}

# Command Line Processing

declare -i shiftArgs=0
declare -i RemoveConfig=0
declare -i RemoveData=0
declare -i DryRun=0
declare -i AssumeYes=0
declare opt_config_dir=""
declare opt_bin_dir=""
declare opt_metrics_dir=""

while [[ $# -gt 0 ]]; do
    case $1 in
        (-h) usage -h; exit 1;;
        (-c) [[ $# -ge 2 ]] || { usage -h "Option -c needs a value."; exit 1; }; opt_config_dir="$2"; shiftArgs=1;;
        (-b) [[ $# -ge 2 ]] || { usage -h "Option -b needs a value."; exit 1; }; opt_bin_dir="$2"; shiftArgs=1;;
        (-m) [[ $# -ge 2 ]] || { usage -h "Option -m needs a value."; exit 1; }; opt_metrics_dir="$2"; shiftArgs=1;;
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

[[ -n "$opt_config_dir" ]] && config_dir=$opt_config_dir
state_file="${config_dir}/p4proxyprom_install.env"

manage_node_exporter=""    # 1: the proxy installer installed node_exporter; 0: it reused one; empty: unknown
if [[ -f "$state_file" ]]; then
    msg "Reading install state from $state_file"
    st=$(un_state_value "$state_file" proxy_bin_dir);     [[ -n "$st" ]] && bin_dir=$st
    st=$(un_state_value "$state_file" proxy_metrics_dir); [[ -n "$st" ]] && metrics_dir=$st
    manage_node_exporter=$(un_state_value "$state_file" proxy_manage_node_exporter)
    [[ "$manage_node_exporter" == 0 || "$manage_node_exporter" == 1 ]] || manage_node_exporter=""
else
    msg "No install state file at $state_file; using defaults and any options given."
fi
[[ -n "$opt_bin_dir" ]] && bin_dir=$opt_bin_dir
[[ -n "$opt_metrics_dir" ]] && metrics_dir=$opt_metrics_dir

for p in "$config_dir" "$bin_dir" "$metrics_dir"; do
    [[ "$p" == /?* && "$p" != *..* && "$p" != *[[:space:]]* ]] || bail "Not an absolute directory path: '$p'"
done

# node_exporter: removed only when the proxy installer installed it (recorded in the state file)
# and nothing else on this host uses it. With no state file we cannot know, so it is left alone.
node_exporter_action=skip
node_exporter_reason=""
if [[ "$manage_node_exporter" == 1 ]]; then
    if [[ -f "$systemd_dir/p4prometheus.service" || -f "$systemd_dir/p4metrics.service" \
            || -f "$systemd_dir/prometheus.service" || -f "$systemd_dir/victoria-metrics.service" ]]; then
        node_exporter_reason="it is also used by another role on this host (P4 Server or monitoring stack); uninstall that role to remove it"
    else
        node_exporter_action=remove
    fi
elif [[ "$manage_node_exporter" == 0 ]]; then
    node_exporter_reason="it was already on this host before the proxy installer ran, so it is not ours to remove"
else
    node_exporter_reason="the install state file is missing, so it is not known whether the proxy installer installed it"
fi

remove_everything() {
    UN_COUNT=0
    msg "Services:"
    un_unit p4proxyprometheus
    if [[ $node_exporter_action == remove ]]; then
        un_unit node_exporter
    elif [[ -f "$systemd_dir/node_exporter.service" ]]; then
        msg "  skipped: node_exporter service: $node_exporter_reason"
    fi
    un_finish_units

    msg "Binaries:"
    un_file "${bin_dir}/p4proxyprometheus"
    un_selinux_context "${bin_dir}/p4proxyprometheus"
    if [[ $node_exporter_action == remove ]]; then
        un_file "${bin_dir}/node_exporter"
        un_selinux_context "${bin_dir}/node_exporter"
    fi

    msg "Install state:"
    un_file "$state_file"

    if [[ $RemoveConfig -eq 1 ]]; then
        msg "Configuration (--remove-config):"
        un_file "${config_dir}/p4proxyprometheus.yaml"
        un_rmdir_if_empty "$config_dir"
    fi

    if [[ $RemoveData -eq 1 ]]; then
        msg "Collected metrics (--remove-data):"
        local f
        if [[ -d "$metrics_dir" ]]; then
            for f in "${metrics_dir}"/p4_proxy*.prom "${metrics_dir}"/p4_proxy*.prom.*; do
                [[ -e "$f" ]] && un_file "$f"
            done
            # The directory is only removed if the proxy installer created it for its own node_exporter.
            [[ $node_exporter_action == remove ]] && un_rmdir_if_empty "$metrics_dir"
        fi
    fi

    if [[ $UN_COUNT -eq 0 ]]; then
        msg "  (nothing found to remove)"
    fi
}

msg ""
msg "uninstall_p4proxyprom.sh: this will remove the P4Prometheus components from this P4 Proxy host."
msg "  Config: ${config_dir}   Binaries: ${bin_dir}   Metrics: ${metrics_dir}"
if [[ $node_exporter_action == skip ]]; then
    msg "  node_exporter will be LEFT IN PLACE: ${node_exporter_reason}."
fi
[[ $RemoveConfig -eq 1 ]] || msg "  Configuration in ${config_dir} will be KEPT (use --remove-config to remove it)."
[[ $RemoveData -eq 1 ]] || msg "  Collected proxy metrics in ${metrics_dir} will be KEPT (use --remove-data to remove them)."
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
[[ $RemoveConfig -eq 1 ]] || msg "  - configuration in ${config_dir}/p4proxyprometheus.yaml (install_p4proxyprom.sh refuses to run while it exists; use --remove-config or move it aside before installing again)"
[[ $RemoveData -eq 1 ]] || msg "  - collected proxy metrics in ${metrics_dir}"
[[ $node_exporter_action == remove ]] && msg "  - the node_exporter OS user (remove with: userdel node_exporter)"
msg ""
msg "To install again: ./install_p4proxyprom.sh <instance> (re-pass any -b / -m / -c / -u options you used)."
