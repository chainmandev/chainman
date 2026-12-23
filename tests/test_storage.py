"""Destructive storage boundaries are exercised only inside disposable fixtures."""

import json
import os
import pty
import re
import select
import signal
import shlex
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from terminal_fixture import (
    terminal_outer_stack,
    terminal_process_snapshot,
    stopped_terminal_input,
    wait_terminal,
    write_terminal,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storage
import toolchain as tc


TERMINAL_BODY = """import errno, os, termios
settings = termios.tcgetattr(0)
settings[3] &= ~termios.ECHO
while True:
    try:
        termios.tcsetattr(0, termios.TCSANOW, settings)
        break
    except termios.error as error:
        # Darwin returns EINTR after SIGTTOU stops a background ioctl.
        if error.args[0] != errno.EINTR:
            raise
# Start our own line even if the shell just wrote a terminal mode sequence.
print('\\nCHILD-PID:' + str(os.getpid()), flush=True)
while True:
    assert not termios.tcgetattr(0)[3] & termios.ECHO
    print('CHILD-READY', flush=True)
    if input() == 'finish':
        break
raise SystemExit(7)
"""


def terminal_process(argv, env, cwd):
    """Acquire the controlling PTY only after exec into a fresh interpreter."""
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-c",
                "import os,sys; os.login_tty(0); "
                "os.execve(sys.argv[1], sys.argv[1:], os.environ)",
                *argv,
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
        )
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    return process, master


def terminal_workload_exited(transcript):
    # Background output can follow a prompt or unterminated workload text. Like
    # expect(), recognize our complete status marker at any transcript offset.
    return re.search(rb"RESULT:[0-9]+\r?\n", transcript) is not None


def exercise_job_control(
    test,
    argv,
    env,
    cwd,
    stopped=lambda: None,
    *,
    cancel=False,
    background=False,
    timeout=180,
):
    """A real interactive shell owns the job, including waiting bootstrap shells."""
    shell = shutil.which("bash")
    test.assertIsNotNone(shell)
    command_directory = tempfile.TemporaryDirectory(prefix="chainman terminal command ")
    test.addCleanup(command_directory.cleanup)
    command_path = Path(command_directory.name) / "command.sh"
    command_path.write_text(shlex.join(argv) + "; printf 'RESULT:%s\\n' \"$?\"\n")
    process, master = terminal_process(
        [shell, "--noprofile", "--norc", "-i"],
        dict(env, PS1="PROMPT> ", PS2=""),
        cwd,
    )
    pid = process.pid
    output = b""
    transcript = bytearray()
    reader = None

    def receive(data):
        nonlocal output
        output += data
        if len(transcript) < 262144:
            transcript.extend(data[: 262144 - len(transcript)])

    def diagnostics(snapshot=b""):
        return (
            snapshot.decode(errors="replace")
            + "\nTerminal transcript:\n"
            + transcript.decode(errors="replace")
        )

    def reject_early_exit():
        if terminal_workload_exited(transcript):
            test.fail(
                "Terminal workload exited before expected job control.\n"
                + diagnostics()
            )

    def expect(marker, deadline=None):
        nonlocal output
        if deadline is None:
            deadline = time.monotonic() + timeout
        while marker not in output:
            if marker == b"CHILD-READY\r\n":
                reject_early_exit()
            test.assertLess(time.monotonic(), deadline, diagnostics(output))
            if select.select([master], [], [], 0.1)[0]:
                receive(os.read(master, 65536))
        before, output = output.split(marker, 1)
        return before

    def send(value):
        receive(write_terminal(master, value, 5))

    def send_stopped(value, deadline):
        if reader is None:
            send(value)  # Initial background startup has not identified a reader yet.
        else:
            stopped_terminal_input(master, reader, deadline, receive, send, value)

    def wait_stopped_job(deadline=None):
        if deadline is None:
            deadline = time.monotonic() + timeout
        while True:
            send_stopped(b"jobs\n", deadline)
            snapshot = expect(b"PROMPT> ", deadline)
            if b"Stopped" in snapshot:
                return
            reject_early_exit()
            test.assertLess(time.monotonic(), deadline, diagnostics(snapshot))
            time.sleep(0.05)

    try:
        expect(b"PROMPT> ")
        send(
            (
                shlex.join([shell, str(command_path)])
                + (" &\n" if background else "\n")
            ).encode()
        )
        if background:
            expect(b"PROMPT> ")
            wait_stopped_job()
            test.assertEqual(os.tcgetpgrp(master), pid)
            stopped()
            send(b"fg\n")
        ready_output = expect(b"CHILD-READY\r\n")
        # Keep the original startup/early-exit check and derive identity from its output.
        reported = re.findall(rb"(?:^|\r\n)CHILD-PID:([1-9][0-9]*)\r\n", ready_output)
        test.assertEqual(len(reported), 1, "Missing or ambiguous terminal reader PID")
        reader_pid = int(reported[0])
        test.assertEqual(os.getsid(reader_pid), pid)
        reader = (reader_pid, pid, os.getpgid(reader_pid))
        timeout = min(timeout, 10)
        for cycle in range(1, 3):
            send(b"\x1a")
            stopped_deadline = time.monotonic() + timeout
            expect(b"PROMPT> ", stopped_deadline)
            test.assertEqual(os.tcgetpgrp(master), pid)
            stopped()
            # Bash can report its direct child stopped before this reader stops.
            # This is the known single-threaded Python payload, not a Go thread fence.
            send_stopped(
                f"bg; printf '\\nBG-ACK:{cycle}:%s\\n' \"$?\"\n".encode(),
                stopped_deadline,
            )
            background_deadline = time.monotonic() + timeout
            # The echoed command contains %s; only executed printf emits the 0.
            expect(f"\r\nBG-ACK:{cycle}:0\r\n".encode(), background_deadline)
            expect(b"PROMPT> ", background_deadline)
            wait_stopped_job(background_deadline)
            test.assertEqual(os.tcgetpgrp(master), pid)
            stopped()
            foreground_deadline = time.monotonic() + timeout
            send_stopped(b"fg\ncontinue\n", foreground_deadline)
            expect(b"CHILD-READY\r\n", foreground_deadline)
        send(b"\x03" if cancel else b"finish\n")
        expect(b"RESULT:130\r\n" if cancel else b"RESULT:7\r\n")
        expect(b"PROMPT> ")
        test.assertEqual(os.tcgetpgrp(master), pid)
    except AssertionError:
        snapshot = terminal_process_snapshot(master, pid)
        print(
            "Owned terminal process snapshot: " + snapshot,
            file=sys.stderr,
            flush=True,
        )
        if os.environ.get("CHAINMAN_TEST_TERMINAL_STACKS") == "1":
            print(
                "Owned outer controller stack: "
                + terminal_outer_stack(master, json.loads(snapshot)),
                file=sys.stderr,
                flush=True,
            )
        raise
    finally:
        # Only groups belonging to this disposable PTY session are addressed.
        try:
            foreground = os.tcgetpgrp(master)
        except OSError:
            foreground = 0
        if foreground > 0 and foreground != pid:
            try:
                os.killpg(foreground, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            try:
                send(b"kill -KILL $(jobs -p) 2>/dev/null; exit\n")
            except OSError:
                pass
            try:
                wait_terminal(process, master, 5)
            except subprocess.TimeoutExpired:
                process.kill()
                wait_terminal(process, master, 5)
        finally:
            os.close(master)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="chainman-storage-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.environment = patch.dict(
            os.environ,
            {
                "XDG_CACHE_HOME": str(self.root),
                "TOOLCHAIN_MODE": "host-nix",
                "CHAINMAN_MODE": "host-nix",
                storage.PATHS: "[]",
                storage.FDS: "[]",
                "TOOLCHAIN_DOWNLOAD_CACHE": str(self.root / "nix-just-downloads"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.pool = self.root / "nix-just-downloads" / storage.POOL

    def test_terminal_input_waits_for_reader_not_stopped_wrapper(self):
        events = [("wrapper", "T")]
        states = iter(("R", "S", "T"))
        current = None

        def snapshot(argv, **_options):
            nonlocal current
            self.assertEqual(argv, ["/bin/ps", "-p", "42", "-o", "pid=,pgid=,stat="])
            current = next(states)
            events.append(("reader", current))
            return subprocess.CompletedProcess(argv, 0, stdout=f"42 41 {current}\n")

        def send(value):
            self.assertEqual(current, "T", "Shell input reached a still-running reader")
            events.append(("input", value))

        with (
            patch("terminal_fixture.subprocess.run", side_effect=snapshot),
            patch("terminal_fixture.os.getsid", return_value=41),
            patch("terminal_fixture.os.getpgid", return_value=41),
            patch("terminal_fixture.os.tcgetpgrp", return_value=41),
            patch("terminal_fixture.select.select", return_value=([7], [], [])),
            patch("terminal_fixture.os.read", return_value=b"pending output"),
        ):
            stopped_terminal_input(
                7,
                (42, 41, 41),
                time.monotonic() + 10,
                lambda data: events.append(("drain", data)),
                send,
                b"bg\n",
            )
        self.assertEqual(
            [event for event in events if event[0] == "reader"],
            [("reader", "R"), ("reader", "S"), ("reader", "T")],
        )
        self.assertEqual(events[-1], ("input", b"bg\n"))
        self.assertEqual(sum(event[0] == "drain" for event in events), 2)

    def test_terminal_input_rejects_changed_reader_without_sending(self):
        sent = []
        with patch("terminal_fixture.os.getsid", return_value=99):
            with self.assertRaisesRegex(AssertionError, "ownership changed"):
                stopped_terminal_input(
                    7,
                    (42, 41, 41),
                    time.monotonic() + 10,
                    lambda _data: None,
                    sent.append,
                    b"bg\n",
                )
        self.assertEqual(sent, [])

    def test_terminal_input_expired_deadline_never_queries_or_sends(self):
        sent = []
        with (
            patch("terminal_fixture.subprocess.run") as query,
            patch("terminal_fixture.os.getsid") as session,
        ):
            with self.assertRaisesRegex(AssertionError, "Timed out"):
                stopped_terminal_input(
                    7,
                    (42, 41, 41),
                    time.monotonic() - 1,
                    lambda _data: None,
                    sent.append,
                    b"bg\n",
                )
        query.assert_not_called()
        session.assert_not_called()
        self.assertEqual(sent, [])

    def test_terminal_input_unavailable_or_malformed_state_never_sends(self):
        for result in (OSError("unavailable"), "", "42 wrong T\n", "42 41\n"):
            with self.subTest(result=result):
                sent = []
                query = (
                    result
                    if isinstance(result, OSError)
                    else subprocess.CompletedProcess([], 0, stdout=result)
                )
                with (
                    patch("terminal_fixture.os.getsid", return_value=41),
                    patch("terminal_fixture.os.getpgid", return_value=41),
                    patch(
                        "terminal_fixture.subprocess.run",
                        side_effect=query if isinstance(query, OSError) else None,
                        return_value=query,
                    ),
                ):
                    with self.assertRaises(AssertionError):
                        stopped_terminal_input(
                            7,
                            (42, 41, 41),
                            time.monotonic() + 10,
                            lambda _data: None,
                            sent.append,
                            b"bg\n",
                        )
                self.assertEqual(sent, [])

    def test_terminal_input_foreground_handoff_never_sends(self):
        sent = []
        with (
            patch("terminal_fixture.os.getsid", return_value=41),
            patch("terminal_fixture.os.getpgid", return_value=41),
            patch("terminal_fixture.os.tcgetpgrp", return_value=99),
            patch(
                "terminal_fixture.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout="42 41 T\n"),
            ),
        ):
            with self.assertRaisesRegex(AssertionError, "no longer owns"):
                stopped_terminal_input(
                    7,
                    (42, 41, 41),
                    time.monotonic() + 10,
                    lambda _data: None,
                    sent.append,
                    b"bg\n",
                )
        self.assertEqual(sent, [])

    def test_terminal_result_is_recognized_after_background_prompt(self):
        for transcript in (
            b"RESULT:23\r\n",
            b"PROMPT> RESULT:23\r\n",
            b"PROMPT> RESULT:0\r\n",
            b"partial workload outputRESULT:23\n",
        ):
            with self.subTest(transcript=transcript):
                self.assertTrue(terminal_workload_exited(transcript))
        for transcript in (
            b"RESULT:23",
            b"RESULT:%s\n",
            b"RESULT:invalid\r\n",
            b"RESULT:23extra\n",
        ):
            with self.subTest(transcript=transcript):
                self.assertFalse(terminal_workload_exited(transcript))

    def test_terminal_fixture_retains_early_workload_exit_diagnostics(self):
        with self.assertRaises(AssertionError) as raised:
            exercise_job_control(
                self,
                [
                    sys.executable,
                    "-c",
                    "print('EARLY-EXIT-WITNESS', flush=True); raise SystemExit(23)",
                ],
                dict(os.environ),
                self.root,
                background=True,
                timeout=2,
            )
        message = str(raised.exception)
        self.assertIn("Terminal workload exited before expected job control", message)
        self.assertIn("EARLY-EXIT-WITNESS", message)
        self.assertIn("RESULT:23", message)

    def test_terminal_process_snapshot_filters_session_and_omits_arguments(self):
        rows = subprocess.CompletedProcess(
            [],
            0,
            stdout="41 40 41 S /fixture/bash\n42 41 42 T /fixture/control\n99 1 99 S /other/secret\n",
        )
        with (
            patch("terminal_fixture.os.tcgetpgrp", return_value=42),
            patch("terminal_fixture.subprocess.run", return_value=rows) as read,
            patch("terminal_fixture.os.getsid", side_effect=[41, 41, 99]),
        ):
            snapshot = json.loads(terminal_process_snapshot(7, 41))
        self.assertEqual(snapshot["foreground_group"], 42)
        self.assertEqual([row["pid"] for row in snapshot["processes"]], [41, 42])
        self.assertEqual(snapshot["processes"][1]["state"], "T")
        self.assertNotIn("secret", json.dumps(snapshot))
        self.assertEqual(read.call_args.args[0][-1], "pid=,ppid=,pgid=,stat=,comm=")

    def test_terminal_process_snapshot_preserves_failure_when_ps_unavailable(self):
        with (
            patch("terminal_fixture.os.tcgetpgrp", return_value=42),
            patch("terminal_fixture.subprocess.run", side_effect=OSError("fixture")),
        ):
            snapshot = json.loads(terminal_process_snapshot(7, 41))
        self.assertEqual(snapshot["error"], "OSError")
        self.assertEqual(snapshot["processes"], [])

    def populated(self):
        with storage.use(self.pool, "downloads", "downloads") as entry:
            payload = entry / "data/cargo/registry/cache"
            payload.mkdir(parents=True)
            (payload / "package").write_bytes(b"x" * 128)
            (entry / "data/cargo/credentials.toml").write_text("fixture credential")
            (entry / "data/cargo/config.toml").write_text("fixture config")
            installed = entry / "data/cargo/bin/tool"
            installed.parent.mkdir()
            installed.write_text("fixture installed tool")
        return entry

    def test_budget_evicts_payload_but_preserves_home_and_changes_epoch(self):
        entry = self.populated()
        before = storage.receipt(entry)["epoch"]
        rows, removed = storage.collect(self.pool, apply=True, limit=1)
        self.assertTrue(rows[0]["eligible"])
        self.assertEqual(removed, [str(entry / "data/cargo/registry")])
        self.assertFalse((entry / "data/cargo/registry").exists())
        for name in ("credentials.toml", "config.toml", "bin/tool"):
            self.assertTrue((entry / "data/cargo" / name).exists())
        self.assertNotEqual(before, storage.receipt(entry)["epoch"])

    def test_all_retains_running_child_after_parent_releases_lease(self):
        entry = self.populated()
        child = None
        try:
            with storage.use(self.pool, "downloads", "downloads"):
                _, fds = storage.inherited()
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=fds
                )
            rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
            self.assertTrue(rows[0]["active"])
            self.assertEqual(removed, [])
            self.assertTrue((entry / "data/cargo/registry").exists())
        finally:
            if child is not None:
                child.terminate()
                child.wait(timeout=10)
        self.assertTrue(storage.collect(self.pool, apply=True, all_idle=True)[1])

    def test_nested_use_retains_same_lease_and_epoch(self):
        with storage.use(self.pool, "downloads", "downloads"):
            before = storage.inherited()
            epoch = storage.download_epoch()
            with storage.use(self.pool, "downloads", "downloads"):
                self.assertEqual(storage.inherited(), before)
                self.assertEqual(storage.download_epoch(), epoch)
                self.assertEqual(
                    storage.collect(self.pool, apply=True, all_idle=True)[1], []
                )

    def test_inherited_receipt_survives_concurrent_admission_refresh(self):
        opened = threading.Event()
        replaced = threading.Event()
        errors = []
        original_open = os.open
        with storage.use(self.pool, "downloads", "downloads") as entry:
            expected = storage.inherited()
            path = entry / ".receipt.json"
            saved = storage.receipt(entry)
            refreshed = dict(saved, touched=saved["touched"] + 1)

            def refresh():
                try:
                    if not opened.wait(5):
                        raise AssertionError("Receipt reader did not open its file")
                    with storage.gate(self.pool):
                        tc.atomic_json(path, refreshed)
                    replaced.set()
                except BaseException as error:
                    errors.append(error)

            def pause_open(name, *args, **kwargs):
                fd = original_open(name, *args, **kwargs)
                if name == path:
                    # Force a competing admission between open and fstat. Its
                    # atomic replacement unlinks this descriptor unless the
                    # reader participates in the pool admission gate.
                    opened.set()
                    replaced.wait(0.5)
                return fd

            writer = threading.Thread(target=refresh)
            writer.start()
            try:
                with patch("storage.os.open", side_effect=pause_open):
                    self.assertEqual(storage.inherited(), expected)
            finally:
                writer.join(timeout=5)
            self.assertFalse(writer.is_alive())
            self.assertFalse(errors, errors)
            self.assertTrue(replaced.is_set())
            self.assertEqual(storage.receipt(entry), refreshed)

    def test_age_and_status_are_non_destructive(self):
        entry = self.populated()
        saved = storage.receipt(entry)
        now = saved["touched"] + storage.AGE + 1
        before = (entry / ".receipt.json").read_bytes()
        rows, removed = storage.collect(self.pool, now=now)
        self.assertTrue(rows[0]["eligible"])
        self.assertFalse(removed)
        self.assertEqual((entry / ".receipt.json").read_bytes(), before)
        self.assertTrue(storage.collect(self.pool, apply=True, now=now)[1])

    def test_budget_stops_after_oldest_cache_family(self):
        entry = self.populated()
        older = entry / "data/cargo/registry"
        newer = entry / "data/go-mod"
        newer.mkdir()
        (newer / "package").write_bytes(b"y" * 128)
        os.utime(older, (1, 1))
        os.utime(newer, (2, 2))
        _, removed = storage.collect(self.pool, apply=True, limit=128)
        self.assertEqual(removed, [str(older)])
        self.assertTrue(newer.exists())

    def test_readonly_package_directories_are_removed_without_changing_links(self):
        entry = self.populated()
        package = entry / "data/go-mod/example@v1"
        package.mkdir(parents=True)
        (package / "module.go").write_text("package example")
        outside = self.root / "installed-module.go"
        os.link(package / "module.go", outside)
        outside.chmod(0o444)
        external = self.root / "external"
        external.mkdir()
        (package / "external").symlink_to(external, target_is_directory=True)
        external.chmod(0o555)
        package.chmod(0o555)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(rows[0]["error"])
        self.assertIn(str(package.parent), removed)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o444)
        self.assertEqual(external.stat().st_mode & 0o777, 0o555)

    def test_runtime_collection_rejects_directories_in_place_of_gc_roots(self):
        pool = self.root / "runtimes" / storage.POOL
        with storage.use(pool, "a" * 40, "runtime") as entry:
            (entry / "source").mkdir()
            (entry / "source/keep").write_text("not a GC root")
        rows, removed = storage.collect(pool, apply=True, all_idle=True)
        self.assertTrue(rows[0]["error"])
        self.assertFalse(removed)
        self.assertTrue((entry / "source/keep").exists())

    def test_runtime_cancellation_reaches_child_and_preserves_signal_status(self):
        ready, exited = self.root / "ready", self.root / "exited"
        body = (
            "import signal,time; from pathlib import Path; "
            f"signal.signal(signal.SIGTERM, lambda *_: (Path({str(exited)!r}).touch(), exit(0))); "
            f"Path({str(ready)!r}).touch(); time.sleep(60)"
        )
        wrapper = (
            f"import sys,os; sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); "
            f"import storage; sys.exit(storage.runtime_child({[sys.executable, '-c', body]!r},dict(os.environ)))"
        )
        parent = subprocess.Popen([sys.executable, "-c", wrapper])
        try:
            deadline = time.monotonic() + 10
            while (
                not ready.exists()
                and parent.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            parent.send_signal(signal.SIGTERM)
            self.assertEqual(parent.wait(timeout=10), 143)
            self.assertTrue(exited.exists())
        finally:
            if parent.poll() is None:
                parent.terminate()
                parent.wait(timeout=10)

    def test_runtime_handoff_preserves_caller_descriptor(self):
        read_fd, write_fd = os.pipe()
        try:
            os.set_inheritable(write_fd, True)
            with storage.use(self.pool, "downloads", "downloads"):
                result = storage.runtime_child(
                    [sys.executable, "-c", f"import os; os.write({write_fd}, b'ok')"],
                    dict(os.environ),
                )
            self.assertEqual(result, 0)
            self.assertEqual(os.read(read_fd, 2), b"ok")
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_runtime_handoff_restores_terminal_after_foreground_interrupt(self):
        result = self.root / "terminal-result"
        child = """import os, signal, sys, termios
assert os.tcgetpgrp(0) == os.getpgrp()
settings = termios.tcgetattr(0)
settings[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, settings)
def interrupted(signum, frame):
    sys.stderr.write('x' * 262144)
    sys.stderr.flush()
    raise KeyboardInterrupt
signal.signal(signal.SIGINT, interrupted)
# Block before readiness so an early terminal interrupt remains available.
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
print('ready', flush=True)
interrupted(signal.sigwait({signal.SIGINT}), None)
"""
        wrapper = (
            "import os,sys,termios; from pathlib import Path; "
            f"sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); import storage; "
            "before=termios.tcgetattr(0); "
            f"status=storage.runtime_child({[sys.executable, '-c', child]!r}, dict(os.environ)); "
            "Path(sys.argv[1]).write_text("
            "f'{status}:{os.tcgetpgrp(0)==os.getpgrp()}:{termios.tcgetattr(0)==before}')"
        )
        process, master = terminal_process(
            [sys.executable, "-c", wrapper, str(result)], dict(os.environ), self.root
        )
        try:
            output = b""
            deadline = time.monotonic() + 10
            while b"ready" not in output:
                self.assertLess(time.monotonic(), deadline, output)
                if select.select([master], [], [], 0.1)[0]:
                    output += os.read(master, 4096)
            os.write(master, b"\x03")
            status, remaining_output = wait_terminal(process, master, 10)
            self.assertEqual(status, 0)
            self.assertGreater(len(remaining_output), 131072)
            self.assertTrue(result.exists())
            self.assertEqual(result.read_text(), "130:True:True")
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                wait_terminal(process, master, 5)
            finally:
                os.close(master)

    def test_runtime_handoff_requires_a_matching_inherited_lease(self):
        base = self.root / "runtimes"
        revision, source = "a" * 40, "/nix/store/fixture-source"
        args = [str(base), revision, source]
        with storage.use(base / storage.POOL, revision, "runtime") as entry:
            (entry / "source").symlink_to(source)
            self.assertEqual(storage.runtime_check(args), 0)
            with self.assertRaises(ValueError):
                storage.runtime_check([*args[:2], "/nix/store/other-source"])
            # A wrapper closed the advertised lease: take a fresh admission
            # rather than trusting it. Internal entry rejects anything but 0.
            with patch.dict(os.environ, {storage.FDS: "[999999]"}):
                self.assertEqual(storage.runtime_check(args), 3)
        self.assertEqual(storage.runtime_check(args), 3)

    def test_terminal_launcher_avoids_forking_a_threaded_test_runner(self):
        wrapper = (
            f"import sys,os; sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); "
            "import storage; "
            f"sys.exit(storage.runtime_child({[sys.executable, '-c', TERMINAL_BODY]!r}, dict(os.environ)))"
        )
        stop = threading.Event()
        worker = threading.Thread(target=stop.wait)
        worker.start()
        try:
            with (
                patch.object(
                    pty, "fork", side_effect=AssertionError("unsafe pty.fork")
                ),
                patch.object(
                    os, "forkpty", side_effect=AssertionError("unsafe forkpty")
                ),
            ):
                exercise_job_control(
                    self,
                    [sys.executable, "-c", wrapper],
                    dict(os.environ),
                    self.root,
                )
        finally:
            stop.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def test_job_control_waits_for_actual_delayed_background_stop(self):
        body = (
            "import signal,time\n"
            "signal.signal(signal.SIGCONT, lambda *args: time.sleep(0.8))\n"
            + TERMINAL_BODY
        )
        wrapper = (
            f"import sys,os; sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); "
            "import storage; "
            f"sys.exit(storage.runtime_child({[sys.executable, '-c', body]!r}, dict(os.environ)))"
        )
        exercise_job_control(
            self, [sys.executable, "-c", wrapper], dict(os.environ), self.root
        )

    def test_runtime_job_control_keeps_leases_across_stop_and_resume(self):
        entry = self.populated()
        wrapper = (
            f"import sys,os; from pathlib import Path; sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); "
            "import storage\n"
            f"with storage.use(Path({str(self.pool)!r}), 'downloads', 'downloads'):\n"
            f" raise SystemExit(storage.runtime_child({[sys.executable, '-c', TERMINAL_BODY]!r}, dict(os.environ)))\n"
        )

        def stopped():
            rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
            self.assertTrue(rows[0]["active"])
            self.assertFalse(removed)

        exercise_job_control(
            self, [sys.executable, "-c", wrapper], dict(os.environ), self.root, stopped
        )
        self.assertTrue(storage.collect(self.pool, apply=True, all_idle=True)[1])
        self.assertFalse((entry / "data/cargo/registry").exists())

    def test_runtime_job_control_cancellation_after_resume(self):
        wrapper = (
            f"import sys,os; sys.path.insert(0,{str(tc.RUNTIME / 'scripts')!r}); "
            "import storage; "
            f"sys.exit(storage.runtime_child({[sys.executable, '-c', TERMINAL_BODY]!r}, dict(os.environ)))"
        )
        exercise_job_control(
            self,
            [sys.executable, "-c", wrapper],
            dict(os.environ),
            self.root,
            cancel=True,
        )

    def test_corrupt_and_unknown_receipts_are_preserved(self):
        entry = self.populated()
        tc.atomic_json(entry / ".receipt.json", {"schema": 99})
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertTrue(rows[0]["error"])
        self.assertFalse(removed)
        self.assertTrue((entry / "data/cargo/registry").exists())

    def test_symlink_payload_and_ancestor_cannot_escape(self):
        entry = self.populated()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        (entry / "data/pnpm").symlink_to(outside, target_is_directory=True)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertTrue(rows[0]["error"])
        self.assertFalse(removed)
        self.assertTrue((outside / "keep").exists())
        linked = self.root / "linked"
        linked.symlink_to(self.pool, target_is_directory=True)
        with self.assertRaises(ValueError):
            storage.collect(linked, apply=True, all_idle=True)

    def test_partial_removal_invalidates_setup_and_reports_actual_paths(self):
        entry = self.populated()
        extra = entry / "data/go-mod"
        extra.mkdir()
        (extra / "module").write_text("module")
        epoch = storage.receipt(entry)["epoch"]
        remove = storage.shutil.rmtree

        def fail_second(path):
            if path == extra:
                raise PermissionError("fixture refusal")
            remove(path)

        with patch.object(storage.shutil, "rmtree", side_effect=fail_second):
            rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertTrue(rows[0]["error"])
        self.assertEqual(removed, [str(entry / "data/cargo/registry")])
        self.assertNotEqual(storage.receipt(entry)["epoch"], epoch)
        self.assertTrue(extra.exists())

    def test_legacy_and_custom_cache_paths_are_not_collected(self):
        legacy = self.pool.parent / "cargo/registry"
        legacy.mkdir(parents=True)
        (legacy / "keep").write_text("legacy")
        self.populated()
        storage.collect(self.pool, apply=True, all_idle=True)
        self.assertTrue((legacy / "keep").exists())
        with patch.dict(
            os.environ, {"TOOLCHAIN_DOWNLOAD_CACHE": str(self.root / "custom")}
        ):
            self.assertFalse(storage.managed_downloads())
            with storage.downloads():
                self.assertFalse((self.root / "custom").exists())

    def test_initial_migration_preserves_configuration_and_installed_tools(self):
        legacy = self.pool.parent / "cargo"
        (legacy / "bin").mkdir(parents=True)
        (legacy / "config.toml").write_text("fixture configuration")
        (legacy / "credentials.toml").write_text("fixture credential")
        (legacy / "bin/tool").write_text("fixture tool")
        with storage.use(self.pool, "downloads", "downloads") as entry:
            home = entry / "data/cargo"
            self.assertEqual(
                (home / "config.toml").read_text(), "fixture configuration"
            )
            self.assertEqual((home / "credentials.toml").stat().st_mode & 0o777, 0o600)
            self.assertEqual((home / "bin/tool").read_text(), "fixture tool")
        storage.collect(self.pool, apply=True, all_idle=True)
        self.assertTrue((legacy / "credentials.toml").exists())
        self.assertTrue((home / "bin/tool").exists())

    def pub_fixture(self):
        with storage.use(self.pool, "downloads", "downloads") as entry:
            pub = entry / "data/pub"
            for relative in (
                "git/cache/mirror",
                "git/tool-revision/packages/tool",
                "git/obsolete-revision",
                "hosted/pub.dev/dependency-1.0.0",
                "hosted/pub.dev/obsolete-1.0.0",
                "hosted-hashes/pub.dev",
            ):
                path = pub / relative
                path.mkdir(parents=True, exist_ok=True)
                (path / "payload").write_bytes(b"x" * 128)
        return entry, pub

    def activate_pub(self, pub, *, absolute=False):
        config = pub / "global_packages/tool/.dart_tool/package_config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        dependencies = [
            pub / "git/tool-revision/packages/tool",
            pub / "hosted/pub.dev/dependency-1.0.0",
        ]
        tc.atomic_json(
            config,
            {
                "configVersion": 2,
                "packages": [
                    {
                        "name": f"package{index}",
                        "rootUri": path.as_uri()
                        if absolute
                        else os.path.relpath(path, config.parent) + "/",
                    }
                    for index, path in enumerate(dependencies)
                ],
            },
        )
        return config

    def test_pub_git_is_accounted_and_collected_by_budget_age_and_all(self):
        for options in (
            {"limit": 1},
            {"all_idle": True},
            {"now": time.time() + storage.AGE + 1},
        ):
            with self.subTest(options=options):
                entry, pub = self.pub_fixture()
                epoch = storage.receipt(entry)["epoch"]
                before = (entry / ".receipt.json").read_bytes()
                rows, removed = storage.collect(self.pool, **options)
                self.assertEqual(rows[0]["bytes"], 6 * 128)
                self.assertTrue(rows[0]["eligible"])
                self.assertFalse(removed)
                self.assertEqual((entry / ".receipt.json").read_bytes(), before)
                rows, removed = storage.collect(self.pool, apply=True, **options)
                self.assertIn(str(pub / "git"), removed)
                self.assertFalse(rows[0]["error"])
                self.assertNotEqual(storage.receipt(entry)["epoch"], epoch)

    def test_pub_active_lease_prevents_git_collection(self):
        entry, pub = self.pub_fixture()
        with storage.use(self.pool, "downloads", "downloads"):
            rows, removed = storage.collect(
                self.pool, apply=True, all_idle=True, limit=1
            )
            self.assertTrue(rows[0]["active"])
            self.assertFalse(removed)
            self.assertTrue((pub / "git/obsolete-revision").exists())

    def test_pub_budget_counts_protected_dependencies_and_stops_after_enough_eviction(
        self,
    ):
        entry, pub = self.pub_fixture()
        self.activate_pub(pub)
        for age, relative in enumerate(
            ("git/cache", "git/obsolete-revision", "hosted/pub.dev/obsolete-1.0.0"), 1
        ):
            os.utime(pub / relative, (age, age))
        rows, removed = storage.collect(self.pool, apply=True, limit=5 * 128)
        self.assertEqual(rows[0]["bytes"], 6 * 128)
        self.assertEqual(rows[0]["protected_bytes"], 3 * 128)
        self.assertEqual(removed, [str(pub / "git/cache")])
        self.assertTrue((pub / "git/tool-revision/packages/tool/payload").exists())
        self.assertTrue((pub / "git/obsolete-revision/payload").exists())

    def test_pub_global_dependencies_survive_while_unreferenced_payloads_expire(self):
        for absolute in (False, True):
            with self.subTest(absolute=absolute):
                entry, pub = self.pub_fixture()
                config = self.activate_pub(pub, absolute=absolute)
                before = config.read_bytes()
                (pub / "bin").mkdir(exist_ok=True)
                (pub / "bin/tool").write_text("installed tool")
                (pub / "credentials.json").write_text("fixture credentials")
                rows, removed = storage.collect(
                    self.pool, apply=True, all_idle=True, limit=1
                )
                self.assertFalse(rows[0]["error"])
                self.assertEqual(rows[0]["bytes"], 6 * 128)
                self.assertEqual(rows[0]["protected_bytes"], 3 * 128)
                self.assertIn("globally activated", rows[0]["reason"])
                for relative in (
                    "git/cache",
                    "git/obsolete-revision",
                    "hosted/pub.dev/obsolete-1.0.0",
                ):
                    self.assertIn(str(pub / relative), removed)
                    self.assertFalse((pub / relative).exists())
                for relative in (
                    "git/tool-revision/packages/tool/payload",
                    "hosted/pub.dev/dependency-1.0.0/payload",
                    "hosted-hashes/pub.dev/payload",
                    "bin/tool",
                    "credentials.json",
                ):
                    self.assertTrue((pub / relative).is_file())
                self.assertEqual(config.read_bytes(), before)
                epoch = storage.receipt(entry)["epoch"]
                rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
                self.assertFalse(removed)
                self.assertFalse(rows[0]["eligible"])
                self.assertEqual(storage.receipt(entry)["epoch"], epoch)

    def test_pub_legacy_activation_link_protects_new_home_dependencies(self):
        legacy = self.pool.parent / "pub/global_packages"
        legacy.mkdir(parents=True)
        entry, pub = self.pub_fixture()
        self.assertTrue((pub / "global_packages").is_symlink())
        self.activate_pub(pub, absolute=True)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(rows[0]["error"])
        self.assertEqual(rows[0]["protected_bytes"], 3 * 128)
        self.assertTrue(removed)
        self.assertTrue((legacy / "tool/.dart_tool/package_config.json").exists())

    def test_pub_relative_legacy_activations_preserve_both_possible_locations(self):
        legacy = self.pool.parent / "pub/global_packages"
        legacy.mkdir(parents=True)
        for relative in (
            "git/tool-revision/packages/tool",
            "hosted/pub.dev/dependency-1.0.0",
        ):
            (legacy.parent / relative).mkdir(parents=True)
        entry, pub = self.pub_fixture()
        self.activate_pub(pub)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertEqual(rows[0]["protected_bytes"], 3 * 128)
        self.assertIn(str(pub / "git/obsolete-revision"), removed)
        self.assertTrue((pub / "git/tool-revision/packages/tool/payload").exists())
        self.assertTrue((legacy.parent / "git/tool-revision/packages/tool").exists())

    def test_pub_external_package_references_never_authorize_external_removal(self):
        entry, pub = self.pub_fixture()
        external = self.root / "external package"
        external.mkdir()
        (external / "payload").write_text("keep")
        config = self.activate_pub(pub)
        saved = json.loads(config.read_bytes())
        saved["packages"].append({"name": "external", "rootUri": external.as_uri()})
        tc.atomic_json(config, saved)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(rows[0]["error"])
        self.assertEqual(rows[0]["protected_bytes"], 3 * 128)
        self.assertTrue(removed)
        self.assertEqual((external / "payload").read_text(), "keep")

    def test_pub_unknown_global_directory_link_preserves_pub_payloads(self):
        entry, pub = self.pub_fixture()
        external = self.root / "external-activations"
        external.mkdir()
        (pub / "global_packages").symlink_to(external, target_is_directory=True)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(removed)
        self.assertEqual(rows[0]["protected_bytes"], 6 * 128)
        self.assertIn("unrecognized global_packages link", rows[0]["reason"])

    def test_pub_uncertain_activation_metadata_preserves_only_pub_families(self):
        entry, pub = self.pub_fixture()
        config = self.activate_pub(pub)
        corruptions = (
            None,
            "not json",
            '{"configVersion":99,"packages":[]}',
            '{"configVersion":2,"packages":[{"rootUri":"https://example.invalid/package"}]}',
            '{"configVersion":2,"packages":[{"rootUri":"file:///missing-fixture-package"}]}',
        )
        for body in corruptions:
            with self.subTest(body=body):
                if body is None:
                    config.unlink()
                else:
                    config.write_text(body)
                other = entry / "data/uv"
                other.mkdir()
                (other / "payload").write_bytes(b"disposable")
                rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
                self.assertEqual(removed, [str(other)])
                self.assertEqual(rows[0]["protected_bytes"], 6 * 128)
                self.assertIn("Pub payloads preserved", rows[0]["reason"])
                self.assertTrue((pub / "git/obsolete-revision/payload").exists())

    def test_pub_symlink_metadata_is_preserved_without_following_unknown_links(self):
        entry, pub = self.pub_fixture()
        config = self.activate_pub(pub)
        external = self.root / "outside.json"
        external.write_bytes(config.read_bytes())
        config.unlink()
        config.symlink_to(external)
        rows, removed = storage.collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(removed)
        self.assertEqual(rows[0]["protected_bytes"], 6 * 128)
        self.assertIn("Pub payloads preserved", rows[0]["reason"])
        self.assertTrue(external.exists())

    def test_runtime_collection_unlinks_owned_roots_only(self):
        pool = self.root / "runtimes" / storage.POOL
        with storage.use(pool, "a" * 40, "runtime") as entry:
            (entry / "source").symlink_to("/nix/store/fixture-source")
            (entry / "bootstrap-1-link").symlink_to("/nix/store/fixture-bootstrap")
            (entry / "bootstrap").symlink_to("bootstrap-1-link")
            (entry / "unrecognized").write_text("keep")
            self.assertFalse(storage.collect(pool, apply=True, all_idle=True)[1])
        rows, removed = storage.collect(pool, apply=True, all_idle=True)
        self.assertFalse(rows[0]["error"])
        self.assertEqual(len(removed), 3)
        self.assertTrue((entry / "unrecognized").exists())
        self.assertTrue((entry / ".lease").exists())

    def test_downloads_without_maintenance_still_protects_and_releases_payloads(self):
        entry = self.populated()
        collect = storage.collect
        with patch.object(storage, "collect", wraps=collect) as maintenance:
            with storage.downloads(maintain=False):
                paths, descriptors = storage.inherited()
                self.assertIn(entry, paths)
                self.assertTrue(descriptors)
                rows, removed = collect(self.pool, apply=True, all_idle=True)
                self.assertTrue(rows[0]["active"])
                self.assertFalse(removed)
                self.assertTrue((entry / "data/cargo/registry").exists())
            maintenance.assert_not_called()
        rows, removed = collect(self.pool, apply=True, all_idle=True)
        self.assertFalse(rows[0]["active"])
        self.assertEqual(removed, [str(entry / "data/cargo/registry")])

    def test_environment_initialization_creates_a_recognized_private_pool(self):
        (self.root / "toolchain.toml").write_text('schema=1\nmodules=["core"]\n')
        env = tc.environment(self.root)
        entry = self.pool / "downloads"
        self.assertEqual(storage.receipt(entry)["kind"], "downloads")
        self.assertEqual(self.pool.stat().st_mode & 0o777, 0o700)
        with storage.downloads():
            self.assertEqual(env["CARGO_HOME"], str(entry / "data/cargo"))

    def test_retired_runtime_metadata_can_be_recreated(self):
        pool = self.root / "runtimes" / storage.POOL
        with storage.use(pool, "a" * 40, "runtime") as entry:
            before = storage.receipt(entry)["epoch"]
        storage.collect(pool, apply=True, all_idle=True)
        self.assertFalse(entry.exists())
        with storage.use(pool, "a" * 40, "runtime"):
            self.assertNotEqual(before, storage.receipt(entry)["epoch"])

    def test_closed_inherited_descriptor_borrows_nothing_and_drops_the_advertisement(
        self,
    ):
        # Wrappers such as Node keep the environment but pass only stdio.
        entry = self.populated()
        with patch.dict(
            os.environ,
            {storage.PATHS: json.dumps([str(entry)]), storage.FDS: "[999999]"},
        ):
            self.assertEqual(storage.inherited(), ([], ()))
            self.assertNotIn(storage.PATHS, os.environ)
            self.assertNotIn(storage.FDS, os.environ)
            # A fresh lease replaces the stale advertisement.
            with storage.use(self.pool, "downloads", "downloads"):
                paths, fds = storage.inherited()
                self.assertEqual(paths, [entry])
                self.assertNotIn(999999, fds)

    def test_reused_inherited_descriptor_is_rejected(self):
        entry = self.populated()
        with open(self.root / "unrelated", "w") as unrelated:
            with patch.dict(
                os.environ,
                {
                    storage.PATHS: json.dumps([str(entry)]),
                    storage.FDS: json.dumps([unrelated.fileno()]),
                },
            ):
                with self.assertRaisesRegex(ValueError, "descriptor changed"):
                    storage.inherited()


if __name__ == "__main__":
    unittest.main()
