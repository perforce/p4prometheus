#!/bin/bash
set -euo pipefail

# shellcheck source=install_p4proxyprom.sh
source "$(dirname "$0")/../install_p4proxyprom.sh"
test_dir=$(mktemp -d)
trap 'rm -f "$test_dir/assets/p4proxyprometheus.linux-amd64.gz" "$test_dir/assets/node_exporter-1.12.1.linux-amd64.tar.gz" "$test_dir/node_exporter-1.12.1.linux-amd64/node_exporter" "$test_dir/bin/p4proxyprometheus" "$test_dir/bin/node_exporter" "$test_dir/other-bin/p4proxyprometheus" "$test_dir/other-bin/node_exporter" "$test_dir/config/p4proxyprometheus.yaml" "$test_dir/config/p4proxyprom_install.env" "$test_dir/other-config/p4proxyprometheus.yaml" "$test_dir/other-config/p4proxyprom_install.env" "$test_dir/systemd/p4proxyprometheus.service" "$test_dir/systemd/node_exporter.service" "$test_dir/other-systemd/p4proxyprometheus.service" "$test_dir/other-systemd/node_exporter.service" "$test_dir/calls" "$test_dir/proxy"; rmdir "$test_dir/assets" "$test_dir/node_exporter-1.12.1.linux-amd64" "$test_dir/bin" "$test_dir/other-bin" "$test_dir/config" "$test_dir/other-config" "$test_dir/systemd" "$test_dir/other-systemd" "$test_dir/metrics" "$test_dir"' EXIT
mkdir "$test_dir/assets" "$test_dir/node_exporter-1.12.1.linux-amd64" "$test_dir/bin" "$test_dir/other-bin" "$test_dir/config" "$test_dir/other-config" "$test_dir/systemd" "$test_dir/other-systemd" "$test_dir/metrics"
proxy_systemd_dir="$test_dir/systemd"
calls="$test_dir/calls"

id() {
    case "$*" in
        -u) echo 0 ;;
        -gn*) echo testgroup ;;
        node_exporter) return 0 ;;
        *) return 1 ;;
    esac
}
stat() { echo 0:600; }
uname() { echo x86_64; }
runuser() { return 0; }
sleep() { :; }
systemctl() {
    printf '%s\n' "$*" >> "$calls"
    if [[ $1 == is-active && $3 == node_exporter.service && ${mock_node_active:-1} == 0 ]]; then
        return 1
    fi
    if [[ $1 == show ]]; then
        case "$2:$4" in
            --property=LoadState:node_exporter.service) echo "${mock_node_load_state:-not-found}" ;;
            --property=User:node_exporter.service) echo node_exporter ;;
            --property=MainPID:node_exporter.service) echo "${mock_node_pid:-0}" ;;
            *) echo not-found ;;
        esac
    fi
}

if [[ -d /proc/self ]]; then
    (
        python3 -c 'import time; time.sleep(30)' "--collector.textfile.directory=$test_dir/metrics" &
        mock_node_pid=$!
        trap 'kill "$mock_node_pid" 2>/dev/null || true; wait "$mock_node_pid" 2>/dev/null || true' EXIT
        /bin/sleep 0.1
        node_args=()
        proxy_read_node_args
        [[ " ${node_args[*]} " == *" --collector.textfile.directory=$test_dir/metrics "* ]]
    )
fi

printf '#!/bin/sh\nexit 0\n' > "$test_dir/proxy"
gzip -c "$test_dir/proxy" > "$test_dir/assets/p4proxyprometheus.linux-amd64.gz"
cp "$test_dir/proxy" "$test_dir/node_exporter-1.12.1.linux-amd64/node_exporter"
tar -czf "$test_dir/assets/node_exporter-1.12.1.linux-amd64.tar.gz" -C "$test_dir" node_exporter-1.12.1.linux-amd64/node_exporter

proxy_main install proxy1 --version 1.2.3 --p4p-log /p4/logs/p4p.log \
    -u perforce -m "$test_dir/metrics" -c "$test_dir/config" -b "$test_dir/bin" \
    --local-tarballs-dir "$test_dir/assets"
grep -Fq "metrics_output: \"$test_dir/metrics/p4_proxy\"" "$test_dir/config/p4proxyprometheus.yaml"
grep -Fq "sdp_instance: \"proxy1\"" "$test_dir/config/p4proxyprometheus.yaml"
grep -Fq -- "--collector.textfile.directory=$test_dir/metrics" "$test_dir/systemd/node_exporter.service"
grep -Fq -- "--config=$test_dir/config/p4proxyprometheus.yaml" "$test_dir/systemd/p4proxyprometheus.service"
[[ -x "$test_dir/bin/p4proxyprometheus" && -x "$test_dir/bin/node_exporter" ]]

echo '# local configuration' >> "$test_dir/config/p4proxyprometheus.yaml"
echo '# local unit' >> "$test_dir/systemd/p4proxyprometheus.service"
proxy_main update --version 1.2.4 -c "$test_dir/config" --local-tarballs-dir "$test_dir/assets"
grep -Fxq '# local configuration' "$test_dir/config/p4proxyprometheus.yaml"
grep -Fxq '# local unit' "$test_dir/systemd/p4proxyprometheus.service"
grep -Fxq 'stop p4proxyprometheus' "$calls"
grep -Fxq 'stop node_exporter' "$calls"

# Older state files did not record node_exporter ownership.
grep -v '^proxy_manage_node_exporter=' "$test_dir/config/p4proxyprom_install.env" > "$test_dir/config/legacy-state"
mv "$test_dir/config/legacy-state" "$test_dir/config/p4proxyprom_install.env"
proxy_main update --version 1.2.4 -c "$test_dir/config" --local-tarballs-dir "$test_dir/assets"

: > "$calls"
printf 'invalid gzip' > "$test_dir/assets/p4proxyprometheus.linux-amd64.gz"
if proxy_main update --version 1.2.5 -c "$test_dir/config" --local-tarballs-dir "$test_dir/assets"; then
    echo "Expected corrupt asset to fail" >&2
    exit 1
fi
if grep -q '^stop ' "$calls"; then
    echo "Stopped services before validating assets" >&2
    exit 1
fi

gzip -c "$test_dir/proxy" > "$test_dir/assets/p4proxyprometheus.linux-amd64.gz"
mock_node_load_state=loaded
proxy_read_node_args() {
    case "${mock_node_mode:-single}" in
        single) node_args=(/usr/local/bin/node_exporter "--collector.textfile.directory=$test_dir/metrics") ;;
        multiple) node_args=(/usr/local/bin/node_exporter --collector.textfile.directory "$test_dir/metrics" "--collector.textfile.directory=$test_dir/other-bin") ;;
        disabled) node_args=(/usr/local/bin/node_exporter --no-collector.textfile "--collector.textfile.directory=$test_dir/metrics") ;;
        defaults_disabled) node_args=(/usr/local/bin/node_exporter --collector.disable-defaults=true "--collector.textfile.directory=$test_dir/metrics") ;;
        defaults_enabled) node_args=(/usr/local/bin/node_exporter --collector.disable-defaults --collector.textfile=true "--collector.textfile.directory=$test_dir/metrics") ;;
        missing) node_args=(/usr/local/bin/node_exporter) ;;
        changed) node_args=(/usr/local/bin/node_exporter "--collector.textfile.directory=$test_dir/other-bin") ;;
    esac
}
proxy_systemd_dir="$test_dir/other-systemd"
printf 'existing unit\n' > "$proxy_systemd_dir/node_exporter.service"
printf 'existing binary\n' > "$test_dir/other-bin/node_exporter"
mock_node_active=0
if proxy_main install --instance 1 -c "$test_dir/other-config" -b "$test_dir/other-bin" \
    --local-tarballs-dir "$test_dir/assets"; then
    echo "Expected inactive node_exporter to be rejected" >&2
    exit 1
fi
mock_node_active=1
if proxy_main install --instance 1 -m "$test_dir/other-bin" -c "$test_dir/other-config" \
    -b "$test_dir/other-bin" --local-tarballs-dir "$test_dir/assets"; then
    echo "Expected mismatched existing textfile directory to be rejected" >&2
    exit 1
fi
for mock_node_mode in multiple disabled defaults_disabled missing; do
    if proxy_main install --instance 1 -c "$test_dir/other-config" -b "$test_dir/other-bin" \
        --local-tarballs-dir "$test_dir/assets"; then
        echo "Expected $mock_node_mode textfile configuration to be rejected" >&2
        exit 1
    fi
done
mock_node_mode=multiple
(
    proxy_metrics_explicit=1
    proxy_metrics_dir="$test_dir/metrics"
    proxy_existing_node_metrics_dir
)
mock_node_mode=defaults_enabled
(
    proxy_metrics_explicit=0
    proxy_metrics_dir=/var/metrics
    proxy_existing_node_metrics_dir
    [[ "$proxy_metrics_dir" == "$test_dir/metrics" ]]
)
mock_node_mode=single
rm -f "$test_dir/assets/node_exporter-1.12.1.linux-amd64.tar.gz"
: > "$calls"
proxy_main install --instance 1 -c "$test_dir/other-config" -b "$test_dir/other-bin" --local-tarballs-dir "$test_dir/assets"
grep -Fxq 'p4p_log: "/p4/1/logs/p4p.log"' "$test_dir/other-config/p4proxyprometheus.yaml"
grep -Fxq "metrics_output: \"$test_dir/metrics/p4_proxy\"" "$test_dir/other-config/p4proxyprometheus.yaml"
grep -Fxq 'proxy_manage_node_exporter=0' "$test_dir/other-config/p4proxyprom_install.env"
grep -Fxq 'existing unit' "$proxy_systemd_dir/node_exporter.service"
grep -Fxq 'existing binary' "$test_dir/other-bin/node_exporter"
if grep -Eq '^(stop|restart|enable) node_exporter' "$calls"; then
    echo "Existing node_exporter was modified" >&2
    exit 1
fi
: > "$calls"
mock_node_mode=changed
if proxy_main update -c "$test_dir/other-config" --local-tarballs-dir "$test_dir/assets"; then
    echo "Expected changed textfile directory to be rejected" >&2
    exit 1
fi
if grep -q '^stop ' "$calls"; then
    echo "Stopped proxy before validating existing node_exporter" >&2
    exit 1
fi
mock_node_mode=single
: > "$calls"
proxy_main update -c "$test_dir/other-config" --local-tarballs-dir "$test_dir/assets"
grep -Fxq 'existing unit' "$proxy_systemd_dir/node_exporter.service"
grep -Fxq 'existing binary' "$test_dir/other-bin/node_exporter"
if grep -Eq '^(stop|restart|enable) node_exporter' "$calls"; then
    echo "Existing node_exporter was modified during update" >&2
    exit 1
fi

SELinuxEnabled=1
semanage() { return "${mock_selinux_failure:-0}"; }
restorecon() { :; }
proxy_label_binary "$test_dir/bin/p4proxyprometheus"
mock_selinux_failure=1
if (proxy_label_binary "$test_dir/bin/p4proxyprometheus") >/dev/null 2>&1; then
    echo "Expected SELinux registration failure" >&2
    exit 1
fi
echo "PASS: install, update preservation, corrupt asset, existing node_exporter reuse and SELinux failure"
