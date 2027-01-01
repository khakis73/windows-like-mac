# windows-like-mac

Macで外付けJISキーボードとマウスをWindows風に、ターミナルをUbuntu風に設定します。

| 場面 | できること |
| --- | --- |
| ブラウザ | `Ctrl+C` / `Ctrl+V` でコピー・貼り付け、`Ctrl+T` で新しいタブを開く |
| VS Code | エディタでは `Ctrl+C` でコピー。統合ターミナルでは同じキーで実行中の処理を中断 |
| 日本語入力 | 外付けキーボードの `半角/全角` キーで日本語入力を切り替える |
| スクロール | トラックパッドのスクロール方向を変えずに、マウスの縦ホイールだけを反転する |
| iTerm2 | macOSのログインシェルを変えずに、BashとGNU版の `ls`、`sed`、`grep` を使う |

## セットアップ

Apple Silicon搭載Mac、Homebrew（`/opt/homebrew`）、Xcode Command Line Tools（Python 3.9以上）が必要です。

```bash
git clone https://github.com/khakis73/windows-like-mac.git
cd windows-like-mac
./setup.sh --check
```

機能ごとに導入できます。変更予定だけを見るには `--dry-run` を付けます。

| コマンド | 設定内容 |
| --- | --- |
| `./setup.sh --keyboard` | 外付けキーボードとマウス（[機器IDの確認](#キーボードとマウス)） |
| `./setup.sh --terminal` | iTerm2、Bash、GNUコマンド、tmux |
| `./setup.sh --editor` | [VS Codeのキー割り当て](config/vscode/keybindings.json)と統合ターミナル（要VS Code・Homebrew版Bash） |

iTerm2では「Profiles」から「Ubuntu Bash」を選びます。VS Codeのキー割り当ては内蔵キーボードにも適用されます。

## キーボードとマウス

[Karabiner-Elements](config/karabiner) が未導入なら、先に `brew install --cask karabiner-elements` を実行します。

Karabiner-EventViewerの「Devices」で機器IDを確認してください。下の既定値（LogitechのUSBレシーバー）と異なる場合は、`config/karabiner/devices.local.json` に両方のIDを記入します。

```json
{
  "keyboard": { "vendor_id": 1133, "product_id": 50504 },
  "mouse":    { "vendor_id": 1133, "product_id": 50504 }
}
```

`./setup.sh --keyboard --dry-run` で対象を確認します。JISへの変更を求められた場合は `./setup.sh --keyboard --set-jis` で適用できます。**選択中のプロファイル全体がJIS配列になります。**

初回はKarabinerの案内に従ってドライバ機能拡張と入力監視を許可します。

## 設定を戻す

セットアップ時に変更前の設定を自動でバックアップします。既存の設定と競合した場合は処理を中止します。

```bash
./restore.sh --list              # バックアップ一覧
./restore.sh --latest --dry-run  # 最新のバックアップで復元対象を確認
```

対象アプリを終了し、プレビューに表示された `--confirm` 付きのコマンドを実行してください。インストールしたアプリやパッケージ、macOSの権限設定はそのまま残ります。

[MIT License](LICENSE)
