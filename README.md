# agent-resume-hook

[日本語](README.ja.md)

A hook command for Claude Code and Codex that tells the terminal how to bring the session back. After a reboot or a crash, a terminal that supports the [OSC 7577 Program Resume Protocol](https://www.superlogical.com/rex/docs/build/program-resume) can run `claude --resume <id>` or `codex resume <id>` in the session's folder instead of leaving a bare shell. Neither agent reports this to the terminal itself today, so this hook does it for them.

## Requirements

- A terminal that implements OSC 7577 and sets `OSC7577_TOKEN`. Tested with herdr-core (`hc`) 0.1.23, where kept terminals (`hc run --keep`; panes of the Herdr desktop app are kept) resume their program
- Python 3.9 or newer, no other packages
- Linux or macOS. `ps` is required. WSL works; native Windows is not supported

## Install

```sh
uv tool install git+https://github.com/ksuzu46/agent-resume-hook
# or
pipx install git+https://github.com/ksuzu46/agent-resume-hook
```

The agent must be able to find `agent-resume-hook` on its `PATH`: it runs hooks with the environment it was started from, and `uv tool` and `pipx` install to `~/.local/bin`.

Or copy `agent_resume_hook.py` to a folder on your `PATH` as `agent-resume-hook` and make it executable.

## Setup

### Claude Code

Add this to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook claude" }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook claude" }] }]
  }
}
```

### Codex

Add this to `~/.codex/hooks.json`. Hooks must be enabled in your Codex version. Codex shows a review prompt for new or changed hooks when it starts; the hook does not run until you trust it.

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "agent-resume-hook codex" }] }]
  }
}
```

## How it works

- The hook reads the event JSON from stdin, then finds the agent process and its tty with `ps`
- On session start it reports `claude --resume <session id>` or `codex resume <session id>` with the session's folder. The record is owned by the agent's pid
- On a deliberate quit (Claude Code `prompt_input_exit` or `logout`) it clears the record
- The terminal also drops the record when the agent process exits
- On a reboot or crash the record stays, and the terminal runs the command when it comes back
- A resumed session fires the session start hook again, so it re-registers itself and survives the next loss too

## Behavior notes

- Sessions that are already running when you add the hook are registered at their next session start event: a new session, `/clear`, compaction or resume
- Launch flags are not restored. To set some, add them to the hook command: `agent-resume-hook claude --model opus` registers `claude --resume <id> --model opus`. They are appended to every resume command
- The terminal executes the resume command directly, so shell aliases and functions named `claude` or `codex` do not apply
- A session that never got a first message has nothing to resume: Claude Code prints `No conversation found with session ID` and the terminal leaves a shell in the session's folder
- If the command would be invalid or too long for the protocol (2048 bytes), the hook clears the record instead
- Without `OSC7577_TOKEN` the hook does nothing. It prints nothing and exits 0 even on errors, so it does not block the agent

## Troubleshooting

If nothing is logged at all, the hook did not run: check that `agent-resume-hook` is on the agent's `PATH` and that the hook is enabled (Codex: reviewed and trusted, see `/hooks`).

Set `AGENT_RESUME_HOOK_LOG=/tmp/agent-resume-hook.log` in the environment the agent starts from. Each run appends one line with an `action`:

| action | meaning |
| --- | --- |
| `report` | the resume command was sent to the terminal |
| `clear` | the record was cleared; `note` gives the reason if a report could not be built |
| `skip:<reason>` | nothing was sent, for example `skip:agent process not found` |
| `unsupported` | `OSC7577_TOKEN` is missing or invalid |
| `error:<type>` | bad command line (`error:usage`) or an unexpected error |

`report` means the sequence was written, not that the terminal accepted it. With herdr-core, the registered record is visible under `resume.words` in `~/.local/state/herdr-core/default/terminals.json`.

## Security

The token never appears in the output or the log. Anything that can read the terminal's environment can register a resume command. That is the protocol's trust model (processes of the same user are trusted), not something this tool adds.

## Status

- Linux (WSL2), herdr-core 0.1.23, Claude Code 2.1.356: registering on session start, clearing on `/exit`, and resuming the same conversation after the terminal was lost
- Codex 0.172: built against its hook input schema and checked with a stand-in process (the record `codex resume <id>` is accepted by herdr-core); a live Codex session has not been tested yet
- macOS: unit tests only

If the agents gain native OSC 7577 support, this tool becomes unnecessary (request for Claude Code: [anthropics/claude-code#112408](https://github.com/anthropics/claude-code/issues/112408)).

Not affiliated with Herdr, Anthropic or OpenAI.

## Related

- [OSC 7577 Program Resume Protocol](https://www.superlogical.com/rex/docs/build/program-resume)
- [ysskrishna/osc7577](https://github.com/ysskrishna/osc7577): a Python library and CLI for the protocol that also ships a Claude Code hook

## License

[MIT](LICENSE)
