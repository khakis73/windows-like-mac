import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import setup
from setup import snap


class SetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Never read a developer's untracked device overrides in these tests.
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        shutil.copytree(setup.ROOT / "config", root / "config",
                        ignore=shutil.ignore_patterns("devices.local.json"))
        shutil.copy(setup.ROOT / "Brewfile", root)
        patcher = patch.object(setup, "ROOT", root)
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Mac テスト ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.backups = self.home / snap.STATE
        self.empty = {"brew": {}, "cask": {}}
        self.full = {"brew": {}, "cask": {}}
        for kind, name in setup.packages():
            self.full[kind][name] = ["1"]
        self.out = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.out))
        stack.enter_context(patch.object(setup, "app", return_value=True))
        self.brew = stack.enter_context(patch.object(setup, "brew"))

    def test_dry_run(self):
        with patch("sys.argv", ["setup.sh", "--terminal", "--dry-run"]), \
             patch.object(Path, "home", return_value=self.home), \
             patch.object(setup, "inventory", return_value=self.empty):
            setup.main()
        self.brew.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_reapply_and_restore(self):
        setup.apply(self.home, self.full, [], setup.plan(self.home))
        self.assertEqual(setup.plan(self.home), {})
        setup.apply(self.home, self.full, [], setup.plan(self.home))
        self.brew.assert_not_called()
        stamp, = [p.name for p in self.backups.iterdir()]
        snap.restore(self.home, stamp)
        code = re.search(r"--confirm (\w+)", self.out.getvalue())[1]
        snap.restore(self.home, stamp, code)
        self.assertEqual(set(setup.plan(self.home)), set(setup.CONFIG) | {"karabiner.json"})

    def test_preserve_existing_config(self):
        for name in [".profile", ".bash_login", ".tmux.conf", ".bashrc"]:
            path = self.home / name
            path.write_text("user")
            with self.assertRaises(ValueError):
                setup.plan(self.home)
            self.assertEqual(path.read_text(), "user")
            path.unlink()

    def test_no_overwrite_between_plan_and_install(self):
        changes = setup.plan(self.home)
        stamp = snap.snapshot(self.home, changes, "setup")
        (self.home / ".bashrc").write_text("new")
        with self.assertRaises(FileExistsError):
            setup.deploy(self.home, changes, stamp)
        self.assertEqual((self.home / ".bashrc").read_text(), "new")

    def test_install_only_missing(self):
        before = {"brew": dict(self.full["brew"]), "cask": {}}
        del before["brew"]["tmux"]
        needed = setup.missing(self.home, before)
        self.assertEqual(needed, [("brew", "tmux")])
        with patch.object(setup, "inventory", return_value=self.full):
            setup.apply(self.home, before, needed, {})
        self.brew.assert_called_once_with("bundle", "install", "--no-upgrade", "--file=-",
                                          input='brew "tmux"\n')
        folder, = self.backups.iterdir()
        self.assertEqual(json.loads((folder / "packages-before.json").read_text()), before)
        self.assertFalse((self.home / ".bashrc").exists())

    def test_install_failure_leaves_settings_untouched(self):
        self.brew.side_effect = subprocess.CalledProcessError(1, "brew")
        with patch.object(setup, "inventory", return_value=self.empty), \
             self.assertRaises(subprocess.CalledProcessError):
            setup.apply(self.home, self.empty, setup.packages(), setup.plan(self.home))
        self.assertFalse((self.home / ".bashrc").exists())
        self.assertTrue(next(self.backups.iterdir()).is_dir())

    def test_package_groups(self):
        self.assertEqual(setup.packages("keyboard"), [("cask", "karabiner-elements")])
        self.assertNotIn(("cask", "karabiner-elements"), setup.packages("terminal"))
        self.assertEqual(setup.packages(), setup.packages("terminal") + setup.packages("keyboard"))
        self.assertEqual(set(setup.plan(self.home, "keyboard")), {"mac-setup.json", "karabiner.json"})

    def test_keyboard_rules_limited_to_external_device(self):
        setup.validate()
        for rule in setup.keyboard_rules():
            for item in rule["manipulators"]:
                device, = [c for c in item["conditions"] if c["type"] == "device_if"]
                kind = "is_pointing_device" if "pointing_button" in item["from"] else "is_keyboard"
                self.assertEqual(device["identifiers"], [{"vendor_id": 1133, "product_id": 50504,
                                                          kind: True}])
        broken = json.loads(json.dumps(setup.keyboard_rules()))
        broken[0]["manipulators"][0]["conditions"].pop()
        with patch.object(setup, "keyboard_rules", return_value=broken), self.assertRaises(ValueError):
            setup.validate()

    def test_editor_group(self):
        self.assertEqual(set(setup.plan(self.home, "editor")), {"settings.json", "keybindings.json"})
        self.assertEqual(setup.packages("editor"), [])
        broken = [{"key": "ctrl+c", "command": "editor.action.clipboardCopyAction"}]
        path = setup.ROOT / "config" / setup.CONFIG["keybindings.json"]
        real = path.read_bytes
        with patch.object(Path, "read_bytes", lambda self: json.dumps(broken).encode()
                          if self == path else real.__func__(self)), self.assertRaises(ValueError):
            setup.validate()

    def test_update_only_files_setup_wrote(self):
        setup.apply(self.home, self.full, [], setup.plan(self.home))
        root = self.home / "repo"
        shutil.copytree(setup.ROOT / "config", root / "config")
        shutil.copy(setup.ROOT / "Brewfile", root)
        (root / "config/bash/bashrc").write_text("# new version\n")
        with patch.object(setup, "ROOT", root):
            changes = setup.plan(self.home)
            self.assertEqual(changes, {"bashrc": b"# new version\n"})
            setup.apply(self.home, self.full, [], changes)
            self.assertEqual((self.home / ".bashrc").read_text(), "# new version\n")
            self.assertEqual(setup.plan(self.home), {})
            # Restoring the update brings back the previous version, after which it is no longer ours.
            stamp = max(p.name for p in self.backups.iterdir())
            snap.restore(self.home, stamp)
            snap.restore(self.home, stamp, re.findall(r"--confirm (\w+)", self.out.getvalue())[-1])
            self.assertNotEqual((self.home / ".bashrc").read_text(), "# new version\n")
            with self.assertRaises(ValueError):
                setup.plan(self.home)
            # A file edited by hand is never updated.
            setup_bashrc = self.home / ".bashrc"
            setup_bashrc.write_text("user")
            with self.assertRaises(ValueError):
                setup.plan(self.home)
            self.assertEqual(setup_bashrc.read_text(), "user")

    def test_karabiner_merge_keeps_user_settings(self):
        path = self.home / snap.TARGETS["karabiner.json"]
        path.parent.mkdir(parents=True)
        mouse = {"is_pointing_device": True, "product_id": 50504, "vendor_id": 1133}
        user = {"global": {"show_in_menu_bar": False}, "profiles": [
            {"name": "other", "selected": False},
            {"name": "main", "selected": True,
             "complex_modifications": {"rules": [{"description": "user rule", "manipulators": []},
                                                 {"description": "mac-setup old name", "manipulators": []}]},
             "devices": [{"identifiers": mouse, "mouse_swap_wheels": True}]}]}
        path.write_text(json.dumps(user))
        merged = json.loads(setup.karabiner(self.home))
        self.assertEqual(merged["global"], user["global"])
        self.assertEqual(merged["profiles"][0], user["profiles"][0])
        profile = merged["profiles"][1]
        names = [r["description"] for r in profile["complex_modifications"]["rules"]]
        self.assertEqual(names, ["user rule", "mac-setup old name"] + [r["description"] for r in setup.keyboard_rules()])
        device, = [d for d in profile["devices"] if d["identifiers"] == mouse]
        self.assertTrue(device["mouse_swap_wheels"] and device["mouse_flip_vertical_wheel"])
        self.assertEqual(setup.enabled(merged), [])
        path.write_bytes(setup.karabiner(self.home))
        self.assertIsNone(setup.karabiner(self.home))

    def test_verify_one_group_never_installs_or_checks_unrelated_settings(self):
        (self.home / ".bashrc").write_text("user")
        for group in ("keyboard", "editor"):
            with self.subTest(group=group), \
                 patch("sys.argv", ["setup.sh", "--verify", "--" + group]), \
                 patch.object(Path, "home", return_value=self.home), \
                 patch.object(setup, "inventory", side_effect=AssertionError), \
                 patch.object(setup, "verify_" + group) as check, \
                 patch.object(setup, "apply", side_effect=AssertionError):
                setup.main()
                check.assert_called_once_with(self.home.resolve())
        self.brew.assert_not_called()
        self.assertFalse(self.backups.exists())

    def test_verify_missing_keyboard_is_read_only(self):
        with patch("sys.argv", ["setup.sh", "--keyboard", "--verify"]), \
             patch.object(Path, "home", return_value=self.home), \
             self.assertRaisesRegex(ValueError, "未反映"):
            setup.main()
        self.brew.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_conflicting_flags_never_apply(self):
        for args in (["--verify", "--packages-only"], ["--verify", "--dry-run"],
                     ["--set-jis", "--editor"], ["--keyboard", "--verify", "--set-jis"]):
            with self.subTest(args=args), patch("sys.argv", ["setup.sh", *args]), \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                setup.main()
        self.brew.assert_not_called()

    def test_edit_before_backup_stops_setup(self):
        path = self.write_profile(virtual_hid_keyboard={"keyboard_type_v2": "jis"})

        def inventory():
            path.write_text('{"profiles":[]}')
            return self.full

        with patch("sys.argv", ["setup.sh", "--keyboard"]), \
             patch.object(Path, "home", return_value=self.home), \
             patch.object(setup, "inventory", side_effect=inventory), \
             self.assertRaisesRegex(ValueError, "計画中に変更"):
            setup.main()
        self.assertEqual(path.read_text(), '{"profiles":[]}')
        self.assertFalse((self.home / snap.TARGETS["mac-setup.json"]).exists())
        self.brew.assert_not_called()

    def test_default_asset_unchanged(self):
        data = (setup.ROOT / "config/karabiner/mac-setup.json").read_bytes()
        self.assertEqual(setup.plan(self.home, "keyboard")["mac-setup.json"], data)

    def test_missing_editor_shell_stops_before_writes(self):
        with patch("sys.argv", ["setup.sh", "--editor"]), \
             patch.object(setup, "BASH", str(self.home / "missing")), \
             patch.object(setup, "validate_editor"), \
             patch.object(setup, "inventory", return_value=self.full), \
             patch.object(Path, "home", return_value=self.home), \
             self.assertRaisesRegex(ValueError, "brew install bash"):
            setup.main()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_local_devices(self):
        root = self.home / "repo"
        shutil.copytree(setup.ROOT / "config", root / "config")
        local = root / "config/karabiner/devices.local.json"
        local.write_text(json.dumps({"keyboard": {"vendor_id": 1, "product_id": 2},
                                     "mouse": {"vendor_id": 3, "product_id": 4}}))
        with patch.object(setup, "ROOT", root):
            setup.validate()
            changes = setup.plan(self.home, "keyboard")
            rules = json.loads(changes["mac-setup.json"])["rules"]
            profile = json.loads(changes["karabiner.json"])["profiles"][0]
            self.assertEqual(profile["complex_modifications"]["rules"], rules)
            keyboard, mouse = [d["identifiers"] for d in profile["devices"]]
            self.assertEqual(keyboard, {"is_keyboard": True, "vendor_id": 1, "product_id": 2})
            self.assertEqual(mouse, {"is_pointing_device": True, "vendor_id": 3, "product_id": 4})
            for rule in rules:
                for m in rule["manipulators"]:
                    device, = [c for c in m["conditions"] if c["type"] == "device_if"]
                    self.assertEqual(device["identifiers"],
                                     [mouse if "pointing_button" in m["from"] else keyboard])
            setup.apply(self.home, self.full, [], changes)
            self.assertEqual(setup.plan(self.home, "keyboard"), {})
            local.unlink()
            changes = setup.plan(self.home, "keyboard")
            self.assertEqual(set(changes), {"mac-setup.json", "karabiner.json"})
            setup.apply(self.home, self.full, [], changes)
            self.assertEqual(setup.plan(self.home, "keyboard"), {})
            for value in (True, -1, 65536, "1133", None):
                local.write_text(json.dumps({"keyboard": {"vendor_id": value, "product_id": 2},
                                             "mouse": {"vendor_id": 3, "product_id": 4}}))
                with self.assertRaises(ValueError):
                    setup.plan(self.home, "keyboard")
            local.write_text("{}")
            with self.assertRaises(ValueError):
                setup.plan(self.home, "keyboard")

    def write_profile(self, **fields):
        path = self.home / snap.TARGETS["karabiner.json"]
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps({"profiles": [{"selected": True, **fields}]}))
        return path

    def test_jis_change_requires_explicit_choice(self):
        path = self.write_profile(virtual_hid_keyboard={"keyboard_type_v2": "ansi", "country_code": 9})
        before = path.read_bytes()
        with patch.object(Path, "home", return_value=self.home), \
             patch.object(setup, "inventory", return_value=self.full), \
             patch.object(setup, "verify_keyboard"), patch("sys.argv", ["setup.sh", "--keyboard"]):
            with self.assertRaisesRegex(ValueError, "--set-jis"):
                setup.main()
            self.assertFalse(self.backups.exists())
            self.assertEqual(path.read_bytes(), before)
            sys.argv.append("--dry-run")
            setup.main()
            self.assertIn("--set-jis", self.out.getvalue())
            self.assertEqual(path.read_bytes(), before)
            sys.argv[-1] = "--set-jis"
            setup.main()
            self.assertEqual(json.loads(path.read_bytes())["profiles"][0]["virtual_hid_keyboard"],
                             {"keyboard_type_v2": "jis", "country_code": 9})
            sys.argv.pop()
            setup.main()

    def test_karabiner_conflicts(self):
        key = {"is_keyboard": True, "vendor_id": 1133, "product_id": 50504}
        mouse = {"is_pointing_device": True, "vendor_id": 1133, "product_id": 50504}
        for fields in ({"devices": [{"identifiers": key, "fn_function_keys": [{"custom": True}]}]},
                       {"devices": [{"identifiers": mouse, "ignore": True}]},
                       {"devices": [{"identifiers": mouse, "mouse_flip_vertical_wheel": False}]},
                       {"devices": [{"identifiers": key}, {"identifiers": key}]},
                       {"complex_modifications": {"rules": [dict(setup.keyboard_rules()[0], enabled=False)]}},
                       {"selected": False}):
            with self.subTest(fields=fields):
                path = self.write_profile(**fields)
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    setup.plan(self.home, "keyboard")
                self.assertEqual(path.read_bytes(), before)

    def test_karabiner_preserves_rule_order_and_manual_edits(self):
        first = setup.keyboard_rules()[0]
        custom = {"description": "mac-setup custom", "manipulators": []}
        path = self.write_profile(complex_modifications={"rules": [first, custom]})
        setup.apply(self.home, self.full, [], setup.plan(self.home, "keyboard"))
        data = json.loads(path.read_bytes())
        rules = data["profiles"][0]["complex_modifications"]["rules"]
        self.assertEqual(rules[:2], [first, custom])
        rules[0]["manipulators"].pop()
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            setup.plan(self.home, "keyboard")

    def test_enabled_rules(self):
        rules = json.loads(json.dumps(setup.keyboard_rules()))
        config = {"profiles": [{"selected": False},
                               {"selected": True, "complex_modifications": {"rules": rules},
                                "virtual_hid_keyboard": {"keyboard_type_v2": "jis"}}]}
        self.assertEqual(setup.enabled(config), [])
        rules[0]["enabled"] = False
        rules[1]["manipulators"].pop()
        config["profiles"][1]["virtual_hid_keyboard"]["keyboard_type_v2"] = "ansi"
        self.assertEqual(len(setup.enabled(config)), 3)
        self.assertEqual(len(setup.enabled({})), len(rules) + 1)


if __name__ == "__main__":
    unittest.main()
