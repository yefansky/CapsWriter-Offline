# coding: utf-8
"""升级打包回归测试：安装脚本保留用户数据，客户端/管理器带上必要依赖。"""

from __future__ import annotations

import ast
import re
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT_DIR = Path(__file__).resolve().parents[1]
HOT_FILES = ("hot.txt", "hot-server.txt", "hot-rule.txt")
CLIENT_ONLY_MODULES = {
    "sqlite3",
    "tkinter",
    "tkinter.messagebox",
    "tkinter.simpledialog",
    "tkinter.ttk",
    "core.output_history",
    "cw_ui",
}


def _module_items(node: ast.AST) -> set[str]:
    """收集节点中的字符串字面量，兼容 ``base + [...]`` 形式。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    items: set[str] = set()
    for child in ast.iter_child_nodes(node):
        items.update(_module_items(child))
    return items


def _assigned_value(tree: ast.AST, name: str) -> ast.AST | None:
    value = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    value = node.value
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                # ``hiddenimports += collect_submodules(...)`` 不改变静态列表项。
                continue
    return value


def _analysis_arguments(tree: ast.AST, entry_script: str) -> dict[str, ast.AST]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if (
            isinstance(first, ast.List)
            and first.elts
            and isinstance(first.elts[0], ast.Constant)
            and first.elts[0].value == entry_script
        ):
            return {keyword.arg: keyword.value for keyword in node.keywords}
    raise AssertionError(f"未找到 Analysis({entry_script})")


def _parse_files_entries(iss_text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    in_files = False
    for raw_line in iss_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_files = line.lower() == "[files]"
            continue
        if not in_files or not line.startswith("Source:"):
            continue
        source_match = re.match(r'Source:\s*"([^"]*)"\s*(.*)', line)
        if not source_match:
            continue
        rest = source_match.group(2)
        flags_match = re.search(r"Flags:\s*([^;]+)", rest)
        excludes_match = re.search(r'Excludes:\s*"([^"]*)"', rest)
        entries.append(
            {
                "source": source_match.group(1),
                "flags": flags_match.group(1).strip() if flags_match else "",
                "excludes": excludes_match.group(1).strip() if excludes_match else "",
            }
        )
    return entries


class InstallerUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.iss_text = (ROOT_DIR / "installer" / "CapsWriter-Offline.iss").read_text(
            encoding="utf-8"
        )
        self.entries = _parse_files_entries(self.iss_text)

    def test_wildcard_excludes_hotwords_and_user_settings(self):
        wildcard = [entry for entry in self.entries if entry["source"].endswith(r"\*")]
        self.assertEqual(len(wildcard), 1)
        entry = wildcard[0]
        excluded = {item.strip() for item in entry["excludes"].split(",") if item.strip()}
        for name in (*HOT_FILES, "capswriter-settings.json"):
            self.assertIn(name, excluded)
        self.assertIn("recursesubdirs", entry["flags"])
        self.assertNotIn("onlyifdoesntexist", entry["flags"])

    def test_each_hotword_file_installs_only_when_missing(self):
        for name in HOT_FILES:
            matching = [
                entry
                for entry in self.entries
                if entry["source"].endswith("\\" + name)
            ]
            self.assertEqual(len(matching), 1, name)
            self.assertIn("onlyifdoesntexist", matching[0]["flags"])
            self.assertNotIn("recursesubdirs", matching[0]["flags"])

    def test_upgrade_simulation_preserves_existing_hotwords_and_settings(self):
        source_files = list(HOT_FILES) + [
            "capswriter-settings.json",
            "start_manager.exe",
            "core/output_history.py",
        ]
        existing = {
            "hot.txt": "用户词",
            "hot-server.txt": "用户服务词",
            "hot-rule.txt": "用户规则",
            "capswriter-settings.json": '{"shortcuts": []}',
        }
        wildcard = next(entry for entry in self.entries if entry["source"].endswith(r"\*"))
        excluded = {
            item.strip()
            for item in wildcard["excludes"].split(",")
            if item.strip()
        }
        dedicated = {
            entry["source"].replace("\\", "/").rsplit("/", 1)[-1]: entry
            for entry in self.entries
            if entry["source"].endswith(tuple("\\" + name for name in HOT_FILES))
        }

        installed: dict[str, str] = {}
        for name in source_files:
            if name in excluded:
                if name in existing and "onlyifdoesntexist" in dedicated.get(name, {}).get("flags", ""):
                    installed[name] = existing[name]
                elif name in dedicated:
                    installed[name] = "default"
                continue
            if name in excluded:
                continue
            installed[name] = "new-release"

        self.assertEqual(installed["start_manager.exe"], "new-release")
        self.assertEqual(installed["core/output_history.py"], "new-release")
        for name in HOT_FILES:
            self.assertEqual(installed[name], existing[name], name)
        self.assertNotIn("capswriter-settings.json", installed)
        self.assertEqual(existing["capswriter-settings.json"], '{"shortcuts": []}')


class DependencyPackagingTests(unittest.TestCase):
    def test_psutil_is_explicit_client_dependency(self):
        lines = [
            line.strip()
            for line in (ROOT_DIR / "requirements-client.txt")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn("psutil", lines)

    def test_manager_spec_bundles_runtime_dependencies_and_ui(self):
        spec_text = (ROOT_DIR / "build-manager.spec").read_text(encoding="utf-8")
        tree = ast.parse(spec_text)
        manager_imports = _module_items(_assigned_value(tree, "hiddenimports"))
        for module in (*CLIENT_ONLY_MODULES, "psutil"):
            self.assertIn(module, manager_imports)

    def test_build_spec_client_gets_ui_sqlite_and_history_but_server_does_not(self):
        spec_text = (ROOT_DIR / "build.spec").read_text(encoding="utf-8")
        tree = ast.parse(spec_text)
        shared_imports = _module_items(_assigned_value(tree, "hiddenimports"))
        client_imports = _module_items(_assigned_value(tree, "client_hiddenimports"))

        for module in CLIENT_ONLY_MODULES:
            self.assertIn(module, client_imports)
        self.assertNotIn("tkinter", shared_imports)
        self.assertNotIn("cw_ui", shared_imports)

        server_args = _analysis_arguments(tree, "start_server.py")
        client_args = _analysis_arguments(tree, "start_client.py")
        self.assertIsInstance(server_args["hiddenimports"], ast.Name)
        self.assertEqual(server_args["hiddenimports"].id, "hiddenimports")
        self.assertIsInstance(client_args["hiddenimports"], ast.Name)
        self.assertEqual(client_args["hiddenimports"].id, "client_hiddenimports")

    def test_build_spec_keeps_core_external_and_failed_to_bundle_ui_not_server(self):
        spec_text = (ROOT_DIR / "build.spec").read_text(encoding="utf-8")
        tree = ast.parse(spec_text)
        private_modules = _module_items(_assigned_value(tree, "private_module"))
        copy_folders = _module_items(_assigned_value(tree, "copy_folders"))
        self.assertIn("core", private_modules)
        self.assertIn("core", copy_folders)
        self.assertTrue((ROOT_DIR / "core" / "output_history.py").is_file())


class ReleaseIconTests(unittest.TestCase):
    def test_installer_uses_unified_icon_for_setup_and_shortcuts(self):
        iss_text = (ROOT_DIR / "installer" / "CapsWriter-Offline.iss").read_text(
            encoding="utf-8"
        )
        self.assertIn("SetupIconFile=..\\assets\\cw-voice.ico", iss_text)
        icon_lines = [
            line for line in iss_text.splitlines()
            if line.strip().startswith("Name:") and "start_manager.exe" in line
        ]
        self.assertEqual(len(icon_lines), 2)
        for line in icon_lines:
            self.assertIn('IconFilename: "{app}\\assets\\cw-voice.ico"', line)

    def test_build_specs_use_unified_icon(self):
        for name in ("build.spec", "build-manager.spec"):
            spec_text = (ROOT_DIR / name).read_text(encoding="utf-8")
            self.assertIn("assets\\\\cw-voice.ico", spec_text)
            self.assertNotIn("icon.ico", spec_text)


class FrozenRootDirectoryTests(unittest.TestCase):
    def test_frozen_root_dir_uses_executable_directory_not_meipass(self):
        with tempfile.TemporaryDirectory() as directory:
            app_dir = Path(directory) / "CapsWriter-Offline"
            executable = app_dir / "start_manager.exe"
            meipass = Path(directory) / "_MEI123"
            app_dir.mkdir()
            executable.write_text("", encoding="utf-8")
            meipass.mkdir()
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(executable)),
                patch.object(sys, "_MEIPASS", str(meipass), create=True),
            ):
                namespace = runpy.run_path(
                    str(ROOT_DIR / "core" / "runtime_settings.py")
                )
        self.assertEqual(namespace["ROOT_DIR"], app_dir.resolve())
        self.assertEqual(
            namespace["SETTINGS_PATH"],
            app_dir.resolve() / "capswriter-settings.json",
        )

    def test_source_root_dir_remains_repository_root(self):
        namespace = runpy.run_path(str(ROOT_DIR / "core" / "runtime_settings.py"))
        self.assertEqual(namespace["ROOT_DIR"], ROOT_DIR.resolve())


if __name__ == "__main__":
    unittest.main()
