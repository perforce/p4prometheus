#!/bin/bash
# Sandbox tests for uninstall_p4prom.sh, uninstall_prom_graf.sh and the un_* helpers in
# p4prom_common.sh. Everything happens in a temporary directory using -c/-b/-m/-d, with a fake
# systemctl first in PATH, so no real service is touched. The tests are skipped (exit 0) if this
# host already has units that the scripts would act on, or when not run as root.
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
scripts=$(cd "$here/.." && pwd)

if [[ $(id -u) -ne 0 ]]; then
    echo "SKIP: uninstall tests need root"
    exit 0
fi
for u in p4prometheus p4metrics p4monitor_locks node_exporter vmagent prometheus alertmanager victoria-metrics pushgateway pint; do
    for ext in service timer; do
        if [[ -f "/etc/systemd/system/$u.$ext" ]]; then
            echo "SKIP: /etc/systemd/system/$u.$ext exists on this host; not safe to run"
            exit 0
        fi
    done
done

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
export PATH="$work/fakebin:$PATH"
export FAKE_SYSTEMCTL_LOG="$work/systemctl.log"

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

if [[ $fails -ne 0 ]]; then
    echo "FAILED: $fails check(s)"
    exit 1
fi
echo "PASS: uninstall helpers, uninstall_p4prom.sh and uninstall_prom_graf.sh"
