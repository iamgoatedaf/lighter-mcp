"""Exercise curses and its real output descriptors without contacting an exchange."""

import os
import select
import struct
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires a POSIX pseudo-terminal")


def test_background_logs_do_not_scroll_the_trading_screen():
    import fcntl
    import pty
    import termios

    code = """
import asyncio, os
from argparse import Namespace
from lighter_mcp.terminal import AccountView, TerminalFeed, run

async def feed(self, host, symbol):
    os.write(2, b'out-of-band HTTP log\\n')
    self.notice = 'Feed ready'
    await asyncio.Future()

async def account(self, call, live):
    await asyncio.Future()

TerminalFeed.run = feed
AccountView.watch = account
run(Namespace(symbol='ETH', live=False, url=None))
os.write(2, b'stderr restored')
"""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 28, 128, 0, 0))
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        data = bytearray()

        def read_until(marker):
            deadline = time.monotonic() + 10
            while marker not in data:
                assert time.monotonic() < deadline, bytes(data[-400:])
                if select.select([master], [], [], 0.1)[0]:
                    data.extend(os.read(master, 65536))

        try:
            read_until(b"Feed ready")
            assert b"Order entry" in data
            assert b"out-of-band HTTP log" not in data
            os.write(master, b"q")
            read_until(b"stderr restored")
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    finally:
        os.close(master)
        os.close(slave)
