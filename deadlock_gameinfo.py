#!/usr/bin/env python3
"""Manage Deadlock gameinfo.gi configs from Sqooky's OptimizationLock."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

APP_ID = "1422450"
REPOSITORY = "Sqooky/Sqooky-configs-or-Optimizationlock"
BRANCH = "main"
API_BASE = "https://api.github.com/repos/" + REPOSITORY
RAW_BASE = "https://raw.githubusercontent.com/" + REPOSITORY
DEFAULT_CONFIG = "sqooky"
MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Config:
    name: str
    description: str
    path: str


CONFIGS: Dict[str, Config] = {
    "sqooky": Config(
        "sqooky",
        "Sqooky's OptimizationLock (recommended)",
        "Sqooky's .gi/gameinfo.gi",
    ),
    "performance": Config(
        "performance",
        "Sqooky's Max FPS config",
        "maximumfps or minimum spec config and resources here/gameinfo.gi",
    ),
    "boot": Config(
        "boot",
        "Boot's Maximum FPS",
        "boot's maxium fps config/gameinfo.gi",
    ),
    "kaiz": Config(
        "kaiz",
        "Kaizuchaneru's Minimum Spec",
        "kaizuchanerus minimum spec/gameinfo.gi",
    ),
    "piggy": Config(
        "piggy",
        "Piggy's config",
        "Piggy's config/gameinfo.gi",
    ),
    "eskay": Config(
        "eskay",
        "Eskay's modified fork of Sqooky's",
        "Eskay's config/gameinfo.gi",
    ),
    "clean": Config(
        "clean",
        "Clean / near-vanilla config",
        "clean gameinfo.gi/gameinfo.gi",
    ),
}


class ToolError(Exception):
    """Expected user-facing failure."""


@dataclass(frozen=True)
class SteamInstall:
    steam_root: Optional[Path]
    manifest: Optional[Path]
    gameinfo: Path


@dataclass(frozen=True)
class ConfigDownload:
    data: bytes
    commit: str
    path: str


def user_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        return Path(base) / "DeadlockGameInfoTool"
    base = os.environ.get("XDG_DATA_HOME")
    return Path(base).expanduser() / "deadlock-gameinfo-tool" if base else Path.home() / ".local/share/deadlock-gameinfo-tool"


def user_state_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        return Path(base) / "DeadlockGameInfoTool" / "state"
    base = os.environ.get("XDG_STATE_HOME")
    return Path(base).expanduser() / "deadlock-gameinfo-tool" if base else Path.home() / ".local/state/deadlock-gameinfo-tool"


def selected_paths(data_dir: Optional[str], state_dir: Optional[str]) -> Tuple[Path, Path, Path]:
    data = Path(data_dir).expanduser() if data_dir else user_data_dir()
    state = Path(state_dir).expanduser() if state_dir else user_state_dir()
    return data, state / "state.json", data / "backups"


def parse_vdf_values(text: str) -> Dict[str, str]:
    """Read scalar VDF entries; Steam app manifests store these one per line."""
    values: Dict[str, str] = {}
    for match in re.finditer(r'^\s*"([^"]+)"\s+"((?:\\.|[^"\\])*)"', text, re.MULTILINE):
        value = match.group(2).replace(r"\"", '"').replace(r"\\", "\\")
        values[match.group(1)] = value
    return values


def parse_library_paths(text: str) -> List[str]:
    paths: List[str] = []
    for match in re.finditer(r'"([^"]+)"\s+"((?:\\.|[^"\\])*)"', text, re.IGNORECASE):
        key = match.group(1)
        value = match.group(2).replace(r"\"", '"').replace(r"\\", "\\")
        is_path_key = key.lower() == "path"
        is_legacy_path = key.isdigit() and (
            value.startswith("/")
            or value.startswith("\\\\")
            or bool(re.match(r"^[A-Za-z]:[\\/]", value))
        )
        if not is_path_key and not is_legacy_path:
            continue
        if value and value not in paths:
            paths.append(value)
    return paths


def _registry_steam_roots() -> List[Path]:
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore
    except ImportError:
        return []
    roots: List[Path] = []
    keys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Valve\Steam"),
    )
    for hive, key_name in keys:
        try:
            with winreg.OpenKey(hive, key_name) as key:
                for value_name in ("SteamPath", "InstallPath"):
                    try:
                        value, _ = winreg.QueryValueEx(key, value_name)
                    except OSError:
                        continue
                    if value:
                        roots.append(Path(value))
        except OSError:
            continue
    return roots


def steam_library_roots(explicit_root: Optional[str] = None) -> List[Path]:
    roots: List[Path] = []
    if explicit_root:
        root = Path(explicit_root).expanduser()
        if root.name.lower() == "steamapps":
            root = root.parent
        roots.append(root)
    if os.name == "nt":
        for value in ("STEAM_DIR", "STEAM_PATH", "STEAMPATH"):
            if os.environ.get(value):
                roots.append(Path(os.environ[value]).expanduser())
        roots.extend(_registry_steam_roots())
        for value in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
            base = os.environ.get(value)
            if base:
                roots.append(Path(base) / "Steam")
    else:
        roots.extend(
            [
                Path.home() / ".local/share/Steam",
                Path.home() / ".steam/steam",
                Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
            ]
        )

    result: List[Path] = []
    seen = set()
    pending = list(roots)
    while pending:
        root = pending.pop(0)
        try:
            normalized = os.path.normcase(str(root.resolve()))
        except OSError:
            normalized = os.path.normcase(str(root))
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(root)
        folders = root / "steamapps" / "libraryfolders.vdf"
        try:
            content = folders.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_path in parse_library_paths(content):
            library = Path(raw_path).expanduser()
            if library.name.lower() == "steamapps":
                library = library.parent
            pending.append(library)
    return result


def manifest_for_root(root: Path) -> Path:
    return root / "steamapps" / ("appmanifest_" + APP_ID + ".acf")


def infer_steam_root(gameinfo: Path) -> Optional[Path]:
    for parent in gameinfo.parents:
        if parent.name.lower() == "steamapps":
            return parent.parent
    return None


def locate_install(
    steam_root: Optional[str] = None,
    gameinfo: Optional[str] = None,
) -> SteamInstall:
    roots = steam_library_roots(steam_root)
    if gameinfo:
        target = Path(gameinfo).expanduser()
        for root in roots:
            manifest = manifest_for_root(root)
            if manifest.is_file():
                return SteamInstall(root, manifest, target)
        inferred = infer_steam_root(target)
        manifest = manifest_for_root(inferred) if inferred else None
        return SteamInstall(inferred, manifest if manifest and manifest.is_file() else None, target)

    for root in roots:
        manifest = manifest_for_root(root)
        if not manifest.is_file():
            continue
        values = parse_vdf_values(manifest.read_text(encoding="utf-8", errors="replace"))
        install_dir = values.get("installdir", "Deadlock")
        target = root / "steamapps" / "common" / install_dir / "game/citadel/gameinfo.gi"
        return SteamInstall(root, manifest, target)
    raise ToolError(
        "Could not locate Deadlock in Steam. Use --steam-root or --gameinfo to specify its location."
    )


def installed_signature(manifest: Path) -> Tuple[Optional[str], str, str]:
    values = parse_vdf_values(manifest.read_text(encoding="utf-8", errors="replace"))
    build = values.get("buildid")
    target = values.get("TargetBuildID") or build
    updated = values.get("LastUpdated", "")
    if not build:
        raise ToolError("Steam app manifest has no buildid: " + str(manifest))
    if target and build != target:
        return None, build, target
    return build + ":" + updated, build, target or build


def validate_gameinfo(data: bytes) -> None:
    if len(data) < 1024:
        raise ToolError("Refusing an empty or unexpectedly small gameinfo.gi.")
    text = data.decode("utf-8-sig", errors="replace")
    if not re.search(r'^\s*"?GameInfo"?\s*\{', text, re.MULTILINE):
        raise ToolError("Downloaded file has no GameInfo root block.")
    if not re.search(r"\bConVars\s*\{", text):
        raise ToolError("Downloaded file has no ConVars block.")

    depth = 0
    quoted = False
    escaped = False
    comment = False
    index = 0
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if comment:
            if char == "\n":
                comment = False
        elif quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == "/" and next_char == "/":
            comment = True
            index += 1
        elif char == '"':
            quoted = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                raise ToolError("gameinfo.gi has unbalanced braces.")
        index += 1
    if depth != 0 or quoted:
        raise ToolError("gameinfo.gi has unbalanced braces or quotes.")


def _http_get(url: str, accept: str, limit: int = MAX_DOWNLOAD_BYTES) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "deadlock-gameinfo-tool/0.1",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        raise ToolError("GitHub returned HTTP {}: {}".format(exc.code, exc.reason)) from exc
    except urllib.error.URLError as exc:
        raise ToolError("Could not reach GitHub: {}".format(exc.reason)) from exc
    if len(data) > limit:
        raise ToolError("GitHub response exceeded the configured size limit.")
    return data


class GitHubUpstream:
    def __init__(self, branch: str = BRANCH) -> None:
        self.branch = branch

    def current_commit(self) -> str:
        url = API_BASE + "/branches/" + urllib.parse.quote(self.branch, safe="")
        try:
            response = json.loads(_http_get(url, "application/vnd.github+json").decode("utf-8"))
            commit = response["commit"]["sha"]
        except (KeyError, ValueError, UnicodeDecodeError) as exc:
            raise ToolError("GitHub did not return a branch commit SHA.") from exc
        if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise ToolError("GitHub returned an invalid commit SHA.")
        return commit

    def fetch_config(self, name: str, commit: Optional[str] = None) -> ConfigDownload:
        config = CONFIGS.get(name)
        if config is None:
            raise ToolError("Unknown config {!r}. Run configs to see available choices.".format(name))
        revision = commit or self.current_commit()
        encoded_path = urllib.parse.quote(config.path, safe="/")
        url = "{}/{}/{}".format(RAW_BASE, revision, encoded_path)
        data = _http_get(url, "text/plain")
        validate_gameinfo(data)
        return ConfigDownload(data, revision, config.path)


def backup_file(target: Path, backup_dir: Path, label: str = "manual") -> Path:
    if not target.is_file():
        raise ToolError("Cannot back up missing file: " + str(target))
    backup_dir.mkdir(parents=True, exist_ok=True)
    data = target.read_bytes()
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip(".-_") or "manual"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    digest = hashlib.sha256(data).hexdigest()[:10]
    stem = "gameinfo-{}-{}-{}".format(safe_label, timestamp, digest)
    backup = backup_dir / (stem + ".gi")
    suffix = 1
    while backup.exists():
        backup = backup_dir / (stem + "-{}.gi".format(suffix))
        suffix += 1
    shutil.copy2(target, backup)
    return backup


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if path.exists() and os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
    fd, temp_name = tempfile.mkstemp(prefix="." + path.name + "-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def install_bytes(target: Path, data: bytes, backup_dir: Path, label: str) -> Optional[Path]:
    validate_gameinfo(data)
    if not target.is_file():
        raise ToolError("Target gameinfo.gi does not exist: " + str(target))
    if target.read_bytes() == data:
        return None
    backup = backup_file(target, backup_dir, label)
    atomic_write(target, data)
    return backup


def diff_text(old: bytes, new: bytes, old_label: str, new_label: str) -> str:
    old_lines = old.decode("utf-8", errors="replace").splitlines(keepends=True)
    new_lines = new.decode("utf-8", errors="replace").splitlines(keepends=True)
    return "".join(difflib.unified_diff(old_lines, new_lines, fromfile=old_label, tofile=new_label))


def read_state(state_file: Path, migrate_legacy: bool = True) -> Dict[str, object]:
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError("Could not read state file {}: {}".format(state_file, exc)) from exc

    default_state_file = user_state_dir() / "state.json"
    if (
        migrate_legacy
        and os.name != "nt"
        and os.path.normcase(str(state_file)) == os.path.normcase(str(default_state_file))
    ):
        legacy = Path.home() / ".local/state/deadlock-gameinfo-restore/state.json"
        if legacy != state_file and legacy.is_file():
            try:
                old = json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                old = {}
            if isinstance(old, dict) and old.get("active_signature"):
                return {
                    "last_build_signature": old["active_signature"],
                    "pending_signature": old.get("pending_signature"),
                    "pending_since": old.get("pending_since"),
                    "config_id": DEFAULT_CONFIG,
                }
    return {}


def write_state(state_file: Path, state: Dict[str, object]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".state-", dir=str(state_file.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, state_file)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


@contextlib.contextmanager
def sync_lock(lock_file: Path) -> Iterator[bool]:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = None
    acquired = False
    try:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                stale = time.time() - lock_file.stat().st_mtime > 900
            except OSError:
                stale = False
            if stale:
                try:
                    lock_file.unlink()
                    fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except OSError:
                    fd = None
        if fd is None:
            yield False
            return
        acquired = True
        os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
        os.close(fd)
        fd = None
        yield True
    finally:
        if fd is not None:
            os.close(fd)
        if acquired:
            try:
                lock_file.unlink()
            except OSError:
                pass


def process_is_running() -> bool:
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq deadlock.exe", "/FO", "CSV", "/NH"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                text=True,
            )
        except OSError:
            return False
        return "deadlock.exe" in result.stdout.lower()

    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            name = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            continue
        if name in ("deadlock.exe", "deadlock", "citadel"):
            return True
        try:
            command = (entry / "cmdline").read_bytes().lower().replace(b"\\", b"/")
        except OSError:
            continue
        if b"deadlock.exe" in command and b"steamapps/common/deadlock/" in command:
            return True
    return False


def backup_names(backup_dir: Path) -> List[Path]:
    return sorted(backup_dir.glob("gameinfo-*.gi"), key=lambda path: path.stat().st_mtime, reverse=True)


def select_backup(name: str, backup_dir: Path) -> Path:
    candidates = backup_names(backup_dir)
    if name == "latest":
        if not candidates:
            raise ToolError("No backups found in " + str(backup_dir))
        return candidates[0]
    if Path(name).name != name:
        raise ToolError("Use a backup filename, not a path.")
    candidate = backup_dir / name
    if not candidate.is_file():
        raise ToolError("Backup not found: " + str(candidate))
    return candidate


def render_launch_option(python_executable: str, script_path: str, windows: bool = False) -> str:
    command = [python_executable, script_path, "launch", "--"]
    if windows:
        prefix = subprocess.list2cmdline(command)
    else:
        prefix = " ".join(shlex.quote(part) for part in command)
    return prefix + " %command%"


def launch_option() -> str:
    return render_launch_option(sys.executable, str(Path(__file__).resolve()), os.name == "nt")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steam-root", help="Steam library root containing steamapps")
    parser.add_argument("--gameinfo", help="Explicit path to gameinfo.gi")
    parser.add_argument("--data-dir", help="Override the user's data directory")
    parser.add_argument("--state-dir", help="Override the user's state directory")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("status", help="show Steam build, selected config, and upstream revision")
    commands.add_parser("configs", help="list supported OptimizationLock configs")
    preview = commands.add_parser("preview", help="fetch a config and show its diff without writing")
    preview.add_argument("config", choices=sorted(CONFIGS))
    install = commands.add_parser("install", help="back up and install a config from upstream")
    install.add_argument("config", choices=sorted(CONFIGS))
    install.add_argument("--dry-run", action="store_true", help="show the diff without writing")
    backup = commands.add_parser("backup", help="save the current gameinfo.gi")
    backup.add_argument("--name", default="manual", help="label for the backup filename")
    restore = commands.add_parser("restore", help="restore a named backup or latest")
    restore.add_argument("backup", help="backup filename or latest")
    commands.add_parser("backups", help="list saved backups")
    commands.add_parser("launch-option", help="print the Steam Launch Options wrapper")
    launch = commands.add_parser("launch", help="sync the upstream config, then start Steam's game command")
    launch.add_argument("--config", choices=sorted(CONFIGS), help="choose a config for this launch")
    launch.add_argument("game_command", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    uninstall = commands.add_parser("uninstall", help="show removal steps; keep backups by default")
    uninstall.add_argument("--purge", action="store_true", help="also remove tool state and backups")
    return parser


def command_status(args, data_dir: Path, state_file: Path) -> int:
    state = read_state(state_file)
    try:
        install = locate_install(args.steam_root, args.gameinfo)
    except ToolError as exc:
        print("Steam install: not found ({})".format(exc))
        print("Steam Launch Options: run `launch-option` and paste its output into Deadlock's Properties > General.")
        return 0
    print("Steam library: {}".format(install.steam_root or "not detected"))
    print("gameinfo.gi: {}".format(install.gameinfo))
    if install.manifest and install.manifest.is_file():
        signature, build, target = installed_signature(install.manifest)
        print("Steam build: {}{}".format(build, " (update in progress)" if signature is None else ""))
    else:
        print("Steam build: unavailable")
    config_id = str(state.get("config_id", DEFAULT_CONFIG))
    config = CONFIGS.get(config_id)
    description = " ({})".format(config.description) if config else ""
    print("Selected config: {}{}".format(config_id, description))
    print("Last upstream commit: {}".format(state.get("last_upstream_commit", "not installed yet")))
    print("Last upstream path: {}".format(state.get("last_upstream_path", "not installed yet")))
    print("Last upstream check: {}".format(state.get("last_upstream_checked_at", "never")))
    print("Last applied: {}".format(state.get("last_applied_at", "never")))
    print("Steam Launch Options: run `launch-option` and paste its output into Deadlock's Properties > General.")
    return 0


def command_configs() -> int:
    for config in CONFIGS.values():
        print("{:<12} {} [{}]".format(config.name, config.description, config.path))
    return 0


def command_preview(config_id: str, install: SteamInstall, upstream: GitHubUpstream) -> int:
    download = upstream.fetch_config(config_id)
    current = install.gameinfo.read_bytes() if install.gameinfo.is_file() else b""
    print("Config: {} — {}".format(config_id, CONFIGS[config_id].description))
    print("Upstream path: {}".format(download.path))
    print("Commit: {}".format(download.commit))
    diff = diff_text(current, download.data, str(install.gameinfo), download.path)
    print(diff if diff else "(no diff; current file matches upstream)")
    return 0


def command_install(
    config_id: str,
    install: SteamInstall,
    backup_dir: Path,
    upstream: GitHubUpstream,
    dry_run: bool,
    state_file: Path,
) -> int:
    if process_is_running():
        raise ToolError("Close Deadlock before installing a config.")
    download = upstream.fetch_config(config_id)
    current = install.gameinfo.read_bytes() if install.gameinfo.is_file() else b""
    if dry_run:
        print(diff_text(current, download.data, str(install.gameinfo), download.path) or "(no diff)")
        return 0
    backup = install_bytes(install.gameinfo, download.data, backup_dir, "before-" + config_id)
    state = read_state(state_file)
    signature = None
    if install.manifest and install.manifest.is_file():
        signature, _, _ = installed_signature(install.manifest)
    if signature:
        state["last_build_signature"] = signature
        state["pending_signature"] = None
        state["pending_since"] = None
    state.update(
        config_id=config_id,
        last_upstream_commit=download.commit,
        last_upstream_path=download.path,
        last_config_sha256=hashlib.sha256(download.data).hexdigest(),
        last_applied_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    write_state(state_file, state)
    print("Installed {} from upstream commit {}.".format(config_id, download.commit[:12]))
    if backup:
        print("Backup: {}".format(backup))
    else:
        print("The current file already matched; no backup was needed.")
    return 0


def command_backup(install: SteamInstall, backup_dir: Path, name: str) -> int:
    print(backup_file(install.gameinfo, backup_dir, name))
    return 0


def command_restore(install: SteamInstall, backup_dir: Path, name: str) -> int:
    if process_is_running():
        raise ToolError("Close Deadlock before restoring a backup.")
    backup = select_backup(name, backup_dir)
    data = backup.read_bytes()
    validate_gameinfo(data)
    previous = None
    if install.gameinfo.is_file() and install.gameinfo.read_bytes() != data:
        previous = backup_file(install.gameinfo, backup_dir, "before-restore")
    atomic_write(install.gameinfo, data)
    print("Restored {} to {}.".format(backup.name, install.gameinfo))
    if previous:
        print("Previous file backup: {}".format(previous))
    return 0


def sync_upstream(
    install: SteamInstall,
    state_file: Path,
    backup_dir: Path,
    upstream: GitHubUpstream,
    config_id: Optional[str] = None,
) -> str:
    if process_is_running():
        raise ToolError("Deadlock is already running; leaving gameinfo.gi unchanged.")
    if install.manifest and install.manifest.is_file():
        signature, build, target_build = installed_signature(install.manifest)
        if signature is None:
            raise ToolError("Steam reports a Deadlock update in progress; leaving gameinfo.gi unchanged.")
    else:
        signature, build = None, "unknown"

    state = read_state(state_file)
    chosen = config_id or str(state.get("config_id") or DEFAULT_CONFIG)
    download = upstream.fetch_config(chosen)
    backup = install_bytes(install.gameinfo, download.data, backup_dir, "launch-" + build)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    state.update(
        config_id=chosen,
        last_upstream_commit=download.commit,
        last_upstream_path=download.path,
        last_config_sha256=hashlib.sha256(download.data).hexdigest(),
        last_upstream_checked_at=now,
    )
    if signature:
        state["last_build_signature"] = signature
    if backup:
        state["last_applied_at"] = now
    write_state(state_file, state)
    if backup:
        return "Updated {} from upstream commit {}; backup: {}".format(chosen, download.commit[:12], backup)
    return "{} already matches upstream commit {}.".format(chosen, download.commit[:12])


def run_game_command(game_command: List[str]) -> int:
    command = list(game_command)
    if command and command[0] == "--":
        command.pop(0)
    if not command:
        raise ToolError("Steam did not supply the game command. Make sure Launch Options ends with %command%.")
    try:
        return subprocess.run(command, check=False).returncode
    except OSError as exc:
        raise ToolError("Could not start Steam's game command: {}".format(exc)) from exc


def command_launch(
    game_command: List[str],
    install: Optional[SteamInstall],
    state_file: Path,
    backup_dir: Path,
    upstream: GitHubUpstream,
    config_id: Optional[str] = None,
) -> int:
    normalized_command = list(game_command)
    if normalized_command and normalized_command[0] == "--":
        normalized_command.pop(0)
    if not normalized_command:
        raise ToolError("Steam did not supply the game command. Make sure Launch Options ends with %command%.")

    if install is not None:
        try:
            with sync_lock(state_file.parent / "sync.lock") as acquired:
                if acquired:
                    message = sync_upstream(install, state_file, backup_dir, upstream, config_id)
                    print("Deadlock GameInfo: " + message, file=sys.stderr)
                else:
                    print("Deadlock GameInfo: another sync is active; launching without a new check.", file=sys.stderr)
        except (OSError, ToolError) as exc:
            print("Deadlock GameInfo: sync skipped: {}".format(exc), file=sys.stderr)
    else:
        print("Deadlock GameInfo: Steam install not found; launching without a sync.", file=sys.stderr)
    return run_game_command(normalized_command)


def command_uninstall(args) -> int:
    print("Remove the Deadlock Launch Options entry in Steam: Library > Deadlock > Properties > General.")
    if args.purge:
        answer = input("Delete all saved state and backups? Type DELETE to confirm: ")
        if answer != "DELETE":
            print("Kept tool state and backups.")
            return 0
        data_dir, state_file, _ = selected_paths(args.data_dir, args.state_dir)
        shutil.rmtree(data_dir, ignore_errors=True)
        shutil.rmtree(state_file.parent, ignore_errors=True)
        print("Removed tool state and backups.")
    else:
        print("Kept tool state and backups.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir, state_file, backup_dir = selected_paths(args.data_dir, args.state_dir)
    upstream = GitHubUpstream()

    try:
        if args.command == "configs":
            return command_configs()
        if args.command == "launch-option":
            print(launch_option())
            return 0
        if args.command == "uninstall":
            return command_uninstall(args)
        if args.command == "status":
            return command_status(args, data_dir, state_file)

        if args.command == "launch":
            try:
                install = locate_install(args.steam_root, args.gameinfo)
            except (OSError, ToolError):
                install = None
            return command_launch(args.game_command, install, state_file, backup_dir, upstream, args.config)

        install = locate_install(args.steam_root, args.gameinfo)
        if args.command == "preview":
            return command_preview(args.config, install, upstream)
        if args.command == "install":
            return command_install(args.config, install, backup_dir, upstream, args.dry_run, state_file)
        if args.command == "backup":
            return command_backup(install, backup_dir, args.name)
        if args.command == "restore":
            return command_restore(install, backup_dir, args.backup)
        if args.command == "backups":
            for backup in backup_names(backup_dir):
                print("{}  {} bytes".format(backup.name, backup.stat().st_size))
            if not backup_names(backup_dir):
                print("No backups yet.")
            return 0
    except (OSError, ToolError) as exc:
        print("deadlock-gameinfo: " + str(exc), file=sys.stderr)
        return 1
    parser.error("Unsupported command.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
