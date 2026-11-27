# Deadlock GameInfo Tool — Plan

## Goal

Build a small cross-platform tool that safely manages Deadlock's `gameinfo.gi`
configs. It should keep a chosen OptimizationLock config current from upstream,
restore it after Steam replaces the game file, and make configs easy to inspect,
compare, back up, and restore.

Initial platforms are Windows and Linux Steam installs. Keep the core portable so
additional Steam layouts can be added without changing config or backup logic.

## Product approach

Automatic sync is a per-game Steam **Launch Options** wrapper. It runs just
before Deadlock starts, checks the latest upstream config, and then passes
Steam's original game command through. This keeps the behavior attached to
Deadlock and avoids a background service, daemon, systemd timer, or scheduled
task. The tool prints the command for the user to paste into Steam; it does not
edit Steam's settings file.

## Current status

The portable Python CLI supports Steam discovery, upstream config listing and
pinned fetches, preview, install, backups, restore, status, and launch-time
syncing. `launch-option` prints the Steam wrapper command, while `launch` runs
the sync and then starts the original Steam command. The previous Linux timer
and Windows Task Scheduler implementation has been removed.

The Linux host's game file matched the recommended upstream config during the
last live preview at commit `c636bda`; that check was read-only. Fixture checks
cover the wrapper, but launching through Steam's settings still needs a host run
on Linux and Windows.

## Starting point

- Upstream: [Sqooky's OptimizationLock](https://github.com/Sqooky/Sqooky-configs-or-Optimizationlock).
- The recommended config is tracked at `Sqooky's .gi/gameinfo.gi` on `main`.
- Upstream files can change independently of Steam. Each launch therefore
  resolves the latest branch commit and fetches that config revision instead
  of reusing a bundled snapshot.

## MVP user features

- **status**: show the detected Steam library, installed Deadlock build,
  selected config, and last upstream revision.
- **configs**: list supported config variants with short descriptions.
- **preview `<config>`**: fetch a config and show a unified diff against the
  installed file without writing it.
- **install `<config>`**: back up the current file and atomically install the
  selected upstream config.
- **backup** and **restore**: create a named backup and restore a selected one.
- **launch-option**: print the command to paste into Steam's per-game Launch
  Options.
- **launch**: fetch and validate the current upstream config, update the game
  file if it differs, then invoke the original command supplied by Steam.

Keep static config comparison separate from performance benchmarking. The MVP
compares config contents; it does not launch matches or claim an FPS result.

## Automatic update flow

1. Steam invokes the Launch Options wrapper when the user starts Deadlock.
2. Locate the Steam library, Deadlock manifest, and `gameinfo.gi`.
3. Skip file changes if Deadlock is already running or Steam reports an update
   in progress.
4. Read the selected config (default `sqooky`) and resolve the latest upstream
   `main` commit.
5. Fetch that file at the pinned commit and validate its GameInfo structure.
6. If bytes differ, save a timestamped backup and atomically replace
   `gameinfo.gi`, preserving its file mode where supported.
7. Record the selected config, upstream commit and path, content hash, and sync
   time in the user's state directory.
8. Run the original game command passed by Steam, even if sync fails. On a
   sync error, report a warning and leave the current file unchanged.

The sync is idempotent: when the target already matches, do not rewrite it or
create a duplicate backup. Rechecking every launch also picks up upstream config
improvements even when Steam has not installed a new game build.

## Cross-platform design

- Use Python's standard library for the CLI, HTTP, hashing, VDF reading,
  backups, atomic writes, quoting, and subprocess launch.
- Keep Steam discovery behind platform-specific functions. Support explicit
  `--steam-root` and `--gameinfo` paths for unusual layouts.
- Generate POSIX shell quoting on Linux and Windows command-line quoting on
  Windows. Preserve `%command%` as Steam's placeholder for the original game
  command.
- Do not run a daemon, background service, systemd timer, or Task Scheduler job.
- Store state and backups under the user's application-data directory, outside
  Steam's install tree.

## Safety and recovery rules

- Never overwrite a file while Deadlock is already running or a Steam update is
  incomplete.
- Back up the existing file before a changed install; keep backups until the
  user removes them.
- Never install a failed, empty, malformed, or unvalidated download.
- Offer a dry-run diff before manual install and show the upstream path/revision.
- Keep the chosen config ID and last successful sync in a small state file.
- If sync fails during launch, warn and start the game with the current file.
- Do not change Steam settings automatically; give the user the exact Launch
  Options command and clear removal instructions.

## Implementation stages

1. **Complete — portable core:** config registry, Steam path detection,
   manifest parsing, validation, diff, install, backups, and restore.
2. **Complete — upstream refresh:** resolve the branch commit, fetch pinned
   files, validate them, and record revision metadata.
3. **Complete — game integration:** generate the per-game Steam Launch Options
   wrapper, sync before launch, and pass Steam's original command through.
4. **Complete — recovery and documentation:** explain setup, upgrade, removal,
   state locations, and restore steps.
5. **Pending — host verification:** test the generated command through Steam on
   Linux, then verify Windows quoting and launch behavior on a Windows host.

## Verification record

- `python3 -m unittest discover -s tests -v`: 19 fixture tests pass for the
  launch-wrapper implementation.
- `python3 deadlock_gameinfo.py launch-option` prints a Linux command ending in
  `launch -- %command%` with the Python and script paths quoted appropriately.
- Earlier live upstream fetch resolved commit `c636bda` and validated the
  recommended config.
- Earlier live preview found no diff against the installed game file and did
  not write to it.
- Current verification commands and results will be recorded after the launch
  wrapper implementation is checked.

## Acceptance criteria

- Starting Deadlock through Steam checks the selected config against the latest
  upstream revision before running the original game command.
- A changed target is backed up exactly once and replaced atomically.
- Repeated launches with identical upstream bytes do not rewrite the file or
  create more backups.
- A malformed config, network failure, active game, or incomplete Steam update
  leaves the current file unchanged and reports why sync was skipped.
- Backups restore the exact previous bytes.
- Fixture checks use temporary manifests and files, never a real Steam install.
- Windows and Linux quoting and Steam argument pass-through work on their
  respective hosts.

## Out of scope

- Benchmarking each config in live matches.
- Editing individual convars or merging arbitrary local edits into upstream.
- Mod management or changing other graphics and Steam settings.
- A background service, daemon, timer, or scheduled task.
