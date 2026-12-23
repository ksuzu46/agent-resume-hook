# agent-resume-hook

[English](README.md)

Claude Code と Codex のセッションの再開方法を端末に伝える hook コマンド

- [OSC 7577 Program Resume Protocol](https://www.superlogical.com/rex/docs/build/program-resume) に対応した端末は、再起動やクラッシュの後、素のシェルを残す代わりに `claude --resume <id>` / `codex resume <id>` をセッションのフォルダで実行できる
- 今のところ、どちらのエージェントも自分ではこれを端末に伝えないため、この hook が代わりに伝える

## 必要なもの

- OSC 7577 を実装し、`OSC7577_TOKEN` を設定する端末
  - herdr-core (`hc`) 0.1.23 で確認済みで、kept terminals (`hc run --keep`、Herdr デスクトップアプリの pane も該当) がプログラムを再開する
- Python 3.9 以降 (ほかのパッケージは不要)
- Linux または macOS (`ps` が必要、WSL は可、ネイティブの Windows は非対応)

## インストール

```sh
uv tool install git+https://github.com/ksuzu46/agent-resume-hook
# または
pipx install git+https://github.com/ksuzu46/agent-resume-hook
```

エージェントの `PATH` から `agent-resume-hook` が見つかる必要がある (hook はエージェントを起動したときの環境で動き、`uv tool` と `pipx` は `~/.local/bin` にインストールする)

`agent_resume_hook.py` を `PATH` の通ったフォルダに `agent-resume-hook` という名前でコピーし、実行権限を付けてもよい

## 設定

### Claude Code

`~/.claude/settings.json` に追加する

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook claude" }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook claude" }] }]
  }
}
```

### Codex

`~/.codex/hooks.json` に追加する

- 使っている版の Codex で hook が有効になっている必要がある
- 新しい hook や変更した hook があると、Codex は起動時に確認画面を出す (信頼するまで hook は動かない)

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook codex" }] }]
  }
}
```

## 仕組み

- 標準入力からイベントの JSON を読み、`ps` でエージェントのプロセスとその tty を探す
- セッションの開始時に、`claude --resume <session id>` / `codex resume <session id>` とセッションのフォルダを端末に登録する (記録の持ち主はエージェントの pid)
- 意図した終了 (Claude Code の `prompt_input_exit` / `logout`) では記録を消す
- エージェントのプロセスが終了したときは、端末側でも記録を消す
- 再起動やクラッシュでは記録が残り、端末が復帰したときにコマンドを実行する
- 再開したセッションでもセッション開始の hook が動くため、自動で登録し直され、次に端末が失われたときも再開できる

## 動作の注意点

- hook を追加した時点で動いているセッションは、次のセッション開始イベント (新規セッション、`/clear`、compaction、resume) で登録される
- 起動時のフラグは復元されない
  - 付けたい場合は hook のコマンドに書く (`agent-resume-hook claude --model opus` なら `claude --resume <id> --model opus` を登録する)
  - 書いた引数は、すべての再開コマンドの末尾に付く
- 再開コマンドは端末が直接実行するため、`claude` / `codex` という名前のシェルの alias や関数は効かない
- 最初のメッセージを送っていないセッションには再開するものが無い (Claude Code が `No conversation found with session ID` と表示し、端末はセッションのフォルダでシェルを残す)
- コマンドがプロトコル上無効なとき、または長すぎるとき (上限 2048 バイト) は、登録の代わりに記録を消す
- `OSC7577_TOKEN` が無ければ何もしない
- エラーのときも何も出力せず終了コード 0 で終わるため、エージェントを止めない

## トラブルシューティング

ログに何も出ない場合は hook が動いていないため、`agent-resume-hook` がエージェントの `PATH` にあるか、hook が有効か (Codex では確認して信頼済みか、`/hooks` で見られる) を確かめる

エージェントを起動する環境で `AGENT_RESUME_HOOK_LOG=/tmp/agent-resume-hook.log` を設定すると、実行ごとに `action` を含む 1 行が追記される

| action | 意味 |
| --- | --- |
| `report` | 再開コマンドを端末に送った |
| `clear` | 記録を消した (登録を組み立てられなかった場合は `note` に理由が出る) |
| `skip:<reason>` | 何も送らなかった (例: `skip:agent process not found`) |
| `unsupported` | `OSC7577_TOKEN` が無い、または不正 |
| `error:<type>` | コマンドラインの誤り (`error:usage`)、または想定外のエラー |

- `report` は書き込みができたことを示すもので、端末が受け付けたことまでは示さない
- herdr-core では、登録された記録を `~/.local/state/herdr-core/default/terminals.json` の `resume.words` で確認できる

## セキュリティ

- トークンは出力にもログにも出ない
- 端末の環境変数を読めるプロセスは、誰でも再開コマンドを登録できる
- これはプロトコルの信頼モデル (同じユーザーのプロセスを信頼する) によるもので、このツールが加えたものではない

## 状況

- Linux (WSL2)、herdr-core 0.1.23、Claude Code 2.1.356: セッション開始時の登録、`/exit` での消去、端末が失われた後の同じ会話の再開を確認済み
- Codex 0.172: hook の入力スキーマに合わせて実装し、代わりのプロセスで確認済み (`codex resume <id>` の記録を herdr-core が受け付ける)、実際の Codex セッションでは未確認
- macOS: 単体テストのみ

エージェントが OSC 7577 に標準で対応すれば、このツールは不要になる (Claude Code への要望: [anthropics/claude-code#112408](https://github.com/anthropics/claude-code/issues/112408))

Herdr、Anthropic、OpenAI とは提携していない

## 関連

- [OSC 7577 Program Resume Protocol](https://www.superlogical.com/rex/docs/build/program-resume)
- [ysskrishna/osc7577](https://github.com/ysskrishna/osc7577): このプロトコルの Python ライブラリと CLI (Claude Code 用の hook も含む)

## ライセンス

[MIT](LICENSE)
