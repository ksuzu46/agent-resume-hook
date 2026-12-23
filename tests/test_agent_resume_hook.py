from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_resume_hook as arh  # noqa: E402

TOKEN = "abcdefghijklmnopqrstuv_-0123"
ENV = {"OSC7577_TOKEN": TOKEN}
NOW = 1700000000

HOOK_SH = (200, "pts/12", "sh", "sh -c agent-resume-hook claude")
CLAUDE_TREE = {
    300: HOOK_SH,
    200: (100, "pts/12", "claude", "claude --model opus"),
    100: (1, "pts/12", "zsh", "-zsh"),
}
CODEX_TREE = {
    300: (200, "?", "sh", "sh -c agent-resume-hook codex"),
    200: (100, "pts/3", "codex", "/usr/local/bin/codex"),
    100: (1, "pts/3", "bash", "bash"),
}


def b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def parse(sequence):
    """Check the framing and the mac, and return the fields in order."""
    prefix, suffix = "\x1b]7577;", "\x1b\\"
    assert sequence.startswith(prefix) and sequence.endswith(suffix), repr(sequence)
    body, mac = sequence[len(prefix) : -len(suffix)].rsplit(":mac=", 1)
    assert mac == hashlib.sha256((body + ":" + TOKEN).encode()).hexdigest()
    return [tuple(pair.split("=", 1)) for pair in body.split(":")]


def decode_argv(value):
    return [base64.b64decode(item).decode("utf-8") for item in value.split(",")]


class EncodingTest(unittest.TestCase):
    def test_mac_is_plain_sha256_of_body_and_token(self):
        body = "pid=1:time=2:clear=1"
        expected = hashlib.sha256(b"pid=1:time=2:clear=1:" + TOKEN.encode()).hexdigest()
        self.assertEqual(arh.compute_mac(body, TOKEN), expected)
        self.assertRegex(expected, r"\A[0-9a-f]{64}\Z")

    def test_exact_report_sequence(self):
        body = "pid=42:time=%d:argv=%s,%s,%s:cwd=%s" % (
            NOW, b64("claude"), b64("--resume"), b64("abc"), b64("/tmp"),
        )
        mac = hashlib.sha256((body + ":" + TOKEN).encode()).hexdigest()
        built = arh.build_body(42, NOW, ["claude", "--resume", "abc"], "/tmp")
        self.assertEqual(built, body)
        self.assertEqual(arh.encode(built, TOKEN), "\x1b]7577;" + body + ":mac=" + mac + "\x1b\\")

    def test_exact_clear_body(self):
        self.assertEqual(arh.build_body(42, NOW), "pid=42:time=%d:clear=1" % NOW)

    def test_base64_round_trip_non_ascii(self):
        fields = dict(parse(arh.encode(
            arh.build_body(1, NOW, ["/opt/ツール", "a,b:c=d"], "/home/me/ドキュメント"), TOKEN)))
        self.assertEqual(decode_argv(fields["argv"]), ["/opt/ツール", "a,b:c=d"])
        self.assertEqual(base64.b64decode(fields["cwd"]).decode("utf-8"), "/home/me/ドキュメント")

    def test_cwd_is_optional(self):
        self.assertNotIn("cwd", arh.build_body(1, NOW, ["claude"]))


class ValidationTest(unittest.TestCase):
    def assert_clear(self, argv, cwd="/tmp"):
        sequence, error = arh.encode_report(7, NOW, argv, cwd, TOKEN)
        self.assertEqual(parse(sequence), [("pid", "7"), ("time", str(NOW)), ("clear", "1")])
        self.assertTrue(error)

    def test_invalid_reports_become_clear(self):
        cases = {
            "empty argv": ([], "/tmp"),
            "empty argv0": ([""], "/tmp"),
            "relative argv0": (["bin/claude"], "/tmp"),
            "dot relative argv0": (["./claude"], "/tmp"),
            "option argv0": (["-claude"], "/tmp"),
            "relative cwd": (["claude"], "tmp"),
            "C0 in argv": (["claude", "a\nb"], "/tmp"),
            "DEL in argv": (["claude", "a\x7f"], "/tmp"),
            "C1 in argv": (["claude", "a\x9c"], "/tmp"),
            "control in cwd": (["claude"], "/tmp/\x1b"),
            "too many": (["claude"] * 65, "/tmp"),
            "too long": (["claude", "x" * 2048], "/tmp"),
            "lone surrogate": (["claude"], "/tmp/\ud800"),
        }
        for name, (argv, cwd) in cases.items():
            with self.subTest(name):
                self.assert_clear(argv, cwd)

    def test_limits_are_inclusive(self):
        _, error = arh.encode_report(7, NOW, ["c"] * 64, "/", TOKEN)
        self.assertIsNone(error)
        padding = 2048 - len(arh.encode("", TOKEN))
        self.assertEqual(len(arh.encode("x" * padding, TOKEN)), 2048)
        with self.assertRaises(ValueError):
            arh.encode("x" * (padding + 1), TOKEN)


class FindAgentTest(unittest.TestCase):
    def test_skips_the_hook_shell(self):
        self.assertEqual(arh.find_agent("claude", 300, CLAUDE_TREE.get), (200, "pts/12"))
        self.assertIsNone(arh.find_agent("claude", 300, {300: (1, *HOOK_SH[1:])}.get))

    def test_node_installed_cli(self):
        cli = "node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js --resume x"
        for comm in ("node", "MainThread"):
            tree = {300: HOOK_SH, 200: (1, "ttys003", comm, cli)}
            self.assertEqual(arh.find_agent("claude", 300, tree.get), (200, "ttys003"))

    def test_node_with_agent_only_in_later_arguments(self):
        tree = {200: (1, "pts/1", "node", "node /srv/app.js claude")}
        self.assertIsNone(arh.find_agent("claude", 200, tree.get))

    def test_matches_path_in_comm_or_argv0(self):
        for comm, args in (("/opt/bin/claude", ""), ("2.1.0", "/opt/bin/claude -c")):
            tree = {200: (1, "pts/1", comm, args)}
            self.assertEqual(arh.find_agent("claude", 200, tree.get), (200, "pts/1"))

    def test_nearest_match_wins(self):
        tree = {
            3: (2, "pts/2", "claude", "claude"),
            2: (1, "pts/1", "claude", "claude"),
        }
        self.assertEqual(arh.find_agent("claude", 3, tree.get), (3, "pts/2"))

    def test_gives_up_after_ten_levels(self):
        tree = {pid: (pid - 1, "?", "sh", "sh") for pid in range(3, 20)}
        tree[9] = (8, "pts/1", "claude", "claude")
        self.assertEqual(arh.find_agent("claude", 18, tree.get), (9, "pts/1"))
        self.assertIsNone(arh.find_agent("claude", 19, tree.get))

    def test_tty_path(self):
        self.assertEqual(arh.tty_path("pts/12"), "/dev/pts/12")
        self.assertEqual(arh.tty_path("ttys003"), "/dev/ttys003")
        for tty in ("?", "??", "-", ""):
            self.assertEqual(arh.tty_path(tty), "/dev/tty")

    @unittest.skipUnless(shutil.which("ps"), "ps is not installed")
    def test_read_process_with_the_real_ps(self):
        ppid, tty, comm, args = arh.read_process(os.getpid())
        self.assertEqual(ppid, os.getppid())
        self.assertTrue(tty)
        self.assertTrue(comm)
        self.assertIn("unittest", args)

    def test_ps_never_receives_the_token(self):
        result = mock.Mock(stdout=b"1 pts/1 claude\n")
        with mock.patch.dict(os.environ, ENV), \
                mock.patch.object(arh.subprocess, "run", return_value=result) as run:
            arh.read_process(5)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertNotIn("OSC7577_TOKEN", call[1]["env"])

    def test_ps_failure(self):
        for error in (OSError(), subprocess.TimeoutExpired("ps", 2)):
            with mock.patch.object(arh.subprocess, "run", side_effect=error):
                self.assertIsNone(arh.read_process(5))


class HandleTest(unittest.TestCase):
    def run_hook(self, agent, event, extra=(), env=ENV, tree=None):
        tree = tree or (CODEX_TREE if agent == "codex" else CLAUDE_TREE)
        self.written, self.info = [], {}
        return arh.handle(
            agent, event, list(extra), env=env, start_pid=300, ps=tree.get,
            write=lambda path, data: self.written.append((path, data)), now=NOW, info=self.info,
        )

    def start(self, **fields):
        return {"hook_event_name": "SessionStart", "session_id": "abc-123", "cwd": "/work", **fields}

    def end(self, **fields):
        return {"hook_event_name": "SessionEnd", "session_id": "abc-123", "cwd": "/work", **fields}

    def test_claude_start_reports_for_every_source(self):
        for source in ("startup", "resume", "clear", "compact", "fork"):
            with self.subTest(source):
                self.assertEqual(self.run_hook("claude", self.start(source=source)), "report")
                [(path, sequence)] = self.written
                self.assertEqual(path, "/dev/pts/12")
                fields = parse(sequence)
                self.assertEqual([key for key, _ in fields], ["pid", "time", "argv", "cwd"])
                fields = dict(fields)
                self.assertEqual(fields["pid"], "200")
                self.assertEqual(fields["time"], str(NOW))
                self.assertEqual(decode_argv(fields["argv"]), ["claude", "--resume", "abc-123"])
                self.assertEqual(base64.b64decode(fields["cwd"]), b"/work")

    def test_codex_start(self):
        self.assertEqual(self.run_hook("codex", self.start(source="startup")), "report")
        [(path, sequence)] = self.written
        self.assertEqual(path, "/dev/pts/3")
        self.assertEqual(
            decode_argv(dict(parse(sequence))["argv"]), ["codex", "resume", "abc-123"])

    def test_extra_arguments_are_appended(self):
        self.run_hook("claude", self.start(), ["--model", "opus"])
        self.assertEqual(
            decode_argv(dict(parse(self.written[0][1]))["argv"]),
            ["claude", "--resume", "abc-123", "--model", "opus"])

    def test_unusable_cwd_is_omitted(self):
        for cwd in ("relative", "", None, 3):
            self.assertEqual(self.run_hook("claude", self.start(cwd=cwd)), "report")
            self.assertNotIn("cwd", dict(parse(self.written[0][1])))

    def test_invalid_report_clears_and_notes_why(self):
        self.assertEqual(self.run_hook("claude", self.start(), ["x" * 2048]), "clear")
        self.assertEqual(dict(parse(self.written[0][1]))["clear"], "1")
        self.assertIn("2048", self.info["note"])

    def test_deliberate_end_clears(self):
        for reason in ("prompt_input_exit", "logout"):
            self.assertEqual(self.run_hook("claude", self.end(reason=reason)), "clear")
            self.assertEqual(
                parse(self.written[0][1]), [("pid", "200"), ("time", str(NOW)), ("clear", "1")])

    def assert_nothing(self, action, *args, **kwargs):
        self.assertRegex(self.run_hook(*args, **kwargs), action)
        self.assertEqual(self.written, [])

    def test_other_end_reasons_are_skipped(self):
        for event in (self.end(), *(self.end(reason=r) for r in ("other", "clear", "resume", "new", []))):
            with self.subTest(event):
                self.assert_nothing("^skip:", "claude", event)
        self.assert_nothing("^skip:", "codex", self.end(reason="other"))

    def test_invalid_session_ids_are_skipped(self):
        for session_id in (None, "", 5, "-abc", "a b", "a/b", "abc\n", "a" * 129):
            with self.subTest(session_id):
                self.assert_nothing("^skip:invalid", "claude", self.start(session_id=session_id))

    def test_missing_or_invalid_token(self):
        for env in ({}, {"OSC7577_TOKEN": ""}, {"OSC7577_TOKEN": "a" * 21},
                    {"OSC7577_TOKEN": "a" * 65}, {"OSC7577_TOKEN": "a" * 30 + "!"},
                    {"OSC7577_TOKEN": TOKEN + "\n"}):
            with self.subTest(env):
                self.assert_nothing("^unsupported$", "claude", self.start(), env=env)

    def test_other_inputs_are_skipped(self):
        self.assert_nothing("^skip:", "claude", self.start(hook_event_name="Stop"))
        self.assert_nothing("^skip:", "claude", {})
        self.assert_nothing("^skip:", "claude", ["SessionStart"])
        self.assert_nothing("^skip:unknown agent$", "gemini", self.start())

    def test_agent_not_found(self):
        self.assert_nothing(
            "^skip:agent process not found$", "claude", self.start(),
            tree={300: (1, "pts/1", "zsh", "-zsh")})

    def test_unwritable_tty(self):
        action = arh.handle(
            "claude", self.start(), [], env=ENV, start_pid=300, ps=CLAUDE_TREE.get,
            write=mock.Mock(side_effect=OSError))
        self.assertEqual(action, "skip:cannot write to tty")


class MainTest(unittest.TestCase):
    START = {"hook_event_name": "SessionStart", "session_id": "abc", "cwd": "/tmp"}

    def run_main(self, argv, stdin):
        """Run main() against a faked process table; return (exit code, stdout, writes, log)."""
        if not isinstance(stdin, bytes):
            stdin = json.dumps(stdin).encode()
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder, "hook.log")
            with mock.patch.dict(os.environ, {**ENV, "AGENT_RESUME_HOOK_LOG": str(log)}), \
                    mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin))), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as stdout, \
                    mock.patch.object(sys, "stderr", io.StringIO()), \
                    mock.patch.object(arh.os, "getppid", return_value=300), \
                    mock.patch.object(arh, "read_process", CLAUDE_TREE.get), \
                    mock.patch.object(arh, "write_tty") as write:
                code = arh.main(argv)
            text = log.read_text(encoding="utf-8") if log.exists() else ""
        return code, stdout.getvalue(), [call[0] for call in write.call_args_list], text

    def test_report(self):
        code, stdout, writes, log = self.run_main(["claude", "--model", "opus"], self.START)
        self.assertEqual((code, stdout, len(writes)), (0, "", 1))
        argv = ["claude", "--resume", "abc", "--model", "opus"]
        self.assertEqual(decode_argv(dict(parse(writes[0][1]))["argv"]), argv)
        self.assertEqual(log.count("\n"), 1)
        for part in ('agent="claude"', 'event="SessionStart"', 'action="report"', "pid=200",
                     'tty="/dev/pts/12"', "argv=" + json.dumps(argv)):
            self.assertIn(part, log)
        self.assertNotIn(TOKEN, log)
        self.assertNotRegex(log, r"[0-9a-f]{64}")

    def test_leading_double_dash_is_dropped(self):
        _, _, writes, _ = self.run_main(["claude", "--", "--model", "opus"], self.START)
        self.assertEqual(
            decode_argv(dict(parse(writes[0][1]))["argv"]),
            ["claude", "--resume", "abc", "--model", "opus"])

    def test_token_is_redacted_even_if_passed_as_an_argument(self):
        _, _, _, log = self.run_main(["claude", TOKEN], self.START)
        self.assertIn('action="report"', log)
        self.assertNotIn(TOKEN, log)

    def test_bad_input_exits_zero_and_writes_nothing(self):
        cases = [
            (["claude"], b"", "skip:invalid JSON"),
            (["claude"], b"{nope", "skip:invalid JSON"),
            (["claude"], b"\xff\xfe\xfd", "skip:invalid JSON"),
            (["claude"], b"[1]", "skip:input is not a JSON object"),
            (["gemini"], self.START, "skip:unknown agent"),
            ([], self.START, "error:usage"),
            (["--nope", "claude"], self.START, "error:usage"),
        ]
        for argv, stdin, action in cases:
            with self.subTest(argv=argv, stdin=stdin):
                code, stdout, writes, log = self.run_main(argv, stdin)
                self.assertEqual((code, stdout, writes), (0, "", []))
                self.assertIn('action="%s"' % action, log)

    def test_terminal_stdin_prints_a_hint_instead_of_waiting(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder, "hook.log")
            with mock.patch.dict(os.environ, {"AGENT_RESUME_HOOK_LOG": str(log)}), \
                    mock.patch.object(sys, "stdin", stdin), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as stdout, \
                    mock.patch.object(sys, "stderr", io.StringIO()) as stderr:
                self.assertEqual(arh.main(["claude"]), 0)
            self.assertIn('action="skip:no input"', log.read_text(encoding="utf-8"))
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            "agent-resume-hook: expects a hook event (JSON) on stdin; see --help\n")
        stdin.buffer.read.assert_not_called()

    def test_missing_or_closed_stdin_exits_zero(self):
        closed = io.TextIOWrapper(io.BytesIO())
        closed.close()
        for stdin in (None, closed):
            with mock.patch.object(sys, "stdin", stdin), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as stdout:
                self.assertEqual(arh.main(["claude"]), 0)
            self.assertEqual(stdout.getvalue(), "")

    def test_internal_error_exits_zero(self):
        with mock.patch.object(arh, "handle", side_effect=RuntimeError("boom")):
            code, stdout, _, log = self.run_main(["claude"], self.START)
        self.assertEqual((code, stdout), (0, ""))
        self.assertIn('action="error:RuntimeError"', log)

    def test_log_failure_is_ignored(self):
        with mock.patch.dict(os.environ, {"AGENT_RESUME_HOOK_LOG": "/nonexistent/dir/log"}):
            arh.write_log("claude", self.START, "report", {})

    def test_help_and_version(self):
        code, stdout, _, _ = self.run_main(["--version"], b"")
        self.assertEqual((code, stdout.strip()), (0, "agent-resume-hook 0.1.0"))
        code, stdout, _, _ = self.run_main(["--help"], b"")
        self.assertEqual(code, 0)
        self.assertIn("claude or codex", stdout)

    def test_version_matches_pyproject(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertEqual(
            re.search(r'^version = "(.+)"$', pyproject, re.M).group(1), arh.__version__)


if __name__ == "__main__":
    unittest.main()
