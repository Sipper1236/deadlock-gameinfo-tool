# Deadlock GameInfo Tool

A dependency-free Python tool for inspecting, comparing, installing, backing up,
and restoring Deadlock `gameinfo.gi` configs from
[Sqooky's OptimizationLock](https://github.com/Sqooky/Sqooky-configs-or-Optimizationlock).
It can also sync the chosen config from upstream whenever Steam launches the game.

## Requirements

- Python 3.8 or newer
- Steam and Deadlock installed
- Internet access when syncing or fetching configs

The tool supports standard Steam installs on Windows and Linux. If discovery
does not find a nonstandard library, pass its root explicitly.

## Enable sync from Deadlock's Steam option

1. Keep this folder in a stable location.
2. Run `python deadlock_gameinfo.py launch-option` from this folder.
3. Copy the printed command.
4. In Steam, open Library > Deadlock > Properties > General and paste it into
   **Launch Options**.

The wrapper fetches the selected config from the latest upstream `main` commit,
validates it, backs up the installed file if the contents differ, and then runs
the original Steam game command. It checks upstream on every launch, so upstream
config improvements are picked up even when the game itself has not updated.
The normal config is `sqooky`; running `install <config>` selects another one.
To override it for a single launch, add `--config <config>` before `--` in the
Launch Options command.

The wrapper does not change Steam settings itself. If GitHub is unavailable,
the download is invalid, the Steam install cannot be found, or a game/update is
already active, it prints a warning and starts the game without changing
`gameinfo.gi`.

## Common commands

From this folder, run:

    python deadlock_gameinfo.py configs
    python deadlock_gameinfo.py status
    python deadlock_gameinfo.py preview sqooky
    python deadlock_gameinfo.py install sqooky
    python deadlock_gameinfo.py backup --name before-change
    python deadlock_gameinfo.py backups
    python deadlock_gameinfo.py restore latest
    python deadlock_gameinfo.py launch-option

To point at a custom Steam library or file, put the global option before the
command:

    python deadlock_gameinfo.py --steam-root "/path/to/Steam" status
    python deadlock_gameinfo.py --gameinfo "/path/to/gameinfo.gi" preview sqooky

Available config IDs are `sqooky`, `performance`, `boot`, `kaiz`, `piggy`,
`eskay`, and `clean`. Preview fetches the chosen upstream file and prints a
unified diff without changing the installed file. Install backs up a changed
current file before replacing it.

## Sync behavior and recovery

Each game launch resolves the current upstream branch commit and downloads the
selected config at that pinned commit. A malformed or empty download is rejected
before any game file is touched. The updater writes atomically and records the
commit and config path in its status state. If the current file already matches,
it does not rewrite the file or create another backup.

Backups are stored outside Steam's install tree:

- Linux data and backups: `~/.local/share/deadlock-gameinfo-tool/`
- Linux state: `~/.local/state/deadlock-gameinfo-tool/`
- Windows data and state: `%LOCALAPPDATA%/DeadlockGameInfoTool/`

To undo an install, run `restore latest`. This first saves the current file as a
new backup, then restores the selected prior bytes. List backups with `backups`
and choose a specific filename with `restore <backup-filename>`.

To stop automatic syncing, remove the entry from Deadlock's Steam Launch
Options. The `uninstall` command prints this location and keeps recovery data.
Add `--purge` if you also want the tool to request deletion of its saved state
and backups.

## Checks

Run the fixture suite without touching a Steam installation:

    python -m unittest discover -s tests -v

The tests cover Steam manifest and library parsing, config validation and
fetching at a pinned revision, diffs, backups, restore, Launch Options quoting,
launch argument passing, sync behavior, failure handling, and idempotence.

## Steam references

- [Steam Support: Setting Game Launch Options](https://help.steampowered.com/en/faqs/view/7D01-D2DD-D75E-2955)
- [Ubuntu Steam docs: launch options and `%command%`](https://ubuntu.com/docs/steam/howto/troubleshooting/)
