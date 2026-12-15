# Session log: cttyler-124 (started 2026-10-16)

Issue: #124 - Add an uninstall/reset script
Branch: `cttyler-2026-10-issue124`, cut from the tip of `cttyler-2026-10-issue122`
(stacked; local only until the user says to push). Not yet started: no code changes.

## Read first
See `ai_dev_support/session-log-2026-10-15-cttyler-122.md`, especially the
"HANDOFF / RESUME NOTES" section: git identity, branch strategy, lab layout, PAT
handling, and reminders.

## Scope (from the GitHub issue)
- Uninstall/reset script (or one per role) that stops, disables and removes systemd services, binaries and config installed by the matching install_*.sh; reverse everything install/update did, including the updater state file.
- Data directory: keep by default, opt-in flag to remove. Require explicit confirmation (typed phrase or --force/--yes) and support dry-run (--dry.run convention).
- Naming undecided (uninstall_p4prom.sh / uninstall_prom_graf.sh vs a loud name like DANGER_CLEAN.sh). Document in doc/P4Prometheus_Installation.adoc and regenerate HTML/PDF.

## Notes
- One PR per branch. Open the PR after #122 merges, or as a draft against the
  #122 branch. After #122 merges, `git merge master` into this branch.
- Scope creep: bug fixes found along the way are fine (commit log is the trail;
  non-trivial ones go in the release notes). New features need an explicit
  scope discussion with the user first.
