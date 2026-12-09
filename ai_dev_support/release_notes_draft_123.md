# Release notes draft: issue #123 work (paste into the next GitHub release body)

This project keeps release notes in the GitHub release body (generated with
`--generate-notes` by `scripts/github_draft_release.sh`, then hand-edited), not
in a file in the repo. This is a draft section to merge into that body.
Status: DRAFT. The merged branch was re-tested air-gapped on Rocky 8 and Ubuntu 24 (see
the session log of 2026-12-01).

### Air-Gapped Installation

- `--local-tarballs-dir` now covers everything an air-gapped install needs,
  not just the release tarballs:
  - `install_prom_graf.sh` reads the Alertmanager template
    (`<dir>/perforce.tmpl`) and the Grafana dashboards
    (`<dir>/dashboards/<id>.json`) from the directory, and `-grafana-setup`
    reports the real count ("N of M dashboards imported").
  - With the flag, `install_prom_graf.sh` never adds Grafana's package
    repository or GPG key. It installs `grafana` from the repositories already
    configured on the host (your local mirror), skips this if Grafana is
    already installed, and stops with a pointer to the documentation if the
    package is not available.
  - `install_p4prom.sh` and `update_p4prom.sh` copy `monitor_locks.py` and
    `p4monitor_locks.sh` from the directory the installer runs from, and no
    longer require `wget`.
  - Steps that need the internet are skipped with an `Air-gap mode:` message:
    `check_for_updates.sh`, the `uv`/`.venv` bootstrap, and the AWS CLI v2
    download (a failed AWS CLI download is now a warning, not a fatal error).
  - `jq` is installed from the host's package repositories when missing, and
    its absence is never fatal.
- Rewrote the air-gapped section of the installation guide as a checklist:
  what the scripts do versus what you arrange, the files to stage for each
  role (including the proxy installer), package mirror setup and the GPG
  choice, capacity to plan for, files to back up, and unsupported cases.
- Not supported air-gapped: `-pint`, `install_node.sh` and `update_node.sh`
  (use `install_p4prom.sh` for Helix Core servers). Layouts with a read-only
  root filesystem are not supported.
- Tested with outbound traffic blocked on Rocky 8.10 (monitoring server and
  Helix Core server) and Ubuntu 24.04 (monitoring server and Helix Core
  server).

### Bug Fixes

- `install_p4prom.sh --local-tarballs-dir` no longer deletes the staged
  `monitor_locks.py` and `p4monitor_locks.sh` when it is run from the
  directory they are installed into (where `check_for_updates.sh` puts the
  scripts), which made the air-gapped install fail.
- `update_prom_graf.sh` now reloads Prometheus with SIGHUP. The Prometheus
  unit has no `ExecReload`, so `systemctl reload prometheus` always failed and
  updated alerting rules were not applied until a restart.
- Unattended installs and updates on Ubuntu no longer block on the
  `needrestart` dialog (for example with a pending kernel upgrade): all
  `apt-get install` calls run non-interactively.
- `install_prom_graf.sh -grafana-setup` no longer says dashboards were
  imported when none were.
- `install_p4prom.sh` and `update_p4prom.sh` install `jq` when it is missing
  (RHEL/Rocky 8 do not ship it), fixing errors from `check_for_updates.sh` and
  EBS volume reporting.

### Known Limitations

- If AWS CLI v1 is installed, `install_p4prom.sh` removes it before trying to
  download AWS CLI v2; an offline run could therefore remove a working v1 CLI.
  (Skipped under `--local-tarballs-dir`; open for the non-flag offline case.)
- In `update_prom_graf.sh`, Grafana is upgraded from the host's configured
  package repositories, which is your mirror when air-gapped.
