# Release notes draft: issue #124 work (paste into the next GitHub release body)

This project keeps release notes in the GitHub release body (generated with
`--generate-notes` by `scripts/github_draft_release.sh`, then hand-edited), not
in a file in the repo. This is a draft section to merge into that body.
Status: DRAFT (branch not yet pushed; see the session logs of 2026-12-01 and 2026-12-08 for #124).

### Uninstall Scripts

- New `uninstall_prom_graf.sh` (monitoring server), `uninstall_p4prom.sh`
  (P4 Server) and `uninstall_p4proxyprom.sh` (P4 Proxy) reverse the matching installer, so a broken or
  half-finished install can go back to "nothing installed" and be installed
  again from scratch. They stop and remove the systemd units, binaries and
  helper scripts, and the updater state file. They never download anything and
  never contact `p4d`.
- Safe by default: both list what they will remove and ask you to type
  `REMOVE` (or pass `--yes`; without a terminal and without `--yes` they
  refuse), support `--dry-run`, and keep your configuration and secrets,
  collected data, and Grafana unless you pass `--remove-config`,
  `--remove-data`, `--remove-grafana` (monitoring server only) or `--purge`
  (config plus data). The data root itself is never removed, and mount points
  are skipped.
- On a host that has more than one role, each uninstaller leaves the shared
  `node_exporter` alone and says so; the last one removes it.
  `uninstall_p4proxyprom.sh` also reads the proxy install state: a
  `node_exporter` that the proxy installer reused (it was already on the host)
  is never removed, and with no state file it is left alone.
- `install_p4proxyprom.sh` refuses to run while `p4proxyprometheus.yaml`
  exists, so after an uninstall use `--purge` (or `--remove-config`) before
  installing the proxy collector again.
- `uninstall_p4prom.sh` and `uninstall_p4proxyprom.sh` are delivered by
  `check_for_updates.sh` (added to `update_files.txt`).
- Not undone (listed when the script finishes): OS users the installers
  created, packages such as `jq`, commented-out legacy cron entries, SDP log
  rotation changes, and the AWS CLI.
- Documented in the new "Uninstalling and Starting Over" section of the
  installation guide.

### Testing

- Rocky 8.10: monitoring server uninstalled (default, then `--purge
  --remove-grafana`) and reinstalled three times, ending with 6 of 6
  Prometheus targets up and 4 of 4 dashboards; P4 Server purged and
  reinstalled.
- Ubuntu 24.04: P4 Server uninstalled and reinstalled; monitoring
  server removed with `--purge --remove-grafana`, which now uses `apt-get
  purge` so no package remnants are left.
- Ubuntu 24.04 P4 Proxy: uninstall with a reused `node_exporter` (kept), and
  with one the proxy installer installed (removed, nothing left behind),
  then installed again after `--purge`.
- Sandbox tests: `scripts/tests/test_uninstall.sh` (now covers the proxy
  uninstaller and the shared `node_exporter` cases; it no longer touches real
  systemd unit files).
