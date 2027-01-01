"""Back up only the user settings managed by mac-setup (Python 3.9+)."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SUPPORT = "Library/Application Support"
TARGETS = {
    "bashrc": ".bashrc",
    "bash_profile": ".bash_profile",
    "inputrc": ".inputrc",
    "tmux.conf": ".tmux.conf",
    "karabiner.json": ".config/karabiner/karabiner.json",
    "mac-setup.json": ".config/karabiner/assets/complex_modifications/mac-setup.json",
    "ubuntu-bash.json": f"{SUPPORT}/iTerm2/DynamicProfiles/ubuntu-bash.json",
    "settings.json": f"{SUPPORT}/Code/User/settings.json",
    "keybindings.json": f"{SUPPORT}/Code/User/keybindings.json",
}
STATE = ".local/state/mac-setup/backups"
ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}")
MISSING = {"kind": "missing"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, indent=2).encode() + b"\n"


def directory(home, relative, create=False):
    """Never follow a symlink in a parent path, including the state directory."""
    path = home
    for part in Path(relative).parts:
        path /= part
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"親が実ディレクトリではありません {path}")
        if path == home / ".local/state/mac-setup" or home / ".local/state/mac-setup" in path.parents:
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError(f"保存先の所有者またはアクセス権を確認してください {path}")
    return path


def read_plain(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"通常ファイルではありません {path}")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        return stream.read()


def capture(home, key):
    relative = Path(TARGETS[key])
    path = directory(home, relative.parent) / relative.name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return MISSING, None
    if stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(path))
        return {"kind": "link", "sha256": digest(data)}, data
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError(f"通常の本人所有ファイル以外は変更できません {path}")
    data = read_plain(path)
    return {"kind": "file", "mode": info.st_mode & 0o777, "sha256": digest(data)}, data


def write_json(path, obj):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(encode(obj))
    os.replace(stream.name, path)


def snapshot(home, keys=TARGETS, purpose="manual"):
    """Publish a snapshot only after all files have been saved successfully."""
    items = {key: capture(home, key) for key in keys}
    root = directory(home, STATE, create=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    with tempfile.TemporaryDirectory(dir=root) as temp:
        folder = Path(temp)
        entries = {}
        for key, (meta, data) in items.items():
            entries[key] = meta
            if data is not None:
                with (folder / key).open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(data)
        manifest = {"version": 1, "id": stamp, "purpose": purpose, "entries": entries}
        write_json(folder / "manifest.json", manifest)
        folder.rename(root / stamp)
    print(f"バックアップ保存 {root / stamp} （{len(entries)} 件）", flush=True)
    return stamp


def load(home, stamp):
    if not ID.fullmatch(stamp):
        raise ValueError("バックアップIDが不正です")
    folder = directory(home, f"{STATE}/{stamp}")
    manifest = json.loads(read_plain(folder / "manifest.json"))
    if (not isinstance(manifest, dict) or manifest.get("version") != 1
            or manifest.get("id") != stamp or manifest.get("purpose") not in ("manual", "setup", "undo")
            or not isinstance(manifest.get("entries"), dict) or not manifest["entries"]
            or not manifest["entries"].keys() <= TARGETS.keys()):
        raise ValueError(f"管理情報が不正です {stamp}")
    items = {}
    for key, meta in manifest["entries"].items():
        data = None
        if meta != MISSING:
            data = read_plain(folder / key)
            if not isinstance(meta, dict) or digest(data) != meta.get("sha256"):
                raise ValueError(f"バックアップの破損を検出しました {key}")
            mode = meta.get("mode")
            if meta.get("kind") == "file":
                if type(mode) is not int or not 0 <= mode <= 0o777:
                    raise ValueError(f"モードが不正です {key}")
            elif meta.get("kind") != "link" or not data or b"\0" in data:
                raise ValueError(f"ファイル種別が不正です {key}")
        items[key] = (meta, data)
    return manifest["purpose"], items


def record_change(home, stamp, key, expected):
    """Called by setup after a successful write. Never infer ownership from a path."""
    purpose, items = load(home, stamp)
    if purpose == "manual" or key not in items or capture(home, key)[0] != expected:
        raise ValueError(f"適用結果が一致しません {key}")
    folder = directory(home, f"{STATE}/{stamp}")
    write_json(folder / (key + ".applied"), expected)


def owned(home, key):
    """True if the newest write by setup or restore to key was setup's and nothing changed since."""
    root = directory(home, STATE)
    if not root.is_dir():
        return False
    current = capture(home, key)[0]
    for stamp in sorted((p.name for p in root.iterdir() if ID.fullmatch(p.name)), reverse=True):
        try:
            applied = json.loads(read_plain(root / stamp / (key + ".applied")))
        except FileNotFoundError:
            continue
        purpose, _ = load(home, stamp)
        return purpose == "setup" and applied == current
    return False


def replace(home, key, item, current):
    meta, data = item
    target = home / TARGETS[key]
    directory(home, Path(TARGETS[key]).parent, create=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        new = Path(temp) / "new"
        if meta["kind"] == "link":
            new.symlink_to(os.fsdecode(data))
        elif meta["kind"] == "file":
            new.write_bytes(data)
            new.chmod(meta["mode"])
        if capture(home, key)[0] != current:
            raise ValueError(f"処理中に変更されました {target}")
        if meta == MISSING:
            target.unlink()
        else:
            os.replace(new, target)
    if capture(home, key)[0] != meta:
        raise ValueError(f"復元結果が一致しません {target}")


def restore(home, stamp, confirm=None):
    purpose, items = load(home, stamp)
    folder = directory(home, f"{STATE}/{stamp}")
    changes = {}
    for key, (before, _) in items.items():
        current = capture(home, key)[0]
        if before == current:
            continue
        if purpose != "manual":
            try:
                applied = json.loads(read_plain(folder / (key + ".applied")))
            except FileNotFoundError:
                applied = None
            if applied != current:
                print(f"保護（適用記録なし、または適用後に変更あり） ~/{TARGETS[key]}")
                continue
        elif before == MISSING:
            print(f"保護（作成元が不明） ~/{TARGETS[key]}")
            continue
        changes[key] = (before, current)
        action = "撤去" if before == MISSING else "復元"
        print(f"{action}予定 ~/{TARGETS[key]}")
    if not changes:
        print("復元対象はありません")
        return
    token = digest(encode([stamp, changes]))[:16]
    if not confirm:
        print("プレビューのみ。内容を確認してから次のコマンドで実行してください。")
        print(f"./restore.sh --id {stamp} --confirm {token}")
        return
    if confirm != token:
        raise ValueError("確認コードが一致しません。もう一度プレビューしてください")
    undo = snapshot(home, changes, purpose="undo")
    for key, (before, current) in changes.items():
        replace(home, key, items[key], current)
        record_change(home, undo, key, before)
        print(f"反映済み ~/{TARGETS[key]}")


def main():
    home = Path.home().resolve(strict=True)
    if home == Path("/") or os.getuid() == 0:
        raise ValueError("通常ユーザーで実行してください")
    backup = sys.argv[1] == "backup"
    parser = argparse.ArgumentParser(prog="./backup.sh" if backup else "./restore.sh")
    parser.add_argument("--dry-run", action="store_true", help="ファイルを変更せず予定を表示")
    if backup:
        args = parser.parse_args(sys.argv[2:])
        if args.dry_run:
            for key, relative in TARGETS.items():
                state = capture(home, key)[0]["kind"]
                print(f"{state:8} ~/{relative}")
        else:
            snapshot(home)
        return
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="バックアップ一覧")
    group.add_argument("--latest", action="store_true", help="復元直前の退避を除く最新のバックアップ")
    group.add_argument("--id", help="バックアップID")
    parser.add_argument("--confirm", help="プレビューに表示された確認コード")
    args = parser.parse_args(sys.argv[2:])
    if args.confirm is not None and (args.dry_run or not args.id):
        parser.error("--confirm は --id と組み合わせ、--dry-run は外してください")
    if args.id:
        restore(home, args.id, args.confirm)
        return
    root = directory(home, STATE)
    stamps = sorted((p.name for p in root.iterdir() if ID.fullmatch(p.name)), reverse=True) if root.exists() else []
    for stamp in stamps:
        purpose, items = load(home, stamp)
        if args.list:
            print(f"{stamp}  {purpose:6}  {len(items)} 件")
        elif purpose != "undo":
            restore(home, stamp)
            return
    if not stamps or args.latest:
        print("該当するバックアップはありません")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(f"エラー  {error}")
