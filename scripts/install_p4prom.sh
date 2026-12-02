#!/bin/bash
# Installs the following: p4prometheus, node_exporter and monitor_metrics.sh
#
# First version assumes SDP environment.
#

# shellcheck disable=SC2128
if [[ -z "${BASH_VERSINFO}" ]] || [[ -z "${BASH_VERSINFO[0]}" ]] || [[ ${BASH_VERSINFO[0]} -lt 4 ]]; then
    echo "This script requires Bash version >= 4";
    exit 1;
fi

# ============================================================
# Configuration section

# This might also be /hxlogs/metrics or passed as a parameter (with -m flag)
metrics_root=/hxlogs/metrics
# This is for SDP installs only
metrics_link=/p4/metrics
# Just in case you want to customize this
local_bin_dir=/usr/local/bin
# To avoid issues with SELinux, install service config files into /var/vmagent
vmagent_config_dir="/var/vmagent"
# Air-gap: set to a directory of pre-staged release tarballs to skip downloads
local_tarballs_dir=""

VER_NODE_EXPORTER="1.12.1"
VER_P4PROMETHEUS="0.12.0"
VER_VICTORIA_METRICS="1.153.0"

# Default to amd but allow arm architecture
arch="amd64"
[[ $(uname -p) == 'aarch64' ]] && arch="arm64"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMMON_LIB="${SCRIPT_DIR}/p4prom_common.sh"
if [[ ! -f "$COMMON_LIB" ]]; then
    COMMON_LIB_URL="https://raw.githubusercontent.com/perforce/p4prometheus/master/scripts/p4prom_common.sh"
    echo "Common library missing: $COMMON_LIB"
    echo "Attempting download from $COMMON_LIB_URL"
    if command -v wget >/dev/null 2>&1; then
        wget -q -O "$COMMON_LIB" "$COMMON_LIB_URL" || {
            echo "Error: Failed to download common library with wget"
            exit 1
        }
    elif command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$COMMON_LIB" "$COMMON_LIB_URL" || {
            echo "Error: Failed to download common library with curl"
            exit 1
        }
    else
        echo "Error: Missing common library and neither wget nor curl is available"
        exit 1
    fi
fi
# shellcheck source=p4prom_common.sh
source "$COMMON_LIB" || { echo "Error: Failed to source common library $COMMON_LIB"; exit 1; }

# ============================================================

function usage
{
   declare errorMessage=${2:-Unset}
 
   if [[ "$errorMessage" != Unset ]]; then
      echo -e "\\n\\nUsage Error:\\n\\n$errorMessage\\n\\n" >&2
   fi
 
# tag::includeManual[]
    echo "USAGE for install_p4prom.sh:

install_p4prom.sh [<instance> | -nosdp] [-m <metrics_root>] [-osuser <osuser>]
        [-p <P4PORT>] [-u <p4user>] [-c <p4prom_config_dir>]
        [-b <bin_dir>] [--local-tarballs-dir <path>] [-push]

   or

install_p4prom.sh -h

    <metrics_root>        Directory where metrics will be written - default: $metrics_root
    <osuser>              OS user running p4d; used for file ownership and crontab
    <P4PORT>              P4PORT to use within installed scripts
    <P4USER>              P4USER to use within installed scripts
    <p4prom_config_dir>   Directory for p4prometheus config files (non-SDP installs)
                          Default: /etc/p4prometheus
    -b <bin_dir>          Directory for installed binaries - default: $local_bin_dir
    --local-tarballs-dir  Directory of pre-staged release tarballs (air-gap installs).
                          Skips all downloads; file names must match GitHub release assets.
    -push                 Install vmagent service/configuration in /var/vmagent.
                          Not relevant for most installations.

IMPORTANT: Specify either the installed SDP instance (e.g. 1), or -nosdp and other parameters

WARNING: If using -nosdp, ensure P4PORT and P4USER are provided or set in environment,
    and that you can connect (e.g. 'p4 trust' done, already logged in)

Examples:

./install_p4prom.sh 1
./install_p4prom.sh hw
./install_p4prom.sh -nosdp -m /p4metrics -u perforce -p 1666 -u p4admin -c /p4/p4prometheus

"
# end::includeManual[]
}

# Command Line Processing
 
declare -i shiftArgs=0
declare -i UseSDP=1
declare -i SELinuxEnabled=0
declare -i InstallVMAgent=0
declare OsUser=""
declare p4port=""
declare p4user=""
declare P4LOG=""
declare P4SERVERID=""
declare p4prom_config_dir=""

set +u
while [[ $# -gt 0 ]]; do
    case $1 in
        (-h) usage -h  && exit 1;;
        # (-man) usage -man;;
        (-nosdp) UseSDP=0;;
        (-m) metrics_root=$2; shiftArgs=1;;
        (-osuser) OsUser="$2"; shiftArgs=1;;
        (-p) p4port="$2"; shiftArgs=1;;
        (-u) p4user="$2"; shiftArgs=1;;
        (-push) InstallVMAgent=1;;
        (-c) p4prom_config_dir="$2"; shiftArgs=1;;
        (-b) local_bin_dir="$2"; shiftArgs=1;;
        (--local-tarballs-dir) local_tarballs_dir="$2"; shiftArgs=1;;
        (-*) usage -h "Unknown command line option ($1)." && exit 1;;
        (*) export SDP_INSTANCE=$1;;
    esac
 
    # Shift (modify $#) the appropriate number of times.
    shift; while [[ "$shiftArgs" -gt 0 ]]; do
        [[ $# -eq 0 ]] && usage -h "Incorrect number of arguments."
        shiftArgs=$shiftArgs-1
        shift
    done
done
set -u

if [[ $(id -u) -ne 0 ]]; then
   echo "$0 can only be run as root or via sudo"
   exit 1
fi

preflight_check_dirs -b "$local_bin_dir" "/usr/local/bin" -m "$metrics_root" "/hxlogs/metrics"

# Air-gap installs read local files and never download, so wget is not required there.
[[ -n "$local_tarballs_dir" ]] || command -v wget 2> /dev/null || bail "Failed to find wget in path"

if command -v getenforce > /dev/null; then
    selinux=$(getenforce)
    [[ "$selinux" == "Enforcing" ]] && SELinuxEnabled=1
fi

if [[ $UseSDP -eq 1 ]]; then
    SDP_INSTANCE=${SDP_INSTANCE:-Unset}
    SDP_INSTANCE=${1:-$SDP_INSTANCE}
    if [[ $SDP_INSTANCE == Unset ]]; then
        echo -e "\\nError: Instance parameter not supplied.\\n"
        echo "You must supply the Perforce SDP instance as a parameter to this script. E.g."
        echo "    install_p4prom.sh 1"
        exit 1
    fi

    # Find OSGROUP for ownership permissions - group of /p4 dir itself.
    # stat preserves group names containing spaces.
    OSGROUP=$(stat -c '%G' /p4)

    # Load SDP controlled shell environment.
    # shellcheck disable=SC1091
    source /p4/common/bin/p4_vars "$SDP_INSTANCE" ||\
    { echo -e "\\nError: Failed to load SDP environment.\\n"; exit 1; }

    p4="$P4BIN -u $P4USER -p $P4PORT"
    $p4 info -s || bail "Can't connect to P4PORT: $P4PORT"
    # site/config is guaranteed not to be touched by SDP upgrades (unlike common/config)
    p4prom_config_dir="/p4/common/site/config"
    p4prom_bin_dir="/p4/common/site/bin"
else
    SDP_INSTANCE=""
    p4port=${p4port:-$P4PORT}
    p4user=${p4user:-$P4USER}
    OSUSER="$OsUser"
    OSGROUP=$(id -gn "$OSUSER")
    p4="p4 -u $p4user -p $p4port"
    $p4 info -s || bail "Can't connect to P4PORT: $p4 info -s"
    $p4 login -s || bail "Error - can't run: $p4 login -s"
    P4PORT=$p4port
    P4USER=$p4user
    P4SERVERID=$($p4 info -s | grep "^ServerID" | awk '{print $2}')
    P4LOG=$($p4 configure show P4LOG | awk '{print $1}' | sed -e 's/P4LOG=//')
    [[ -n "$P4SERVERID" ]] || bail "Failed to find P4 serverid value"
    [[ -n "$P4LOG" ]] ||  bail "Failed to find P4LOG value"
    p4prom_config_dir=${p4prom_config_dir:-"/etc/p4prometheus"}
    p4prom_bin_dir="$p4prom_config_dir"
fi

p4prom_config_file="$p4prom_config_dir/p4prometheus.yaml"
p4metrics_config_file="$p4prom_config_dir/p4metrics.yaml"
p4metrics_secrets_file="$p4prom_config_dir/p4metrics.env"
p4monitor_locks_config_file="$p4prom_config_dir/p4monitor_locks.yaml"
p4monitor_locks_secrets_file="$p4prom_config_dir/p4monitor_locks.env"

install_node_exporter () {

    userid="node_exporter"
    if ! grep -q "^$userid:" /etc/passwd ;then
        useradd --no-create-home --shell /bin/false "$userid" || bail "Failed to create user"
        msg "Created user $userid"
    fi

    cd /tmp || bail "Failed to cd to /tmp"
    PVER="$VER_NODE_EXPORTER"
    fname="node_exporter-$PVER.linux-${arch}.tar.gz"
    download_and_untar "$fname" "https://github.com/prometheus/node_exporter/releases/download/v$PVER/$fname"

    tar xvf node_exporter-$PVER.linux-${arch}.tar.gz 
    msg "Installing node_exporter"
    mv node_exporter-$PVER.linux-${arch}/node_exporter ${local_bin_dir}/

    if [[ $SELinuxEnabled -eq 1 ]]; then
        bin_file=${local_bin_dir}/node_exporter
        semanage fcontext -a -t bin_t $bin_file
        restorecon -vF $bin_file
    fi

    ensure_metrics_root_and_link

    service_name="node_exporter"
    service_file="/etc/systemd/system/${service_name}.service"
    msg "Creating service file for ${service_name}"
    write_node_exporter_service_file "${service_file}" "$userid"
    systemd_enable_and_restart "${service_file}" "${service_name}"
}

install_p4prometheus () {

    PVER="$VER_P4PROMETHEUS"
    progname="p4prometheus"
    fname="${progname}.linux-${arch}.gz"
    url="https://github.com/perforce/p4prometheus/releases/download/v$PVER/$fname"
    download_gz "$fname" "$url"

    gunzip "$fname"
    chmod +x "${progname}.linux-${arch}"
    mv "${progname}.linux-${arch}" "${local_bin_dir}/${progname}"

    if [[ $SELinuxEnabled -eq 1 ]]; then
        bin_file="${local_bin_dir}/${progname}"
        semanage fcontext -a -t bin_t "$bin_file"
        restorecon -vF "$bin_file"
    fi

    mkdir -p "$p4prom_config_dir" "$p4prom_bin_dir"
    chown "$OSUSER:$OSGROUP" "$p4prom_config_dir" "$p4prom_bin_dir"

    # Generate HMS-aware wrapper script for SDP fleet environments
    ensure_hms_wrapper_script p4prometheus "Generating"

cat << EOF > "$p4prom_config_file"
# ----------------------
# sdp_instance: SDP instance - typically integer, but can be
# See: https://swarm.workshop.perforce.com/projects/perforce-software-sdp for more
# If this value is blank then it is assumed to be a non-SDP instance.
sdp_instance:   $SDP_INSTANCE

# ----------------------
# log_path: Path to p4d server log - REQUIRED!
#   Recommended to set an absolute path, e.g. /p4/1/logs/log
log_path:       $P4LOG

# ----------------------
# metrics_output: Name of output file to write for processing by node_exporter.
# Ensure that node_exporter user has read access to this folder.
metrics_output: $metrics_root/p4_cmds.prom

# ----------------------
# server_id: Optional - serverid for metrics.
# If SDP install then it will read /p4/<sdp_instance>/root/server.id automatically.
# If non-SDP install, set this field or set server_id_path (this field has preference!)
server_id:      $P4SERVERID

# ----------------------
# server_id_path: Optional - path to server.id file for metrics - only used if non-SDP install.
# If non-SDP install, set either this field, or server_id instead.
# e.g. server_id_path: /opt/perforce/server/root/server.id
server_id_path:      

# ----------------------
# output_cmds_by_user: true/false - Whether to output metrics p4_cmd_user_counter/p4_cmd_user_cumulative_seconds
# Normally this should be set to true as the metrics are useful.
# If you have a p4d instance with thousands of users you may find the number
# of metrics labels is too great (one per distinct user), so set this to false.
output_cmds_by_user: true

# ----------------------
# Optional cumulative command cost metrics. Both default to false.
# Per-user metrics add one series per user.
output_cmd_cost_by_cmd: false
output_cmd_cost_by_user: false

# ----------------------
# Optional rate-limit and MaxCost error breakdowns.
# Per-command defaults to true; per-user defaults to false and may create many series.
output_rate_limit_errors_by_cmd: true
output_rate_limit_errors_by_user: false

# ----------------------
# case_sensitive_server: true/false - if output_cmds_by_user=true then if this value is set to false
# all userids will be written in lowercase - otherwise as they occur in the log file
# If not present, this value will default to true on Windows and false otherwise.
case_sensitive_server: true

# ----------------------
# output_cmds_by_ip: true/false - Whether to output metrics p4_cmd_ip_counter/p4_cmd_ip_cumulative_seconds
# Like output_cmds_by_user this can be an issue for larger sites so defaults to false.
output_cmds_by_ip: false

# ----------------------
# output_cmds_by_user_regex: Specifies a Go regex for users for whom to output
# metrics p4_cmd_user_detail_counter (tracks cmd counts per user/per cmd) and
# p4_cmd_user_detail_cumulative_seconds
# 
# This can be set to values such as: "" (no users), ".*" (all users), or "swarm|jenkins"
# for just those 2 users. The latter is likely to be appropriate in many sites (keep an eye
# on automation users only, without generating thousands of labels for all users)
output_cmds_by_user_regex: ""

# ----------------------
# fail_on_missing_logfile: Due to timing log file might not be there - just wait.
fail_on_missing_logfile: false

EOF

    chown "$OSUSER:$OSGROUP" "$p4prom_config_file"

    service_name="p4prometheus"
    service_file="/etc/systemd/system/${service_name}.service"
    msg "Creating service file for ${service_name}"
    write_p4prometheus_service_file "${service_file}"
    systemd_enable_and_restart "${service_file}" "${service_name}"

}


install_p4metrics () {

    PVER="$VER_P4PROMETHEUS"
    progname="p4metrics"
    fname="${progname}.linux-${arch}.gz"
    url="https://github.com/perforce/p4prometheus/releases/download/v$PVER/$fname"
    download_gz "$fname" "$url"

    gunzip "$fname"
    chmod +x "${progname}.linux-${arch}"
    mv "${progname}.linux-${arch}" "${local_bin_dir}/${progname}"

    if [[ $SELinuxEnabled -eq 1 ]]; then
        bin_file="${local_bin_dir}/${progname}"
        semanage fcontext -a -t bin_t "$bin_file"
        restorecon -vF "$bin_file"
    fi

    mkdir -p "$p4prom_config_dir" "$p4prom_bin_dir"
    chown "$OSUSER:$OSGROUP" "$p4prom_config_dir" "$p4prom_bin_dir"

    # Generate HMS-aware wrapper script for SDP fleet environments
    ensure_hms_wrapper_script p4metrics "Generating"

    write_or_update_p4metrics_config_file
    chown "$OSUSER:$OSGROUP" "$p4metrics_config_file"
    ensure_p4metrics_secrets_file_exists
    migrate_p4metrics_notification_secrets

    service_name="${progname}"
    service_file="/etc/systemd/system/${service_name}.service"
    msg "Creating service file for ${service_name}"
    write_p4metrics_service_file "${service_file}"
    systemd_enable_and_restart "${service_file}" "${service_name}"

    disable_legacy_monitor_metrics_units
    comment_out_legacy_monitor_cron "$OSUSER"
}

install_monitor_locks () {

    if [[ $UseSDP -eq 1 ]]; then
        service_args="$SDP_INSTANCE"
        bin_dir="/p4/common/site/bin"
    else
        service_args="-p $P4PORT -u $P4USER -nosdp -m $metrics_root"
        bin_dir="$local_bin_dir"
    fi

    # We install in /p4/common/site/bin but need to reference the ultimate path without links for SELinux/systemd
    abs_bin_dir=$(readlink -f "$bin_dir")
    cd "$bin_dir" || bail "Failed to cd to $bin_dir"
    ensure_jq
    for scriptname in monitor_locks.py p4monitor_locks.sh; do
        [[ -f "$scriptname" ]] && rm "$scriptname"
        fetch_repo_script "$scriptname" "$bin_dir"
        chmod 755 "$scriptname"
        chown "$OSUSER:$OSGROUP" "$scriptname"
        if [[ $SELinuxEnabled -eq 1 ]]; then
            semanage fcontext -a -t bin_t "$abs_bin_dir/$scriptname"
            restorecon -vF "$abs_bin_dir/$scriptname"
        fi
    done

    bootstrap_monitor_python_env "$bin_dir"

    # Create default p4monitor_locks.yaml if it doesn't already exist
    ensure_p4monitor_locks_config_file_exists
    ensure_p4monitor_locks_secrets_file_exists
    migrate_p4monitor_locks_notification_secrets

    for legacy_service in monitor_metrics monitor_locks; do
        systemctl disable --now "${legacy_service}.timer" 2>/dev/null || true
        systemctl disable --now "${legacy_service}.service" 2>/dev/null || true
        rm -f "/etc/systemd/system/${legacy_service}.service" "/etc/systemd/system/${legacy_service}.timer"
    done

    service_name="p4monitor_locks"
    service_file="/etc/systemd/system/${service_name}.service"
    msg "Creating service file for ${service_name}"
    cat << EOF > "${service_file}"
# p4monitor_locks.service
# Service file to run p4prometheus p4monitor_locks.sh - ensuring single threading

[Unit]
Description=p4prometheus lock monitoring for p4d metrics gathering
Documentation=https://github.com/perforce/p4prometheus/blob/master/README.md
Wants=p4monitor_locks.timer network-online.target
After=network-online.target

[Service]
EnvironmentFile=-${p4monitor_locks_secrets_file}
User=$OSUSER
Type=oneshot
ExecStart=${abs_bin_dir}/p4monitor_locks.sh ${service_args} -c ${p4monitor_locks_config_file}

[Install]
WantedBy=multi-user.target
EOF

    chmod 644 "${service_file}"

    msg "Creating timer file for ${service_name}"
    service_file="/etc/systemd/system/${service_name}.timer"
    cat << EOF > "${service_file}"
# p4monitor_locks.timer
# Timer for service to run p4prometheus p4monitor_locks.sh - ensuring single threading

[Unit]
Description=p4prometheus lock monitoring for p4d metrics gathering
Documentation=https://github.com/perforce/p4prometheus/blob/master/README.md
Requires=p4monitor_locks.service

[Timer]
Unit=p4monitor_locks.service
# Runs once a minute
OnCalendar=*-*-* *:*:00
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF

    chmod 644 "${service_file}"

    systemctl daemon-reload
    systemctl enable "${service_name}.timer"
    systemctl restart "${service_name}.timer"
    systemctl status "${service_name}.timer" --no-pager

    if [[ -n "${local_tarballs_dir:-}" ]]; then
        msg "Air-gap mode: skipping check_for_updates.sh (it needs GitHub access)"
    else
        mon_installer="/tmp/_install_mon.sh"
        cat << EOF > $mon_installer
# Download latest versions
mkdir -p $p4prom_bin_dir
cd $p4prom_bin_dir
for scriptname in check_for_updates.sh; do
    [[ -f "\$scriptname" ]] && rm "\$scriptname"
    echo "downloading \$scriptname"
    wget "https://raw.githubusercontent.com/perforce/p4prometheus/master/scripts/\$scriptname"
    chmod +x "\$scriptname"
    chown "$OSUSER:$OSGROUP" "\$scriptname"
done
EOF

        chmod 755 "$mon_installer"
        sudo -u "$OSUSER" bash "$mon_installer"
        sudo -u "$OSUSER" bash -c "cd $p4prom_bin_dir && ./check_for_updates.sh"
    fi

    if [[ $InstallVMAgent -eq 0 ]]; then
        return
    fi

    VMAGENT_CONFIG_MODE=temp install_vmagent

}

install_node_exporter
install_p4prometheus
install_p4metrics
install_monitor_locks
migrate_sdp_monitor_log_rotation
check_aws_cli_version
systemctl list-timers | grep -E "^NEXT|monitor"

# Write install state file for use by future update_p4prom.sh runs
p4d_state_file="${p4prom_config_dir}/p4prom_install.env"
write_p4d_state_file "$p4d_state_file"

echo "
======================================================================
Installation complete.

Config files:
  p4prometheus:  ${p4prom_config_file}
  p4metrics:     ${p4metrics_config_file}
    p4monitor_locks: ${p4monitor_locks_config_file}

Metrics directory: ${metrics_root}
$(if [[ $UseSDP -eq 1 ]]; then echo "Metrics symlink:   ${metrics_link}"; fi)

Review license_updates in ${p4metrics_config_file}:
  Newly added settings allow expired statistics refresh at 01:00 in the host timezone.
  Fresh statistics or an active calculateStats still permit daytime license polling.
  Existing license_updates settings are preserved.
  Choose an off-hours time allowing the server statistics scan to finish.
  After editing, apply with: sudo systemctl restart p4metrics

$(if [[ $UseSDP -eq 1 ]]; then
echo "HMS note: hostname-specific config files are supported.
  To use a per-host config, create:
    ${p4prom_config_dir}/p4prometheus.\$(hostname -s).yml
    ${p4prom_config_dir}/p4metrics.\$(hostname -s).yml
  These take priority over the site-wide config files."
fi)

Verify metrics are flowing:
    curl localhost:9100/metrics | grep ^p4_

$(if [[ $UseSDP -eq 1 ]]; then echo "    ls -al ${metrics_link}/"; fi)

Ports that may need to be opened in your firewall:
  9100  Node Exporter (metrics - scraped by Prometheus on monitoring server)

Install state saved to: ${p4d_state_file}
  (Future upgrades via update_p4prom.sh will use these paths automatically)
======================================================================"

if [[ $InstallVMAgent -eq 1 ]]; then
echo "
Please start the vmagent service when you have checked its configuration:

    systemctl start vmagent
    systemctl status vmagent --no-pager
"
fi
