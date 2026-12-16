"""Изолированное наблюдение за деревом рекордера на Linux."""
from contextlib import suppress
import ctypes
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


def supervise(command, fds):
    # Осиротевшие потомки рекордера, в том числе из других сессий, переходят сюда.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        return 1
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, pass_fds=fds)
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    result = deadline = None
    connected = True
    failed = False
    while True:
        try:
            child, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            with suppress(BrokenPipeError):
                print(f"closed {result}", flush=True)
            return 0
        if child:
            if child == process.pid:
                result = process.returncode = os.waitstatus_to_exitcode(status)
                deadline = deadline or (time.monotonic() + 5)
            continue
        if deadline is not None:
            # Здесь перечислены только прямые дети. PID не может стать чужим
            # до waitpid, а других потоков, способных вызвать waitpid, нет.
            for pid in map(int, children.read_text().split()):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if not failed and time.monotonic() >= deadline:
                with suppress(BrokenPipeError):
                    print("stuck", flush=True)
                failed = True
        if connected and select.select([0], [], [], .03)[0]:
            request = os.read(0, 32)
            connected = bool(request)
            if b"K" in request:
                deadline = deadline or (time.monotonic() + 5)
            elif b"T" in request and result is None and deadline is None:
                try:
                    os.kill(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        elif not connected:
            # После выхода слушателя запись продолжает владеть блокировками.
            time.sleep(.03)


if __name__ == "__main__":
    sys.exit(supervise(sys.argv[2:], tuple(map(int, sys.argv[1].split(",")))))
