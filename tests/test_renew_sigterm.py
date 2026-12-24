"""The renewal app stops cleanly on SIGTERM.

run.sh execs renew_server.py and the app sets ``init: false``, so the server is PID 1
in its container. The kernel gives PID 1 no default action for SIGTERM, so without a
handler the Supervisor's stop signal was ignored and the app was SIGKILLed after the
stop timeout (``exited with non-zero exit code 137``) on every stop, update and
restart.

Outside a container the server is not PID 1, so an unhandled SIGTERM would kill it
(return code -15) instead of being ignored. Either way only a handler gives a clean
exit with code 0, which is what this checks. It also checks SIGINT, and that the
server answered /healthz before the signal, so the test cannot pass on a server
that never came up.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "xpeng_renew", "renew_server.py")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start(port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env.update(
        PORT=str(port),
        # No scheduler and no options file: the test only needs the HTTP server.
        RENEW_INTERVAL="0",
        OPTIONS_PATH=os.path.join(ROOT, "tests", "does-not-exist.json"),
    )
    return subprocess.Popen(
        [sys.executable, SERVER],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_healthy(proc: subprocess.Popen, port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError("server exited early:\n" + proc.stdout.read())
        try:
            with urllib.request.urlopen(
                "http://127.0.0.1:%d/healthz" % port, timeout=1
            ) as resp:
                if resp.status == 200:
                    return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("server never answered /healthz")


class RenewServerStopsOnSignal(unittest.TestCase):
    def _check(self, signum: int) -> None:
        port = _free_port()
        proc = _start(port)
        try:
            _wait_healthy(proc, port)
            proc.send_signal(signum)
            try:
                code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.fail("server ignored %s" % signal.Signals(signum).name)
            output = proc.stdout.read()
            self.assertEqual(code, 0, "unclean exit %s:\n%s" % (code, output))
            self.assertIn("stopping on %s" % signal.Signals(signum).name, output)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()

    def test_sigterm(self) -> None:
        self._check(signal.SIGTERM)

    def test_sigint(self) -> None:
        self._check(signal.SIGINT)


if __name__ == "__main__":
    unittest.main()
