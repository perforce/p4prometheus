#!/bin/bash
# Removes what install_prom_graf.sh installed on the monitoring server: Prometheus, Alertmanager,
# VictoriaMetrics, node_exporter (and Pushgateway / pint if they were installed), with their
# systemd units and the updater state file. Grafana is left alone unless --remove-grafana is given.
# This is the monitoring-server counterpart of uninstall_p4prom.sh (P4 Servers).
#
# Safe by default: it asks for confirmation, supports --dry-run, and keeps your configuration
# and collected data unless you ask for them to be removed too. It never downloads anything.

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

# Defaults, as used by install_prom_graf.sh. The state file it wrote overrides them;
# command line options override both.
data_root="/var/lib"
bin_dir="/usr/local/bin"
state_file="/etc/p4prometheus-monitoring/install.env"

# ============================================================

function usage
{
    declare errorMessage=${2:-Unset}

    if [[ "$errorMessage" != Unset ]]; then
        echo -e "\\n\\nUsage Error:\\n\\n$errorMessage\\n\\n" >&2
    fi

# tag::includeManual[]
    echo "USAGE for uninstall_prom_graf.sh:

uninstall_prom_graf.sh [-d <data_root>] [-b <bin_dir>] [--remove-config] [--remove-data]
        [--remove-grafana] [--purge] [--dry-run] [--yes]

or

uninstall_prom_graf.sh -h

Removes what install_prom_graf.sh installed on this monitoring server:
 - the prometheus, alertmanager, victoria-metrics and node_exporter systemd units
   (and pushgateway and pint, if installed), stopped and disabled
 - their binaries in the bin directory, including ytt
 - the updater state file (/etc/p4prometheus-monitoring/install.env)

Kept unless you ask otherwise:
 - configuration: /etc/prometheus and /etc/alertmanager (targets, rules, alerting
   configuration and notification secrets), and the dashboards and data source that
   -grafana-setup provisioned into Grafana: --remove-config
 - data: the prometheus, victoria-metrics, alertmanager and pushgateway directories under
   the data root (collected metrics): --remove-data
 - Grafana itself (the package, its configuration, database and plugins), which may be
   used for more than P4Prometheus: --remove-grafana (stops Grafana, removes the package,
   its repository definition, /etc/grafana, /var/lib/grafana and /var/log/grafana)
 - --purge is --remove-config and --remove-data together; it does not remove Grafana.

The data root itself (for example a dedicated volume) is never removed; only the
subdirectories the installer created in it. A directory that is a mount point is skipped.

Never removed: the OS users the installer created, and packages such as jq.

Options:
    -d <data_root>        Data root used at install time. Default: from the state file, else /var/lib.
    -b <bin_dir>          Binary directory used at install time. Default: from the state file, else /usr/local/bin.
    --remove-config       Also remove configuration, secrets and the provisioned Grafana dashboards/data source.
    --remove-data         Also remove the collected metrics and alert state.
    --remove-grafana      Also stop and remove Grafana, its repository, configuration and data.
    --purge               Same as --remove-config --remove-data.
    --dry-run             Show what would be removed and change nothing.
    --yes                 Do not prompt for confirmation (needed when there is no terminal).
    -h                    Display this message.

Must be run as root or via sudo. Run with --dry-run first.

Examples:
./uninstall_prom_graf.sh --dry-run
./uninstall_prom_graf.sh
./uninstall_prom_graf.sh --purge --remove-grafana --yes
./uninstall_prom_graf.sh -d /data -b /opt/monitoring/bin --dry-run

"
# end::includeManual[]
}

# Command Line Processing

declare -i shiftArgs=0
declare -i RemoveConfig=0
declare -i RemoveData=0
declare -i RemoveGrafana=0
declare -i DryRun=0
declare -i AssumeYes=0
declare opt_data_root=""
declare opt_bin_dir=""

while [[ $# -gt 0 ]]; do
    case $1 in
        (-h) usage -h; exit 1;;
        (-d) [[ $# -ge 2 ]] || { usage -h "Option -d needs a value."; exit 1; }; opt_data_root="$2"; shiftArgs=1;;
        (-b) [[ $# -ge 2 ]] || { usage -h "Option -b needs a value."; exit 1; }; opt_bin_dir="$2"; shiftArgs=1;;
        (--remove-config) RemoveConfig=1;;
        (--remove-data) RemoveData=1;;
        (--remove-grafana) RemoveGrafana=1;;
        (--purge) RemoveConfig=1; RemoveData=1;;
        (--dry-run|--dry.run) DryRun=1;;
        (--yes|-y) AssumeYes=1;;
        (-*) usage -h "Unknown command line option ($1)."; exit 1;;
        (*) usage -h "Unexpected argument ($1)."; exit 1;;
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

if [[ -f "$state_file" ]]; then
    msg "Reading install state from $state_file"
    st=$(un_state_value "$state_file" DATA_ROOT); [[ -n "$st" ]] && data_root=$st
    st=$(un_state_value "$state_file" BIN_DIR);   [[ -n "$st" ]] && bin_dir=$st
else
    msg "No install state file at $state_file; using defaults and any options given."
fi
[[ -n "$opt_data_root" ]] && data_root=$opt_data_root
[[ -n "$opt_bin_dir" ]] && bin_dir=$opt_bin_dir

# These are directories things are removed from or below, not removed themselves; every removal
# is checked again by the un_* helpers. Here only reject values that cannot be right.
for p in "$data_root" "$bin_dir"; do
    [[ "$p" == /?* && "$p" != *..* && "$p" != *[[:space:]]* ]] || bail "Not an absolute directory path: '$p'"
done

grafana_pkg_installed() {
    if command -v dpkg >/dev/null 2>&1; then
        dpkg -s grafana >/dev/null 2>&1
    elif command -v rpm >/dev/null 2>&1; then
        rpm -q grafana >/dev/null 2>&1
    else
        return 1
    fi
}

# node_exporter is shared with the P4 Server role (install_p4prom.sh) and the P4 Proxy role
# (install_p4proxyprom.sh). On a host that has either, leave it for that role's uninstaller so this
# run cannot silently stop its metrics.
shared_node_exporter=0
if [[ -f "${UN_SYSTEMD_DIR:-/etc/systemd/system}/p4prometheus.service" || -f "${UN_SYSTEMD_DIR:-/etc/systemd/system}/p4metrics.service" \
        || -f "${UN_SYSTEMD_DIR:-/etc/systemd/system}/p4proxyprometheus.service" ]]; then
    shared_node_exporter=1
fi

remove_everything() {
    UN_COUNT=0
    local svc f

    msg "Services:"
    for svc in pint pushgateway prometheus alertmanager victoria-metrics node_exporter; do
        if [[ "$svc" == node_exporter && $shared_node_exporter -eq 1 ]]; then
            msg "  skipped: node_exporter is also used by another role on this host (P4 Server or P4 Proxy); uninstall that role to remove it"
            continue
        fi
        un_unit "$svc"
    done
    un_finish_units

    msg "Binaries:"
    for f in prometheus promtool alertmanager amtool node_exporter pushgateway pint ytt \
             victoria-metrics-prod vmagent-prod vmalert-prod vmauth-prod vmbackup-prod vmrestore-prod vmctl-prod; do
        [[ "$f" == node_exporter && $shared_node_exporter -eq 1 ]] && continue
        # vmagent-prod is also installed by install_p4prom.sh -push; keep it while that service exists.
        [[ "$f" == vmagent-prod && -f "${UN_SYSTEMD_DIR:-/etc/systemd/system}/vmagent.service" ]] && continue
        un_file "${bin_dir}/${f}"
        un_selinux_context "${bin_dir}/${f}"
    done

    msg "Install state:"
    un_file "$state_file"
    un_rmdir_if_empty "$(dirname "$state_file")"

    if [[ $RemoveConfig -eq 1 ]]; then
        msg "Configuration and secrets (--remove-config):"
        un_dir /etc/prometheus
        un_dir /etc/alertmanager
        un_file /etc/grafana/provisioning/datasources/p4prometheus-victoria-metrics.yaml
        un_file /etc/grafana/provisioning/dashboards/p4prometheus-dashboards.yaml
        un_dir /var/lib/grafana/dashboards/p4prometheus
    fi

    if [[ $RemoveData -eq 1 ]]; then
        msg "Collected data (--remove-data), under ${data_root}:"
        for f in prometheus victoria-metrics alertmanager pushgateway; do
            un_dir "${data_root%/}/${f}"
        done
    fi

    if [[ $RemoveGrafana -eq 1 ]]; then
        msg "Grafana (--remove-grafana):"
        if [[ -f /usr/lib/systemd/system/grafana-server.service || -f /lib/systemd/system/grafana-server.service ]]; then
            UN_COUNT+=1
            if [[ "$UN_MODE" == "plan" ]]; then
                msg "  - stop and disable grafana-server"
            else
                systemctl disable --now grafana-server >/dev/null 2>&1 || true
                msg "  removed: grafana-server stopped and disabled"
            fi
        fi
        if grafana_pkg_installed; then
            UN_COUNT+=1
            if [[ "$UN_MODE" == "plan" ]]; then
                msg "  - the grafana package"
            else
                if command -v apt-get >/dev/null 2>&1; then
                    DEBIAN_FRONTEND=noninteractive apt-get purge -y grafana >/dev/null 2>&1 || msg "  Warning: could not remove the grafana package"
                elif command -v dnf >/dev/null 2>&1; then
                    dnf remove -y grafana >/dev/null 2>&1 || msg "  Warning: could not remove the grafana package"
                else
                    yum remove -y grafana >/dev/null 2>&1 || msg "  Warning: could not remove the grafana package"
                fi
                msg "  removed: the grafana package"
            fi
        fi
        un_file /etc/yum.repos.d/grafana.repo
        un_file /etc/apt/sources.list.d/grafana.list
        un_file /usr/share/keyrings/grafana-archive-keyring.gpg
        un_dir /etc/grafana
        un_dir /var/lib/grafana
        un_dir /var/log/grafana
        un_dir /usr/share/grafana
        un_file /etc/sysconfig/grafana-server
        un_file /etc/default/grafana-server
        [[ "${data_root%/}" == "/var/lib" ]] || un_dir "${data_root%/}/grafana"
    fi

    if [[ $UN_COUNT -eq 0 ]]; then
        msg "  (nothing found to remove)"
    fi
}

msg ""
msg "uninstall_prom_graf.sh: this will remove the P4Prometheus monitoring stack from this server."
msg "  Data root: ${data_root}    Binary directory: ${bin_dir}"
[[ $RemoveConfig -eq 1 ]] || msg "  Configuration in /etc/prometheus and /etc/alertmanager will be KEPT (use --remove-config to remove it)."
[[ $RemoveData -eq 1 ]] || msg "  Collected data under ${data_root} will be KEPT (use --remove-data to remove it)."
[[ $RemoveGrafana -eq 1 ]] || msg "  Grafana will be left installed and running (use --remove-grafana to remove it)."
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
[[ $RemoveConfig -eq 1 ]] || msg "  - configuration in /etc/prometheus and /etc/alertmanager (a later install_prom_graf.sh run reuses it)"
[[ $RemoveData -eq 1 ]] || msg "  - collected data under ${data_root}"
[[ $RemoveGrafana -eq 1 ]] || msg "  - Grafana (still running, with the provisioned data source and dashboards unless --remove-config was used)"
msg "  - the prometheus, alertmanager, node_exporter and pushgateway OS users (remove with userdel), and packages such as jq"
msg ""
msg "To install again: ./install_prom_graf.sh (re-pass any -d / -b / -r / -target options you used)."
