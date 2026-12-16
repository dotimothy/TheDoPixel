from __future__ import annotations

import asyncio
import errno
import os
import signal
from contextlib import asynccontextmanager, suppress

from .adb import SafeAdb

if os.name == "posix":
    import pty
    import termios
    import tty


class AdbTerminal:
    def __init__(self, process: asyncio.subprocess.Process, descriptor: int | None):
        self.process = process
        self.descriptor = descriptor

    async def _ready(self, *, write: bool = False) -> None:
        descriptor = self.descriptor
        assert descriptor is not None
        loop = asyncio.get_running_loop()
        ready = loop.create_future()

        def signal_ready() -> None:
            if not ready.done():
                ready.set_result(None)

        if write:
            loop.add_writer(descriptor, signal_ready)
        else:
            loop.add_reader(descriptor, signal_ready)
        try:
            await ready
        finally:
            if write:
                loop.remove_writer(descriptor)
            else:
                loop.remove_reader(descriptor)

    async def read(self) -> bytes:
        if self.descriptor is None:
            assert self.process.stdout is not None
            return await self.process.stdout.read(8192)
        while True:
            try:
                return os.read(self.descriptor, 8192)
            except BlockingIOError:
                await self._ready()
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return b""
                raise

    async def write(self, data: bytes) -> None:
        if self.descriptor is None:
            assert self.process.stdin is not None
            self.process.stdin.write(data)
            await self.process.stdin.drain()
            return
        pending = memoryview(data)
        while pending:
            try:
                pending = pending[os.write(self.descriptor, pending):]
            except BlockingIOError:
                await self._ready(write=True)

    def resize(self, rows: int, columns: int) -> None:
        if self.descriptor is not None and self.process.returncode is None:
            termios.tcsetwinsize(self.descriptor, (rows, columns))
            with suppress(ProcessLookupError):
                self.process.send_signal(signal.SIGWINCH)


@asynccontextmanager
async def open_adb_terminal(adb: SafeAdb, rows: int, columns: int):
    # Use the local PTY for SIGWINCH on Unix. The remote shell has its own PTY on every host.
    master = slave = None
    process = None
    try:
        if os.name == "posix":
            master, slave = pty.openpty()
            tty.setraw(slave)
            termios.tcsetwinsize(slave, (rows, columns))
            os.set_blocking(master, False)
        process = await asyncio.create_subprocess_exec(
            adb.settings.adb_path,
            *adb.selector,
            "shell",
            "-tt",
            f"stty rows {rows} cols {columns}; exec /system/bin/sh -i",
            stdin=slave if slave is not None else asyncio.subprocess.PIPE,
            stdout=slave if slave is not None else asyncio.subprocess.PIPE,
            stderr=slave if slave is not None else asyncio.subprocess.STDOUT,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        if slave is not None:
            os.close(slave)
            slave = None
        yield AdbTerminal(process, master)
    finally:
        if slave is not None:
            os.close(slave)
        if master is not None:
            os.close(master)
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
