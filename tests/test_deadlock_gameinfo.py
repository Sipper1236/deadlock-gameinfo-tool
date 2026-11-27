import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import deadlock_gameinfo as tool


def config_bytes(value="120"):
    body = (
        'GameInfo\n'
        '{\n'
        '  game "citadel"\n'
        '  ConVars\n'
        '  {\n'
        '    fps_max "' + str(value) + '"\n'
        '  }\n'
        '}\n'
    ).encode("utf-8")
    return body + b"// " + b"x" * 1200 + b"\n"


def write_manifest(path, build="100", target="100", updated="1234"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '"AppState"\n{\n'
        '  "appid" "1422450"\n'
        '  "installdir" "Deadlock"\n'
        '  "buildid" "' + build + '"\n'
        '  "TargetBuildID" "' + target + '"\n'
        '  "LastUpdated" "' + updated + '"\n'
        '}\n',
        encoding="utf-8",
    )


class FakeUpstream:
    def __init__(self, data=None):
        self.data = data or config_bytes("240")
        self.calls = []

    def fetch_config(self, name):
        self.calls.append(name)
        return tool.ConfigDownload(self.data, "a" * 40, tool.CONFIGS[name].path)


class ManifestTests(unittest.TestCase):
    def test_parses_values_and_detects_incomplete_update(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = Path(temp) / "appmanifest.acf"
            write_manifest(manifest, build="10", target="11")
            signature, build, target = tool.installed_signature(manifest)
            self.assertIsNone(signature)
            self.assertEqual((build, target), ("10", "11"))

            write_manifest(manifest, build="11", target="11", updated="4321")
            signature, build, target = tool.installed_signature(manifest)
            self.assertEqual(signature, "11:4321")

    def test_libraryfolders_paths_are_decoded(self):
        text = (
            '"libraryfolders"\n{\n'
            '  "0" { "path" "/home/user/.local/share/Steam" }\n'
            '  "1" { "path" "D:\\\\Steam Library" }\n'
            '}\n'
        )
        self.assertEqual(
            tool.parse_library_paths(text),
            ["/home/user/.local/share/Steam", "D:\\Steam Library"],
        )
        legacy = '"LibraryFolders" { "0" "/home/user/Steam" "1" "E:\\\\Games\\\\Steam" }'
        self.assertEqual(
            tool.parse_library_paths(legacy),
            ["/home/user/Steam", "E:\\Games\\Steam"],
        )

    def test_windows_registry_roots_are_discovered(self):
        class FakeKey:
            def __init__(self, hive, name):
                self.hive = hive
                self.name = name

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        class FakeWinreg:
            HKEY_CURRENT_USER = 1
            HKEY_LOCAL_MACHINE = 2

            @staticmethod
            def OpenKey(hive, name):
                return FakeKey(hive, name)

            @staticmethod
            def QueryValueEx(key, value_name):
                values = {
                    (1, r"Software\Valve\Steam", "SteamPath"): r"C:\Program Files (x86)\Steam",
                    (2, r"Software\WOW6432Node\Valve\Steam", "InstallPath"): r"D:\Steam",
                }
                try:
                    return values[(key.hive, key.name, value_name)], 1
                except KeyError as exc:
                    raise OSError("missing registry value") from exc

        with patch.object(tool.os, "name", "nt"), patch.dict("sys.modules", {"winreg": FakeWinreg}):
            roots = tool._registry_steam_roots()
        root_strings = [str(root) for root in roots]
        self.assertIn(r"C:\Program Files (x86)\Steam", root_strings)
        self.assertIn(r"D:\Steam", root_strings)

    def test_explicit_steam_root_locates_gameinfo(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = root / "steamapps/appmanifest_1422450.acf"
            write_manifest(manifest)
            target = root / "steamapps/common/Deadlock/game/citadel/gameinfo.gi"
            target.parent.mkdir(parents=True)
            target.write_bytes(config_bytes())
            install = tool.locate_install(str(root))
            self.assertEqual(install.steam_root, root)
            self.assertEqual(install.manifest, manifest)
            self.assertEqual(install.gameinfo, target)


class ConfigTests(unittest.TestCase):
    def test_validates_gameinfo_and_rejects_bad_braces(self):
        tool.validate_gameinfo(config_bytes())
        with self.assertRaises(tool.ToolError):
            tool.validate_gameinfo(config_bytes()[:-1203] + b"}\n")

    def test_resolves_branch_and_fetches_config_at_pinned_commit(self):
        branch = json.dumps({"commit": {"sha": "b" * 40}}).encode("utf-8")
        with patch.object(tool, "_http_get", side_effect=[branch, config_bytes()]) as get:
            result = tool.GitHubUpstream().fetch_config("sqooky")
        self.assertEqual(result.commit, "b" * 40)
        self.assertEqual(result.path, tool.CONFIGS["sqooky"].path)
        self.assertIn("/" + "b" * 40 + "/Sqooky%27s%20.gi/gameinfo.gi", get.call_args_list[1].args[0])

    def test_diff_shows_changes(self):
        diff = tool.diff_text(config_bytes("120"), config_bytes("240"), "old", "new")
        self.assertIn("-    fps_max \"120\"", diff)
        self.assertIn("+    fps_max \"240\"", diff)

    def test_preview_does_not_modify_target(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "gameinfo.gi"
            original = config_bytes("120")
            target.write_bytes(original)
            install = tool.SteamInstall(None, None, target)
            fake = FakeUpstream()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                tool.command_preview("sqooky", install, fake)
            self.assertEqual(target.read_bytes(), original)
            self.assertIn("Commit: " + "a" * 40, output.getvalue())


class FileOperationTests(unittest.TestCase):
    def test_install_backs_up_and_restore_preserves_exact_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "gameinfo.gi"
            backups = root / "backups"
            old = config_bytes("120")
            new = config_bytes("240")
            target.write_bytes(old)
            backup = tool.install_bytes(target, new, backups, "test")
            self.assertEqual(target.read_bytes(), new)
            self.assertIsNotNone(backup)
            self.assertEqual(backup.read_bytes(), old)
            tool.atomic_write(target, backup.read_bytes())
            self.assertEqual(target.read_bytes(), old)

    def test_identical_install_does_not_create_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "gameinfo.gi"
            data = config_bytes()
            target.write_bytes(data)
            self.assertIsNone(tool.install_bytes(target, data, root / "backups", "same"))
            self.assertFalse((root / "backups").exists())

    def test_rejects_bad_source_without_changing_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "gameinfo.gi"
            old = config_bytes("120")
            target.write_bytes(old)
            with self.assertRaises(tool.ToolError):
                tool.install_bytes(target, b"bad", root / "backups", "bad")
            self.assertEqual(target.read_bytes(), old)
            self.assertFalse((root / "backups").exists())

    def test_backup_selection_uses_latest_and_blocks_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backups = root / "backups"
            backups.mkdir()
            first = backups / "gameinfo-one.gi"
            first.write_bytes(config_bytes("1"))
            selected = tool.select_backup(first.name, backups)
            self.assertEqual(selected, first)
            with self.assertRaises(tool.ToolError):
                tool.select_backup("../gameinfo.gi", backups)


class LaunchTests(unittest.TestCase):
    def test_launch_option_keeps_steam_command_placeholder(self):
        option = tool.render_launch_option(
            "/usr/bin/python3", "/home/user/My Tools/deadlock_gameinfo.py"
        )
        self.assertIn("'/home/user/My Tools/deadlock_gameinfo.py'", option)
        self.assertTrue(option.endswith("launch -- %command%"))
        self.assertEqual(option.count("%command%"), 1)

    def test_windows_launch_option_quotes_executable_paths(self):
        option = tool.render_launch_option(
            r"C:\Python\python.exe",
            r"C:\Users\Ray\My Tools\deadlock_gameinfo.py",
            windows=True,
        )
        self.assertIn('"C:\\Users\\Ray\\My Tools\\deadlock_gameinfo.py"', option)
        self.assertTrue(option.endswith("launch -- %command%"))

    def test_launch_syncs_upstream_then_runs_steam_command(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = root / "appmanifest.acf"
            target = root / "gameinfo.gi"
            write_manifest(manifest, build="100", target="100", updated="1")
            old = config_bytes("120")
            target.write_bytes(old)
            install = tool.SteamInstall(root, manifest, target)
            state = root / "state/state.json"
            backups = root / "backups"
            upstream = FakeUpstream()

            completed = tool.subprocess.CompletedProcess(["game"], 7)
            with patch.object(tool, "process_is_running", return_value=False), patch.object(
                tool.subprocess, "run", return_value=completed
            ) as run, contextlib.redirect_stderr(io.StringIO()):
                result = tool.command_launch(["/bin/echo", "game-args"], install, state, backups, upstream)
                repeated = tool.command_launch(["/bin/echo", "game-args"], install, state, backups, upstream)

            self.assertEqual(result, 7)
            self.assertEqual(repeated, 7)
            self.assertEqual(target.read_bytes(), upstream.data)
            self.assertEqual(len(tool.backup_names(backups)), 1)
            self.assertEqual(upstream.calls, ["sqooky", "sqooky"])
            state_data = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(state_data["last_upstream_commit"], "a" * 40)
            self.assertEqual(state_data["last_build_signature"], "100:1")
            self.assertEqual(run.call_count, 2)
            run.assert_called_with(["/bin/echo", "game-args"], check=False)

    def test_invalid_upstream_skips_sync_but_still_launches_game(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "gameinfo.gi"
            old = config_bytes("120")
            target.write_bytes(old)
            install = tool.SteamInstall(None, None, target)
            state = Path(temp) / "state.json"
            backups = Path(temp) / "backups"
            upstream = FakeUpstream(b"not a config")
            completed = tool.subprocess.CompletedProcess(["game"], 9)
            with patch.object(tool, "process_is_running", return_value=False), patch.object(
                tool.subprocess, "run", return_value=completed
            ) as run, contextlib.redirect_stderr(io.StringIO()):
                result = tool.command_launch(["/bin/echo", "game-args"], install, state, backups, upstream)
            self.assertEqual(result, 9)
            self.assertEqual(target.read_bytes(), old)
            self.assertFalse(backups.exists())
            run.assert_called_once_with(["/bin/echo", "game-args"], check=False)

    def test_launch_parser_preserves_original_game_arguments(self):
        args = tool.build_parser().parse_args(["launch", "--", "/opt/game/deadlock", "--windowed"])
        self.assertEqual(args.game_command, ["--", "/opt/game/deadlock", "--windowed"])
        completed = tool.subprocess.CompletedProcess(["game"], 0)
        with patch.object(tool.subprocess, "run", return_value=completed) as run:
            self.assertEqual(tool.run_game_command(args.game_command), 0)
        run.assert_called_once_with(["/opt/game/deadlock", "--windowed"], check=False)

    def test_launch_without_steam_command_does_not_sync(self):
        upstream = FakeUpstream()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "gameinfo.gi"
            target.write_bytes(config_bytes())
            install = tool.SteamInstall(None, None, target)
            with self.assertRaises(tool.ToolError):
                tool.command_launch([], install, root / "state.json", root / "backups", upstream)
        self.assertEqual(upstream.calls, [])

    def test_sync_lock_does_not_remove_another_process_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            lock = Path(temp) / "sync.lock"
            with tool.sync_lock(lock) as first:
                self.assertTrue(first)
                with tool.sync_lock(lock) as second:
                    self.assertFalse(second)
                self.assertTrue(lock.exists())
            self.assertFalse(lock.exists())


if __name__ == "__main__":
    unittest.main()
