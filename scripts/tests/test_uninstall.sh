#!/bin/bash
# Sandbox tests for uninstall_p4prom.sh, uninstall_prom_graf.sh, uninstall_p4proxyprom.sh and the
# un_* helpers in p4prom_common.sh. Everything happens in a temporary directory using -c/-b/-m/-d,
# with a fake systemctl first in PATH and UN_SYSTEMD_DIR pointing at a temporary directory, so no
# real service or unit file is touched. The tests are skipped (exit 0) when not run as root.
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
scripts=$(cd "$here/.." && pwd)

if [[ $(id -u) -ne 0 ]]; then
    echo "SKIP: uninstall tests need root"
    exit 0
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fails=0
check() {  # check <description> <command...>
    local desc=$1; shift
    if "$@"; then echo "ok   - $desc"; else echo "FAIL - $desc"; fails=$((fails + 1)); fi
}
gone()   { [[ ! -e "$1" && ! -L "$1" ]]; }
exists() { [[ -e "$1" || -L "$1" ]]; }

mkdir -p "$work/fakebin"
cat > "$work/fakebin/systemctl" <<'EOF'
#!/bin/sh
echo "systemctl $*" >> "${FAKE_SYSTEMCTL_LOG:-/dev/null}"
exit 0
EOF
chmod 755 "$work/fakebin/systemctl"
# semanage is slow (seconds per call on Rocky) and must not touch the host policy in a sandbox
printf '#!/bin/sh\nexit 0\n' > "$work/fakebin/semanage"
chmod 755 "$work/fakebin/semanage"
export PATH="$work/fakebin:$PATH"
export FAKE_SYSTEMCTL_LOG="$work/systemctl.log"
mkdir -p "$work/units"
export UN_SYSTEMD_DIR="$work/units"
export UN_METRICS_LINK="$work/p4_metrics_link"

# ---- helper unit tests -------------------------------------------------
# shellcheck source=../p4prom_common.sh
source "$scripts/p4prom_common.sh"
for bad in "" / /etc /usr/local/bin /var/lib relative/path /etc/../usr/x "/tmp/a b/c" '/tmp/a*/c' /p4/common/bin; do
    check "un_path_is_safe rejects '$bad'" bash -c "! (source '$scripts/p4prom_common.sh'; un_path_is_safe '$bad')"
done
for good in /etc/prometheus /usr/local/bin/prometheus /var/lib/prometheus /p4/common/site/bin/x /hxlogs/metrics/a.prom; do
    check "un_path_is_safe accepts $good" bash -c "source '$scripts/p4prom_common.sh'; un_path_is_safe '$good'"
done
printf 'A=1\nB="two words"\nC=%s\n' "'quoted'" > "$work/state.env"
check "un_state_value reads a plain value"   [ "$(un_state_value "$work/state.env" A)" = "1" ]
check "un_state_value strips double quotes"  [ "$(un_state_value "$work/state.env" B)" = "two words" ]
check "un_state_value strips single quotes"  [ "$(un_state_value "$work/state.env" C)" = "quoted" ]
check "un_state_value of a missing key is empty" [ -z "$(un_state_value "$work/state.env" Z)" ]

# ---- uninstall_p4prom.sh ------------------------------------------------
setup_p4d() {
    rm -rf "$work/p4d"
    mkdir -p "$work/p4d/config" "$work/p4d/bin" "$work/p4d/metrics"
    local f
    for f in node_exporter p4prometheus p4metrics; do : > "$work/p4d/bin/$f"; done
    for f in monitor_locks.py p4monitor_locks.sh check_for_updates.sh; do : > "$work/p4d/bin/$f"; done
    : > "$work/p4d/bin/unrelated.sh"
    for f in p4prometheus.yaml p4metrics.yaml p4metrics.env p4monitor_locks.yaml p4monitor_locks.env; do : > "$work/p4d/config/$f"; done
    : > "$work/p4d/config/other.yaml"
    : > "$work/p4d/metrics/p4_cmds.prom"
    : > "$work/p4d/metrics/not_ours.txt"
    printf 'USE_SDP=0\nLOCAL_BIN_DIR=%s\nMETRICS_ROOT=%s\nP4PROM_BIN_DIR=%s\n' \
        "$work/p4d/bin" "$work/p4d/metrics" "$work/p4d/config" > "$work/p4d/config/p4prom_install.env"
}
run_p4d() { bash "$scripts/uninstall_p4prom.sh" -nosdp -c "$work/p4d/config" "$@" < /dev/null > "$work/out.log" 2>&1; }

setup_p4d
run_p4d --dry-run
check "p4d: --dry-run exits 0" [ $? -eq 0 ]
check "p4d: --dry-run removes nothing" exists "$work/p4d/bin/p4prometheus"
check "p4d: --dry-run says nothing was changed" grep -q "Dry run: nothing was changed" "$work/out.log"

run_p4d
check "p4d: refuses without --yes when there is no terminal" [ $? -ne 0 ]
check "p4d: refusal leaves files in place" exists "$work/p4d/bin/p4prometheus"

run_p4d --yes
check "p4d: --yes exits 0" [ $? -eq 0 ]
for f in node_exporter p4prometheus p4metrics monitor_locks.py p4monitor_locks.sh check_for_updates.sh; do
    check "p4d: default removes bin/$f" gone "$work/p4d/bin/$f"
done
check "p4d: default removes the state file" gone "$work/p4d/config/p4prom_install.env"
check "p4d: default keeps unrelated files in bin" exists "$work/p4d/bin/unrelated.sh"
check "p4d: default keeps configuration" exists "$work/p4d/config/p4prometheus.yaml"
check "p4d: default keeps secrets file" exists "$work/p4d/config/p4metrics.env"
check "p4d: default keeps metrics" exists "$work/p4d/metrics/p4_cmds.prom"

setup_p4d
run_p4d --purge --yes
check "p4d: --purge exits 0" [ $? -eq 0 ]
for f in p4prometheus.yaml p4metrics.yaml p4metrics.env p4monitor_locks.yaml p4monitor_locks.env; do
    check "p4d: --purge removes config/$f" gone "$work/p4d/config/$f"
done
check "p4d: --purge keeps other config files" exists "$work/p4d/config/other.yaml"
check "p4d: --purge removes .prom files" gone "$work/p4d/metrics/p4_cmds.prom"
check "p4d: --purge keeps non-.prom files" exists "$work/p4d/metrics/not_ours.txt"
check "p4d: --purge keeps the metrics directory itself" exists "$work/p4d/metrics"

setup_p4d
run_p4d --yes
run_p4d --yes
check "p4d: a second run is a no-op that exits 0" [ $? -eq 0 ]
check "p4d: a second run says there is nothing to do" grep -q "Nothing to do" "$work/out.log"

# metrics symlink: removed only in SDP mode and only when it points at our metrics directory
setup_p4d
mkdir -p "$work/p4d/sdp_config"
ln -s "$work/p4d/metrics" "$UN_METRICS_LINK"
bash "$scripts/uninstall_p4prom.sh" -nosdp -c "$work/p4d/config" --yes < /dev/null > "$work/out.log" 2>&1
check "p4d: a metrics link is left alone in -nosdp mode" [ -L "$UN_METRICS_LINK" ]
rm -f "$UN_METRICS_LINK"; setup_p4d
ln -s "$work/p4d/other" "$UN_METRICS_LINK"
bash "$scripts/uninstall_p4prom.sh" -c "$work/p4d/config" -b "$work/p4d/bin" -m "$work/p4d/metrics" --yes < /dev/null > "$work/out.log" 2>&1
check "p4d: SDP mode keeps a metrics link that points somewhere else" [ -L "$UN_METRICS_LINK" ]
rm -f "$UN_METRICS_LINK"; setup_p4d
ln -s "$work/p4d/metrics" "$UN_METRICS_LINK"
bash "$scripts/uninstall_p4prom.sh" -c "$work/p4d/config" -b "$work/p4d/bin" -m "$work/p4d/metrics" --yes < /dev/null > "$work/out.log" 2>&1
check "p4d: SDP mode removes the metrics link that points at our metrics directory" bash -c "[ ! -L '$UN_METRICS_LINK' ]"
rm -f "$UN_METRICS_LINK"

# ---- uninstall_prom_graf.sh ---------------------------------------------
setup_mon() {
    rm -rf "$work/mon"
    mkdir -p "$work/mon/bin" "$work/mon/data/prometheus" "$work/mon/data/victoria-metrics" "$work/mon/data/other"
    local f
    for f in prometheus promtool alertmanager amtool node_exporter ytt victoria-metrics-prod vmagent-prod; do : > "$work/mon/bin/$f"; done
    : > "$work/mon/bin/keepme"
    : > "$work/mon/data/prometheus/chunk"
}
run_mon() { bash "$scripts/uninstall_prom_graf.sh" -d "$work/mon/data" -b "$work/mon/bin" "$@" < /dev/null > "$work/out.log" 2>&1; }

setup_mon
run_mon --dry-run
check "mon: --dry-run exits 0 and removes nothing" bash -c "[ $? -eq 0 ] && [ -e '$work/mon/bin/prometheus' ]"
run_mon --yes
check "mon: --yes exits 0" [ $? -eq 0 ]
for f in prometheus promtool alertmanager amtool node_exporter ytt victoria-metrics-prod vmagent-prod; do
    check "mon: default removes bin/$f" gone "$work/mon/bin/$f"
done
check "mon: default keeps unrelated bin files" exists "$work/mon/bin/keepme"
check "mon: default keeps data" exists "$work/mon/data/prometheus/chunk"

setup_mon
run_mon --remove-data --yes
check "mon: --remove-data exits 0" [ $? -eq 0 ]
check "mon: --remove-data removes prometheus data" gone "$work/mon/data/prometheus"
check "mon: --remove-data removes victoria-metrics data" gone "$work/mon/data/victoria-metrics"
check "mon: --remove-data never removes the data root" exists "$work/mon/data"
check "mon: --remove-data keeps directories it did not create" exists "$work/mon/data/other"

# ---- node_exporter is shared between roles ------------------------------
touch_unit() { : > "$work/units/$1.service"; }
rm -f "$work"/units/*

# P4 Server uninstall must leave node_exporter alone when a proxy (or monitoring stack) uses it
setup_p4d
touch_unit node_exporter; touch_unit p4prometheus; touch_unit p4proxyprometheus
run_p4d --yes
check "shared: P4 Server uninstall removes its own unit" gone "$work/units/p4prometheus.service"
check "shared: P4 Server uninstall keeps node_exporter unit when a proxy exists" exists "$work/units/node_exporter.service"
check "shared: P4 Server uninstall keeps the node_exporter binary when a proxy exists" exists "$work/p4d/bin/node_exporter"
check "shared: P4 Server uninstall keeps the proxy unit" exists "$work/units/p4proxyprometheus.service"
rm -f "$work"/units/*

# monitoring uninstall must leave node_exporter alone when a proxy uses it
setup_mon
touch_unit node_exporter; touch_unit prometheus; touch_unit p4proxyprometheus
run_mon --yes
check "shared: monitoring uninstall removes the prometheus unit" gone "$work/units/prometheus.service"
check "shared: monitoring uninstall keeps node_exporter unit when a proxy exists" exists "$work/units/node_exporter.service"
check "shared: monitoring uninstall keeps the node_exporter binary when a proxy exists" exists "$work/mon/bin/node_exporter"
rm -f "$work"/units/*

# ---- uninstall_p4proxyprom.sh ---------------------------------------------
setup_proxy() {  # setup_proxy <manage_node_exporter 0|1|none>
    rm -rf "$work/px"; rm -f "$work"/units/*
    mkdir -p "$work/px/config" "$work/px/bin" "$work/px/metrics"
    : > "$work/px/bin/p4proxyprometheus"; : > "$work/px/bin/node_exporter"
    echo 'p4p_log: x' > "$work/px/config/p4proxyprometheus.yaml"
    : > "$work/px/metrics/p4_proxy-1.prom"; : > "$work/px/metrics/other.prom"
    touch_unit p4proxyprometheus; touch_unit node_exporter
    if [[ $1 != none ]]; then
        printf 'proxy_user=perforce\nproxy_group=perforce\nproxy_metrics_dir=%s\nproxy_bin_dir=%s\nproxy_config_dir=%s\nproxy_manage_node_exporter=%s\n' \
            "$work/px/metrics" "$work/px/bin" "$work/px/config" "$1" > "$work/px/config/p4proxyprom_install.env"
    fi
}
run_px() { bash "$scripts/uninstall_p4proxyprom.sh" -c "$work/px/config" "$@" < /dev/null > "$work/out.log" 2>&1; }

setup_proxy 1
run_px --dry-run
check "proxy: --dry-run exits 0 and removes nothing" bash -c "[ $? -eq 0 ] && [ -e '$work/px/bin/p4proxyprometheus' ] && [ -e '$work/units/p4proxyprometheus.service' ]"
run_px
check "proxy: refuses without --yes when there is no terminal" [ $? -ne 0 ]
run_px --yes
check "proxy: --yes exits 0" [ $? -eq 0 ]
check "proxy: removes the proxy unit" gone "$work/units/p4proxyprometheus.service"
check "proxy: removes the proxy binary" gone "$work/px/bin/p4proxyprometheus"
check "proxy: removes node_exporter unit when the installer installed it" gone "$work/units/node_exporter.service"
check "proxy: removes node_exporter binary when the installer installed it" gone "$work/px/bin/node_exporter"
check "proxy: removes the state file" gone "$work/px/config/p4proxyprom_install.env"
check "proxy: default keeps configuration" exists "$work/px/config/p4proxyprometheus.yaml"
check "proxy: default keeps metrics" exists "$work/px/metrics/p4_proxy-1.prom"

setup_proxy 1
run_px --purge --yes
check "proxy: --purge removes configuration" gone "$work/px/config/p4proxyprometheus.yaml"
check "proxy: --purge removes the proxy metrics file" gone "$work/px/metrics/p4_proxy-1.prom"
check "proxy: --purge keeps other .prom files" exists "$work/px/metrics/other.prom"

setup_proxy 0
run_px --purge --yes
check "proxy: reused node_exporter unit is kept" exists "$work/units/node_exporter.service"
check "proxy: reused node_exporter binary is kept" exists "$work/px/bin/node_exporter"
check "proxy: proxy unit still removed when node_exporter was reused" gone "$work/units/p4proxyprometheus.service"
check "proxy: metrics directory is kept when node_exporter was reused" exists "$work/px/metrics"

setup_proxy none
run_px --yes
check "proxy: with no state file node_exporter is left alone" exists "$work/units/node_exporter.service"
check "proxy: with no state file the proxy is still removed" gone "$work/units/p4proxyprometheus.service"

setup_proxy 1
touch_unit p4prometheus
run_px --yes
check "proxy: node_exporter kept when the P4 Server role uses it" exists "$work/units/node_exporter.service"
check "proxy: node_exporter binary kept when the P4 Server role uses it" exists "$work/px/bin/node_exporter"

setup_proxy 1
run_px --yes; run_px --yes
check "proxy: a second run is a no-op that exits 0" [ $? -eq 0 ]
check "proxy: a second run says there is nothing to do" grep -q "Nothing to do" "$work/out.log"

if [[ $fails -ne 0 ]]; then
    echo "FAILED: $fails check(s)"
    exit 1
fi
echo "PASS: uninstall helpers, uninstall_p4prom.sh, uninstall_prom_graf.sh and uninstall_p4proxyprom.sh"
