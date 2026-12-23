#!/usr/bin/env python3
"""Report how to resume a Claude Code or Codex session to the terminal (OSC 7577).

Protocol: https://www.superlogical.com/rex/docs/build/program-resume
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

__version__ = "0.1.0"

TOKEN_ENV = "OSC7577_TOKEN"
LOG_ENV = "AGENT_RESUME_HOOK_LOG"

RESUME_COMMANDS = {
    "claude": ["claude", "--resume"],
    "codex": ["codex", "resume"],
}
CLEAR_REASONS = ("logout", "prompt_input_exit")
JS_RUNTIMES = {"node", "bun", "deno"}
NO_TTY = {"", "?", "??", "-"}

MAX_ARGV = 64
MAX_SEQUENCE_BYTES = 2048
MAX_LEVELS = 10

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{22,64}")
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def build_body(pid, now, argv=None, cwd=None):
    """Return the signed part of the sequence: a report, or a clear when argv is None.

    Raises ValueError when the report would not be valid.
    """
    head = "pid=%d:time=%d" % (pid, now)
    if argv is None:
        return head + ":clear=1"
    if not 1 <= len(argv) <= MAX_ARGV:
        raise ValueError("argv must have 1 to %d elements" % MAX_ARGV)
    program = argv[0]
    if not program or program.startswith("-") or ("/" in program and not program.startswith("/")):
        raise ValueError("argv[0] must be a bare command name or an absolute path")
    if cwd is not None and not cwd.startswith("/"):
        raise ValueError("cwd must be an absolute path")
    if any(CONTROL_RE.search(value) for value in [*argv, cwd or ""]):
        raise ValueError("control character in argv or cwd")
    body = head + ":argv=" + ",".join(_b64(arg) for arg in argv)
    if cwd is not None:
        body += ":cwd=" + _b64(cwd)
    return body


def compute_mac(body, token):
    # The protocol defines a plain SHA-256 of "body:token", not an HMAC.
    return hashlib.sha256((body + ":" + token).encode("utf-8")).hexdigest()


def encode(body, token):
    """Return the full escape sequence. Raises ValueError when it is too long."""
    sequence = "\x1b]7577;" + body + ":mac=" + compute_mac(body, token) + "\x1b\\"
    if len(sequence.encode("utf-8")) > MAX_SEQUENCE_BYTES:
        raise ValueError("sequence is longer than %d bytes" % MAX_SEQUENCE_BYTES)
    return sequence


def encode_report(pid, now, argv, cwd, token):
    """Return (sequence, error).

    An invalid report becomes a clear, so that an older record is not resumed in its place.
    """
    try:
        return encode(build_body(pid, now, argv, cwd), token), None
    except UnicodeEncodeError:
        return encode(build_body(pid, now), token), "argv or cwd is not valid Unicode"
    except ValueError as error:
        return encode(build_body(pid, now), token), str(error)


def read_process(pid):
    """Return (ppid, tty, comm, args) for pid, or None when it cannot be read."""
    env = {key: value for key, value in os.environ.items() if key != TOKEN_ENV}

    def ps(*options):
        result = subprocess.run(
            ["ps", *options, "-p", str(pid)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=True,
        )
        return result.stdout.decode("utf-8", "replace").strip()

    try:
        fields = ps("-o", "ppid=", "-o", "tty=", "-o", "comm=").split(None, 2)
        args = ps("-o", "args=")
        return int(fields[0]), fields[1], fields[2] if len(fields) > 2 else "", args
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _is_agent(agent, comm, args):
    # Only the first two words count: the hook's own "sh -c 'agent-resume-hook claude'"
    # parent also has the agent name in its arguments, but exits right after the hook.
    words = args.split(None, 2)
    program = os.path.basename(words[0]) if words else ""
    if agent in (os.path.basename(comm), program):
        return True
    return program in JS_RUNTIMES and len(words) > 1 and agent in words[1]


def find_agent(agent, start_pid, ps=None):
    """Walk up from start_pid and return (pid, tty) of the nearest agent process, or None."""
    ps = ps or read_process
    pid = start_pid
    for _ in range(MAX_LEVELS):
        if pid <= 1:
            return None
        process = ps(pid)
        if process is None:
            return None
        ppid, tty, comm, args = process
        if _is_agent(agent, comm, args):
            return pid, tty
        pid = ppid
    return None


def tty_path(tty):
    return "/dev/tty" if tty in NO_TTY else "/dev/" + tty


def write_tty(path, sequence):
    fd = os.open(path, os.O_WRONLY | os.O_NOCTTY)
    try:
        os.write(fd, sequence.encode("utf-8"))
    finally:
        os.close(fd)


def handle(agent, event, extra, env=None, start_pid=None, ps=None, write=None, now=None, info=None):
    """Process one hook event and return the action taken.

    Details for the debug log (pid, tty, argv, note) are stored in info when it is given.
    """
    env = os.environ if env is None else env
    info = {} if info is None else info

    if agent not in RESUME_COMMANDS:
        return "skip:unknown agent"
    if not isinstance(event, dict):
        return "skip:input is not a JSON object"
    token = env.get(TOKEN_ENV, "")
    if not TOKEN_RE.fullmatch(token):
        return "unsupported"

    name = event.get("hook_event_name")
    if name == "SessionEnd":
        # Other reasons include being killed, which must leave the record in place.
        if event.get("reason") not in CLEAR_REASONS:
            return "skip:session end reason"
    elif name != "SessionStart":
        return "skip:event"
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        return "skip:invalid session id"

    # The terminal drops a record when its owner exits, so the owner has to be the agent.
    found = find_agent(agent, os.getppid() if start_pid is None else start_pid, ps)
    if found is None:
        return "skip:agent process not found"
    pid, path = found[0], tty_path(found[1])
    info.update(pid=pid, tty=path)
    now = int(time.time()) if now is None else now

    if name == "SessionEnd":
        action, sequence = "clear", encode(build_body(pid, now), token)
    else:
        argv = [*RESUME_COMMANDS[agent], session_id, *extra]
        cwd = event.get("cwd")
        if not isinstance(cwd, str) or not cwd.startswith("/"):
            cwd = None
        sequence, error = encode_report(pid, now, argv, cwd, token)
        action = "clear" if error else "report"
        info.update({"note": error} if error else {"argv": argv})

    try:
        (write or write_tty)(path, sequence)
    except OSError:
        return "skip:cannot write to tty"
    return action


def write_log(agent, event, action, info):
    path = os.environ.get(LOG_ENV)
    if not path:
        return
    try:
        fields = {
            "agent": agent,
            "event": event.get("hook_event_name") if isinstance(event, dict) else None,
            "action": action,
            **info,
        }
        line = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        line += "".join(" %s=%s" % (key, json.dumps(value)) for key, value in fields.items())
        token = os.environ.get(TOKEN_ENV)
        if token:
            line = line.replace(token, "[redacted]")
        with open(path, "a", encoding="utf-8") as log:
            log.write(line + "\n")
    except Exception:
        pass


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="agent-resume-hook",
        usage="%(prog)s [--version] [--help] <claude|codex> [extra args...]",
        description="Session hook for Claude Code and Codex. Reads the hook event from stdin and "
        "tells the terminal how to resume the session (OSC 7577).",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    # No choices= here: argparse would exit with 2, which agents treat as a blocking error.
    parser.add_argument("agent", help="the agent that runs the hook: claude or codex")
    parser.add_argument(
        "extra", nargs=argparse.REMAINDER, help="arguments appended to the resume command"
    )
    options = parser.parse_args(argv)
    extra = options.extra[1:] if options.extra[:1] == ["--"] else options.extra
    return options.agent, extra


def _stdin_is_terminal():
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):  # stdin is None or closed
        return False


def main(argv=None):
    agent, event, info = None, None, {}
    try:
        agent, extra = parse_args(argv)
        if _stdin_is_terminal():
            action = "skip:no input"
            print(
                "agent-resume-hook: expects a hook event (JSON) on stdin; see --help",
                file=sys.stderr,
            )
        else:
            try:
                event = json.loads(sys.stdin.buffer.read())
            except ValueError:
                action = "skip:invalid JSON"
            else:
                action = handle(agent, event, extra, info=info)
    except SystemExit as error:
        if not error.code:
            return 0
        action = "error:usage"
    except Exception as error:
        action = "error:" + type(error).__name__
    write_log(agent, event, action, info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
