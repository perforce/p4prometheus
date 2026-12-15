# Session log: cttyler-124 uninstall scripts and Ubuntu 24 air-gap test (2026-12-01)

Issue #124, "Add an uninstall/reset script for P4Prometheus components". Earlier notes:
`session-log-2026-10-16-cttyler-124.md` (scope), `github-issue-draft-124.md` (issue text).
Branch: `cttyler-2026-12-issue124`. The older local branch `cttyler-2026-10-issue124`
(one log commit, stacked on #122) was left untouched; its log commit was cherry-picked.
NOT PUSHED: the user has not yet asked for #124 to be pushed.

## Branch base decision
Base: `origin/master` plus a merge of the #123 branch tip (`94702f4`), i.e. master + merge.
- #124 has to reverse the installers as they now behave (air-gap paths, jq, state files), and the
  Ubuntu air-gap fixes the user wanted in this branch touch #123 code.
- Merge, not stacking, so nothing ever needs `rebase --onto` or a force-push, whichever way #123
  is merged. When #123 merges, `git merge master` here.
- Cost: until #123 merges, a PR for this branch would show the #123 commits too. Open the #124
  PR after #123 merges, or say so in its description.

## Design (decisions to review; the issue asked for these to be settled)
- Two scripts, named like the installers: `uninstall_prom_graf.sh` (monitoring server) and
  `uninstall_p4prom.sh` (P4 Server). A calm name was chosen over a DANGER_CLEAN style
  one; the safety behavior is the same: typed `REMOVE` confirmation or `--yes` (refuses with no
  terminal), `--dry-run`, and a plan pass that prints exactly what will go before anything does.
- Default keeps what holds choices or data: configuration and secrets (`--remove-config`),
  collected data (`--remove-data`), and Grafana (`--remove-grafana`, monitoring server only);
  `--purge` = config + data (not Grafana, which may be used for other things).
- Always removed: systemd units, binaries and helper scripts, the metrics symlink, and the
  updater state file (so a stale state file cannot misdirect `update_*.sh`).
- Never removed: the data root itself (only the subdirectories the installer created; mount points
  are skipped), OS users, packages such as jq, commented-out cron entries, SDP log rotation
  changes, the AWS CLI. The scripts print this list.
- Safety: `un_path_is_safe` refuses empty/relative/shallow paths and well-known system
  directories; state files are parsed, never sourced; files downloaded by `check_for_updates.sh`
  are removed only if its `.update_config` recorded them, and never from the directory the
  script itself runs from. No network, no p4d connection.
- Shared helpers (`un_*`) live in `p4prom_common.sh`; the uninstallers need that file alongside
  them but do not download it.
- `uninstall_p4prom.sh` added to `update_files.txt` so check_for_updates delivers it.
- Not done (scope): an uninstaller for the proxy installer (`install_p4proxyprom.sh`).

## Commits (after the base)
helpers (`95bd20b`), `uninstall_p4prom.sh`, `uninstall_prom_graf.sh`, sandbox tests, docs
("Uninstalling and Starting Over", script reference entries, `update_files.txt`, INSTALL.md,
HTML regenerated, PDF not), then two fixes found by testing (below), and release notes draft
`release_notes_draft_124.md`.

## Testing and findings
- Rocky 8 monitoring server (jump box): dry run; default uninstall (config, data and Grafana
  kept, services/binaries/state gone); reinstall over the kept data (exit 0, 6 of 6 targets up,
  4 of 4 dashboards, Prometheus data kept); `--purge --remove-grafana` (leftover scan found
  nothing: no units, dirs, repo file or package); reinstall from nothing (same result).
- Rocky 8 P4 Server (bos-helix-02): `--purge`, leftover scan clean (p4d and broker
  untouched; two `.out` files in the metrics dir are written by the host's legacy SDP monitor,
  not by us), reinstall: 209 `p4_` metrics.
- Ubuntu 24 P4 Server (p4-05): default uninstall, then reinstall with `-m /p4metrics`:
  313 `p4_` metrics.
- Sandbox test `scripts/tests/test_uninstall.sh` (temp dirs, fake systemctl, skipped on hosts
  with real units): passes on a clean Ubuntu host.
- Finding 1 (fixed): on Debian/Ubuntu `apt-get remove grafana` leaves the package in state `rc`
  with its unit file and conffiles; `--remove-grafana` now uses `apt-get purge`.
- Finding 2 (fixed): on a host with both roles, uninstalling one role removed the shared
  `node_exporter` and silently stopped `p4_*` metrics for the other. Each uninstaller now skips
  `node_exporter` (and the monitoring one keeps `vmagent-prod` while `vmagent.service` exists) and
  says so. Verified with dry runs on p4-04 (it was broken by the test and was restored with
  `install_p4prom.sh 1`).

## Ubuntu 24 air-gap, monitoring server: PASSED (the item left open for #123)
Host: p4-04 (p4hms cannot be firewalled because the AI session needs its API; no other free
Ubuntu host has the disk). Method: `uninstall_p4prom.sh` first (frees `node_exporter` and the
port), a local apt mirror built on p4hms (the grafana 13.3.2 `.deb`; `apt-ftparchive packages`;
`[trusted=yes] file:` source), stock apt sources moved aside, the `inet airgap` nft table with a
40 minute revert timer; github, packages.grafana.com and raw.githubusercontent.com refused.
`install_prom_graf.sh -target <5 hosts> -grafana-setup --local-tarballs-dir`: exit 0, zero
Warning/Error/Failed lines, Grafana 13.3.2 installed from the local mirror (the deb is 402 MB;
it depends only on adduser and systemd), `datasource 'Victoria Metrics' and 4 of 4 dashboards
imported`, five services active, 6 of 6 targets up. Then reverted the firewall and apt sources,
`uninstall_prom_graf.sh --purge --remove-grafana`, and reinstalled `install_p4prom.sh 1`
(344 `p4_` metrics). With this, the air-gap path is now tested on Rocky 8 and Ubuntu 24 for both
roles. The PR #129 description said the Ubuntu monitoring-server path was untested; it was
corrected after this test.

## State left behind
- p4-04: running its P4 Server role again; staging copies deleted; `/root/airgap_test/`
  (scripts and logs only) remains. p4-05 and bos-helix-02: `/root/uninst/` scratch dirs remain.
- Jump box: monitoring stack reinstalled and running (online install, no firewall).
- Gen7 p4hms: not touched by the uninstall tests; an hours-old stuck `apt-get update` there was
  stopped through `apt-daily.service` and a fresh update run (the user had grown the root volume).

## Next
- Review and, if wanted, push `cttyler-2026-12-issue124`; open its PR after #123 merges.
- Proxy uninstaller (needs a scope decision); #126 (`AGENTS.md`) is unblocked.

## Branding cleanup (added at the end of the session)
The "Helix" / "Helix Core" branding was retired in 2025 (P4 until 2015, Helix from 2015.1). All
wording was changed by reading each result in context, not by blind replacement: "Helix Core
server" is now "P4 Server", "Helix Proxy" is "P4 Proxy", "Helix Authentication Service" is "P4
Authentication Service", "Helix TeamHub" is "TeamHub"; docs, READMEs, script comments, alert
summaries, Grafana dashboard descriptions, release notes and earlier session logs were updated.
Deliberately left alone: lab hostnames such as `bos-helix-02` (real Gen6 machine names; the Gen7
lab already uses p4c-/p4e- names, which is Battle School Workshop-specific). The
Dockerfile comments now say `p4-server` (the 2025.1 package rename; the `helix-p4d` package remains
on package.perforce.com only as a transitional package). Also changed after review: "P4 Server replica" is "P4 replica";
the made-up `helix.p4demo.com` example is `p4.p4demo.com`; the sample health-check titles in
`cmd/p4metrics/README.md` now read "P4 Search license", "P4 Server connection" and so on.
Internal Go name `monitorHelixAuthSvc` became `monitorP4AuthSvc` (no `go` toolchain on this host, so
the rename was checked by grep only; run `go vet`/`go test` before merging). The doc anchor
`_helix_proxy_installation` became `_p4_proxy_installation`.

## Package rename map (checked against package.perforce.com, apt jammy/noble/resolute and yum rhel/8)
The 2025.1 release renamed the packages. The old `helix-*` names are still published, but their
newest builds (2026.1, 2026.2) are empty "Transitional upgrade package for 2025.1 name change"
shims. Only the apt package lists and the RHEL 8 yum listing were checked, not older distros.

| Old name | New name |
|---|---|
| `helix-p4d` (and `helix-p4d-base`) | `p4-server` (`p4-server-base`) |
| `helix-p4dctl` | `p4-server-control` |
| `helix-cli` (`-base`) | `p4-cli` (`p4-cli-base`) |
| `helix-broker` (`-base`) | `p4-broker` (`p4-broker-base`) |
| `helix-proxy` (`-base`) | `p4-proxy` (`p4-proxy-base`) |
| `helix-git-connector` | `p4-git-connector` |
| `helix-plugin-filter` | `p4search-filter` |
| `helix-auth-svc` | not renamed yet (description now says "P4 Authentication Service") |
| `helix-swarm` (`-optional`, `-triggers`) | not renamed yet (2026.4 still "Helix Swarm") |
| `helix-p4search` | not renamed yet (2026.5 description still says "for Helix Core") |
| TeamHub | `hth`, `hth-db`, `hth-web` |

Only the commented-out `apt-get install` lines in the two Dockerfiles named a package
(`helix-p4d`, now `p4-server`). Whether Swarm, the auth service and P4 Search will get new
package names is for those product teams to confirm.

## P4 Search status sample (`cmd/p4metrics/README.md`)
The sample is saved output of P4 Search's `/api/v1/status`. `p4-auth` and `p4-index` are two
separate checks reporting the same user. Reading (unconfirmed): P4 Search logs in to the P4 Server
once to serve searches and once for the indexer that feeds Elasticsearch. The titles were
renamed to "P4 Service authentication" and "P4 Index authentication"; confirm with the P4 Search
team, or replace the sample with the current build's output.
