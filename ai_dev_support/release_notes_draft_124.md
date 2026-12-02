# Release notes draft: issue #124 work (paste into the next GitHub release body)

This project keeps release notes in the GitHub release body (generated with
`--generate-notes` by `scripts/github_draft_release.sh`, then hand-edited), not
in a file in the repo. This is a draft section to merge into that body.
Status: DRAFT (branch not yet pushed; see the session log of 2026-12-01 for #124).

### Uninstall Scripts

- New `uninstall_prom_graf.sh` (monitoring server) and `uninstall_p4prom.sh`
  (Helix Core server) reverse the matching installer, so a broken or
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
- On a host that has both roles, each uninstaller leaves the shared
  `node_exporter` alone and says so.
- `uninstall_p4prom.sh` is delivered to Helix Core servers by
  `check_for_updates.sh` (added to `update_files.txt`).
- Not undone (listed when the script finishes): OS users the installers
  created, packages such as `jq`, commented-out legacy cron entries, SDP log
  rotation changes, and the AWS CLI. The Helix Proxy installer
  (`install_p4proxyprom.sh`) has no uninstaller yet.
- Documented in the new "Uninstalling and Starting Over" section of the
  installation guide.

### Testing

- Rocky 8.10: monitoring server uninstalled (default, then `--purge
  --remove-grafana`) and reinstalled three times, ending with 6 of 6
  Prometheus targets up and 4 of 4 dashboards; Helix Core server purged and
  reinstalled.
- Ubuntu 24.04: Helix Core server uninstalled and reinstalled; monitoring
  server removed with `--purge --remove-grafana`, which now uses `apt-get
  purge` so no package remnants are left.
- Sandbox tests: `scripts/tests/test_uninstall.sh`.
