"""Setup for Apple Silicon. All writes require an explicit action."""
import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshots as snap

ROOT = Path(__file__).resolve().parents[1]
BREW = "/opt/homebrew/bin/brew"
BASH = "/opt/homebrew/bin/bash"
TMUX = "/opt/homebrew/bin/tmux"
# Version 17 moved the CLI into the app bundle. Older versions use the support directory.
KARABINER_CLI = ["/Applications/Karabiner-Elements.app/Contents/Helpers/karabiner_cli",
                 "/Library/Application Support/org.pqrs/Karabiner-Elements/bin/karabiner_cli"]
GROUPS = {
    "terminal": {
        "bashrc": "bash/bashrc",
        "bash_profile": "bash/bash_profile",
        "inputrc": "bash/inputrc",
        "tmux.conf": "tmux/tmux.conf",
        "ubuntu-bash.json": "iterm2/ubuntu-bash.json",
    },
    "keyboard": {
        "mac-setup.json": "karabiner/mac-setup.json",
    },
    # karabiner.json is owned by Karabiner. setup merges only its own parts (see karabiner()).
    "editor": {
        "settings.json": "vscode/settings.json",
        "keybindings.json": "vscode/keybindings.json",
    },
}
CONFIG = {key: src for files in GROUPS.values() for key, src in files.items()}
# Casks that may also be installed without Homebrew.
APPS = {"iterm2": ("iTerm.app", "Contents/MacOS/iTerm2"),
        "karabiner-elements": ("Karabiner-Elements.app", "Contents/Info.plist"),
        "visual-studio-code": ("Visual Studio Code.app", "Contents/Info.plist")}
# Which app each group configures. VS Code is managed outside the Brewfile.
GROUP_APPS = {"terminal": "iterm2", "keyboard": "karabiner-elements", "editor": "visual-studio-code"}
# Keyboard rules must never change these apps (terminal Ctrl+C, VS Code keybindings).
EXCLUDED = ["^com\\.googlecode\\.iterm2$", "^com\\.apple\\.Terminal$", "^dev\\.warp\\.Warp",
            "^com\\.microsoft\\.VSCode", "^com\\.todesktop\\.230313mzl4w4u92$"]


def brew(*args, **kwargs):
    env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ANALYTICS="1",
               HOMEBREW_NO_INSTALL_CLEANUP="1", HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK="1")
    return subprocess.run([BREW, *args], env=env, umask=0o022, check=True, text=True, **kwargs)


def packages(group=None):
    # Accept only explicit formula/cask declarations. Pass only missing ones to Bundle.
    result, current = [], None
    for line in (ROOT / "Brewfile").read_text().splitlines():
        line = line.strip()
        marker = re.fullmatch(r"# group: ([a-z]+)", line)
        if marker:
            current = marker[1]
            if current not in GROUPS:
                raise ValueError(f"Brewfileの未対応のグループ {current}")
            continue
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r'(brew|cask) "([a-z0-9@+._-]+)"', line)
        if not match or not current:
            raise ValueError(f"Brewfileの未対応の行 {line}")
        if group in (None, current):
            result.append(match.groups())
    return result


def inventory():
    result = {}
    for kind, flag in (("brew", "--formula"), ("cask", "--cask")):
        rows = brew("list", flag, "--versions", stdout=subprocess.PIPE).stdout.splitlines()
        result[kind] = {row.split()[0]: row.split()[1:] for row in rows if row.strip()}
    return result


def app(home, cask):
    bundle, marker = APPS[cask]
    return next((path for path in [Path("/Applications") / bundle, home / "Applications" / bundle]
                 if (path / marker).is_file()), None)


def missing(home, installed, group=None):
    return [(kind, name) for kind, name in packages(group) if name not in installed[kind]
            and not (kind == "cask" and name in APPS and app(home, name))]


def plan(home, group=None, *, set_jis=False, preview=True):
    keyboard = keyboard_config() if group in (None, "keyboard") else None
    changes, conflicts = {}, []
    for key, src in (GROUPS[group] if group else CONFIG).items():
        if key == "mac-setup.json":
            data = json.dumps(keyboard[1], ensure_ascii=False, indent=2).encode() + b"\n"
        else:
            data = snap.read_plain(ROOT / "config" / src)
        meta, current = snap.capture(home, key)
        if meta == snap.MISSING:
            changes[key] = data
        elif meta["kind"] == "file" and current == data:
            continue
        # Update only what setup wrote last and nobody edited since. Anything else is the user's.
        elif meta["kind"] == "file" and snap.owned(home, key):
            changes[key] = data
        else:
            conflicts.append(snap.TARGETS[key])
    if keyboard:
        merged = karabiner(home, keyboard, set_jis=set_jis, preview=preview)
        if merged is not None:
            changes["karabiner.json"] = merged
    # Creating these files could shadow existing login or tmux settings.
    for key, alternatives in (("bash_profile", [".bash_login", ".profile"]),
                              ("tmux.conf", [".config/tmux/tmux.conf"])):
        for alt in alternatives:
            if key in changes and os.path.lexists(home / alt):
                conflicts.append(alt)
    if conflicts:
        raise ValueError("既存設定を保護するため停止 " + ", ".join(conflicts))
    return changes


def validate_terminal():
    for name in ("bash_profile", "bashrc"):
        subprocess.run(["/bin/bash", "-n", ROOT / "config" / CONFIG[name]], check=True)
    profile = json.loads((ROOT / "config" / CONFIG["ubuntu-bash.json"]).read_bytes())["Profiles"][0]
    if profile["Command"] != BASH + " --login" or profile["Custom Command"] != "Yes":
        raise ValueError("iTerm2の起動設定を確認してください")


def validate_keyboard():
    for rule in keyboard_rules():
        for item in rule["manipulators"]:
            kinds = {c["type"]: c for c in item.get("conditions", [])}
            # Rules emitting Command must leave terminals and editors alone (Ctrl+C interrupts there).
            command = any("command" in m for to in item["to"] for m in to.get("modifiers", []))
            if "device_if" not in kinds or command and not set(EXCLUDED) <= set(
                    kinds.get("frontmost_application_unless", {}).get("bundle_identifiers", [])):
                raise ValueError(f"キー変換の対象条件を確認してください {rule['description']}")


def validate_editor():
    editor = json.loads((ROOT / "config" / CONFIG["settings.json"]).read_bytes())
    profile = editor["terminal.integrated.profiles.osx"][editor["terminal.integrated.defaultProfile.osx"]]
    if profile != {"path": BASH, "args": ["--login"]}:
        raise ValueError("VS Codeのターミナル設定を確認してください")
    # Every Ctrl binding must say whether it applies to the terminal, so Ctrl+C still interrupts.
    for item in json.loads((ROOT / "config" / CONFIG["keybindings.json"]).read_bytes()):
        if "terminalFocus" not in item.get("when", ""):
            raise ValueError(f"VS Codeのキー割り当てに条件がありません {item['key']}")


def validate(group=None):
    if group in (None, "terminal"):
        validate_terminal()
    if group in (None, "keyboard"):
        validate_keyboard()
    if group in (None, "editor"):
        validate_editor()


def keyboard_config():
    """Render device filters and profile settings from the same local IDs."""
    folder = ROOT / "config/karabiner"
    profile = json.loads(snap.read_plain(folder / "profile.json"))
    asset = json.loads(snap.read_plain(folder / "mac-setup.json"))
    local = folder / "devices.local.json"
    if os.path.lexists(local):
        ids = json.loads(snap.read_plain(local))
        if not isinstance(ids, dict) or set(ids) != {"keyboard", "mouse"}:
            raise ValueError("devices.local.json に keyboard と mouse を指定してください")
        for device in profile["devices"]:
            target = device["identifiers"]
            role = "keyboard" if target.get("is_keyboard") else "mouse"
            values = ids[role]
            if (not isinstance(values, dict) or set(values) != {"vendor_id", "product_id"}
                    or not all(type(v) is int and 0 <= v <= 65535 for v in values.values())):
                raise ValueError(f"{role} の vendor_id と product_id は 0〜65535 の整数で指定してください")
            target.update(values)
    keyboard, = [d["identifiers"] for d in profile["devices"] if d["identifiers"].get("is_keyboard")]
    mouse, = [d["identifiers"] for d in profile["devices"] if d["identifiers"].get("is_pointing_device")]
    for rule in asset["rules"]:
        for item in rule["manipulators"]:
            condition, = [c for c in item["conditions"] if c["type"] == "device_if"]
            target = mouse if "pointing_button" in item["from"] else keyboard
            # Preserve the original JSON key order to avoid spurious asset updates.
            identifier, = condition["identifiers"]
            if identifier.keys() != target.keys():
                raise ValueError("機器を限定する条件を確認してください")
            identifier.update(target)
    return profile, asset


def keyboard_rules():
    return keyboard_config()[1]["rules"]


def selected_profile(config):
    selected = [p for p in config.get("profiles", []) if p.get("selected") is True]
    if len(selected) != 1:
        raise ValueError("Karabinerで使用するプロファイルを1つ選択してください")
    return selected[0]


def merge_rules(home, rules, desired):
    # Never infer ownership from a name prefix. Keep the order of existing rules.
    previous = {}
    if snap.owned(home, "mac-setup.json"):
        old = json.loads(snap.capture(home, "mac-setup.json")[1])
        previous = {r["description"]: r for r in old["rules"]}
    pending = {r["description"]: r for r in desired}
    managed = pending.keys() | previous.keys()
    merged = []
    seen = set()
    for rule in rules:
        name = rule.get("description")
        if name not in managed:
            merged.append(rule)
            continue
        if name in seen or rule not in (pending.get(name), previous.get(name)):
            raise ValueError(f"Karabinerの同名ルールが重複または変更されています {name}")
        seen.add(name)
        if name in pending:
            merged.append(pending.pop(name))
    return merged + list(pending.values())


def karabiner(home, keyboard=None, *, set_jis=False, preview=True):
    """Merge only nonconflicting settings into the selected profile."""
    meta, data = snap.capture(home, "karabiner.json")
    if meta != snap.MISSING and meta["kind"] != "file":
        raise ValueError("karabiner.jsonが通常ファイルではありません")
    config = json.loads(data) if data is not None else {}
    merged = json.loads(json.dumps(config))
    if not isinstance(merged, dict) or not isinstance(merged.get("profiles", []), list):
        raise ValueError("karabiner.json のプロファイル形式を確認してください")
    if not merged.get("profiles"):
        merged["profiles"] = [{"name": "Default profile", "selected": True}]
    profile = selected_profile(merged)
    ours, asset = keyboard or keyboard_config()
    virtual = profile.setdefault("virtual_hid_keyboard", {})
    if virtual.get("keyboard_type_v2") != "jis":
        warning = "選択中のプロファイル全体をJISに変更します。適用には --keyboard --set-jis が必要です"
        if not preview and not set_jis:
            raise ValueError(warning)
        if preview:
            print(warning)
    virtual.update(ours["virtual_hid_keyboard"])
    devices = profile.setdefault("devices", [])
    for device in ours["devices"]:
        matches = [d for d in devices if d.get("identifiers") == device["identifiers"]]
        if not matches:
            devices.append(device)
            continue
        if len(matches) > 1:
            raise ValueError("Karabinerの同一機器の設定が重複しています")
        old = matches[0]
        for key, value in device.items():
            if key in old and old[key] != value:
                raise ValueError(f"Karabinerの既存デバイス設定と競合しています {key}")
            old[key] = value
    mods = profile.setdefault("complex_modifications", {})
    mods["rules"] = merge_rules(home, mods.get("rules", []), asset["rules"])
    if merged == config:
        return None
    return json.dumps(merged, ensure_ascii=False, indent=4).encode() + b"\n"


def enabled(config):
    """Return rule descriptions that are missing or outdated in the selected Karabiner profile."""
    profile = next((p for p in config.get("profiles", []) if p.get("selected")), {})
    current = {r.get("description"): r for r in profile.get("complex_modifications", {}).get("rules", [])}
    problems = [rule["description"] for rule in keyboard_rules()
                if current.get(rule["description"], {}).get("manipulators") != rule["manipulators"]
                or current[rule["description"]].get("enabled") is False]
    if profile.get("virtual_hid_keyboard", {}).get("keyboard_type_v2") != "jis":
        problems.append("仮想キーボードの種類がJISではありません")
    return problems


def deploy(home, changes, stamp):
    _, saved = snap.load(home, stamp)
    for key, data in changes.items():
        before = saved[key][0]
        target = home / snap.TARGETS[key]
        snap.directory(home, Path(snap.TARGETS[key]).parent, create=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=before == snap.MISSING) as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o600)
            if before == snap.MISSING:
                # Atomic create without replacing a file that appeared during installation.
                os.link(f.name, target)
            elif snap.capture(home, key)[0] != before:
                raise ValueError(f"バックアップ後に変更されました {target}")
            else:
                os.replace(f.name, target)
        snap.record_change(home, stamp, key, {"kind": "file", "mode": 0o600,
                                              "sha256": snap.digest(data)})
        print(f"{'作成' if before == snap.MISSING else '更新'} ~/{snap.TARGETS[key]}")


def apply(home, installed, needed, changes, *, expected=None):
    if not needed and not changes:
        print("変更なし")
        return
    stamp = snap.snapshot(home, changes or CONFIG, purpose="setup")
    if expected is not None and changes:
        _, saved = snap.load(home, stamp)
        for key in changes:
            if saved[key][0] != expected[key]:
                raise ValueError(f"計画中に変更されました {snap.TARGETS[key]}。再確認してください")
    folder = snap.directory(home, f"{snap.STATE}/{stamp}")
    snap.write_json(folder / "packages-before.json", installed)
    if needed:
        declarations = "".join(f'{kind} "{name}"\n' for kind, name in needed)
        try:
            brew("bundle", "install", "--no-upgrade", "--file=-", input=declarations)
        finally:
            after = inventory()
            snap.write_json(folder / "packages-after.json", after)
        if set(needed) & set(missing(home, after)):
            raise ValueError("不足パッケージがあります。設定ファイルは作成しません")
    if changes:
        for group, cask in GROUP_APPS.items():
            keys = set(GROUPS[group]) | ({"karabiner.json"} if group == "keyboard" else set())
            if set(changes) & keys and not app(home, cask):
                raise ValueError(f"{APPS[cask][0]}が見つかりません")
        deploy(home, changes, stamp)


def verify(home):
    if not app(home, "iterm2") or plan(home, "terminal"):
        raise ValueError("アプリまたは設定が不足しています")
    # Use an isolated history and an independent tmux server.
    with tempfile.TemporaryDirectory(prefix="ms-") as tmp:
        env = dict(os.environ, HISTFILE="/dev/null", TERM="xterm-256color",
                   PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin")
        env.pop("TMUX", None)
        env.pop("INPUTRC", None)
        subprocess.run([BASH, "--login", "-ic", """
            [[ -n ${BASH_COMPLETION_VERSINFO[0]} ]] && declare -F __git_ps1 >/dev/null || exit 1
            alias ll gs >/dev/null || exit 1
            for cmd in ls find sed grep awk tar; do
                exe=$(type -P "$cmd")
                "$exe" --version | head -n 1 | /usr/bin/grep GNU || exit 1
            done
            printf 'Bash %s / 補完 %s\\n' "$BASH_VERSION" "${BASH_COMPLETION_VERSINFO[0]}"
            if command -v pyenv >/dev/null; then pyenv version-name && python3 --version || exit 1; fi
            for tool in git gh docker; do
                if [[ -x /opt/homebrew/bin/$tool && $(type -P "$tool") != /opt/homebrew/bin/"$tool" ]]; then
                    echo "PATHを確認してください $tool" >&2
                    exit 1
                fi
                if command -v "$tool" >/dev/null; then "$tool" --version || exit 1; fi
            done
        """], cwd=home, env=env, check=True)
        tmux = [TMUX, "-S", tmp + "/s", "-f", str(home / ".tmux.conf")]
        try:
            subprocess.run(tmux + ["new-session", "-d", "-s", "verify", "sleep 15",
                                   ";", "split-window", "-d", "sleep 15"], env=env, check=True)
            check = subprocess.check_output(tmux + ["display-message", "-p",
                                            "#{window_panes} #{default-shell} #{mouse}"],
                                            env=env, text=True).strip()
            if check not in (f"2 {BASH} on", f"2 {BASH} 1"):
                raise ValueError(f"tmuxの検証に失敗 {check}")
        finally:
            subprocess.run(tmux + ["kill-server"], env=env, stderr=subprocess.DEVNULL)
    print("検証完了  Bash / GNU / tmux / iTerm2の設定")


def verify_keyboard(home):
    if not app(home, "karabiner-elements"):
        raise ValueError("Karabiner-Elementsが見つかりません")
    pending = plan(home, "keyboard")
    if pending:
        raise ValueError("未反映の設定があります（./setup.sh --keyboard） "
                         + ", ".join(snap.TARGETS[k] for k in pending))
    rules = home / snap.TARGETS["mac-setup.json"]
    cli = next((path for path in KARABINER_CLI if os.access(path, os.X_OK)), None)
    if not cli:
        raise ValueError("karabiner_cliが見つかりません")
    subprocess.run([cli, "--lint-complex-modifications", rules], check=True)
    path = home / ".config/karabiner/karabiner.json"
    problems = enabled(json.loads(path.read_bytes())) if path.is_file() else ["karabiner.jsonがありません"]
    if problems:
        print("未設定  Karabinerの設定画面で次を確認してください（READMEの「キーボード」）")
        for item in problems:
            print("  - " + item)
        raise ValueError("キーボードの設定が完了していません")
    print("検証完了  Karabiner-Elementsのルールとデバイス設定")


def verify_editor(home):
    if not os.access(BASH, os.X_OK):
        raise ValueError(f"VS Codeの統合ターミナルに必要なBashが見つかりません {BASH}")
    if not app(home, "visual-studio-code") or plan(home, "editor"):
        raise ValueError("VS Codeまたは設定ファイルが不足しています")
    print("検証完了  VS Codeのキー割り当てとターミナル設定")


def verify_group(home, group):
    if group == "terminal":
        if missing(home, inventory(), "terminal"):
            raise ValueError("必要なパッケージが不足しています")
        verify(home)
    elif group == "keyboard":
        verify_keyboard(home)
    elif group == "editor":
        verify_editor(home)


def main():
    parser = argparse.ArgumentParser(prog="./setup.sh", allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check", action="store_true", help="環境と不足項目を確認（既定）")
    actions.add_argument("--terminal", action="store_true", help="ターミナル環境を構築")
    actions.add_argument("--keyboard", action="store_true", help="Karabinerとキー変換ルールを導入")
    actions.add_argument("--editor", action="store_true", help="VS Codeのキー割り当てとターミナル設定")
    actions.add_argument("--packages-only", action="store_true", help="全段階のパッケージのみ導入")
    parser.add_argument("--verify", action="store_true", help="検証のみ。--terminal / --keyboard / --editor で対象を限定")
    parser.add_argument("--set-jis", action="store_true", help="--keyboard で選択中のプロファイル全体をJISに変更")
    parser.add_argument("--dry-run", action="store_true", help="変更予定だけ表示")
    args = parser.parse_args()
    if args.verify and (args.packages_only or args.dry_run or args.set_jis or args.check):
        parser.error("--verify と併用できるのは --terminal / --keyboard / --editor のいずれかです")
    if args.set_jis and not args.keyboard:
        parser.error("--set-jis は --keyboard と併用してください")
    home = Path.home().resolve(strict=True)
    if os.getuid() == 0 or home == Path("/") or platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("Apple SiliconのMacで通常ユーザーとして実行してください")
    group = next((g for g in GROUPS if getattr(args, g)), None)
    validate(group)
    if args.verify:
        if group:
            verify_group(home, group)
        else:
            verify_group(home, "terminal")
            if app(home, "karabiner-elements"):
                verify_keyboard(home)
            else:
                print("未構築  キーボード（./setup.sh --keyboard）")
            if not plan(home, "editor"):
                verify_editor(home)
            else:
                print("未構築  VS Code（./setup.sh --editor）")
        return
    # Detect changes between planning and the snapshot, including edits made while brew runs.
    expected = {}
    if group and not args.dry_run:
        keys = list(GROUPS[group])
        if group == "keyboard":
            keys.append("karabiner.json")
        expected = {key: snap.capture(home, key)[0] for key in keys}
    changes = {} if args.packages_only else plan(
        home, group, set_jis=args.set_jis, preview=args.dry_run or not group)
    installed = inventory()
    needed = missing(home, installed, group)
    print(f"macOS {platform.mac_ver()[0]} / {BREW}")
    if group in (None, "keyboard") and not args.packages_only:
        for device in keyboard_config()[0]["devices"]:
            ids = device["identifiers"]
            role = "キーボード" if ids.get("is_keyboard") else "マウス"
            print(f"{role}  VID {ids['vendor_id']} / PID {ids['product_id']}")
    print("導入予定", ", ".join(name for _, name in needed) or "なし")
    new = [k for k in changes if snap.capture(home, k)[0] == snap.MISSING]
    print("作成予定", ", ".join(snap.TARGETS[k] for k in new) or "なし")
    print("更新予定", ", ".join(snap.TARGETS[k] for k in changes if k not in new) or "なし", flush=True)
    if args.dry_run:
        return
    if args.editor and not os.access(BASH, os.X_OK):
        raise ValueError(f"先に ./setup.sh --terminal または brew install bash を実行してください {BASH}")
    if group or args.packages_only:
        apply(home, installed, needed, changes, expected=expected)
    if group:
        verify_group(home, group)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, KeyError, IndexError) as error:
        sys.exit(f"エラー  {error}")
