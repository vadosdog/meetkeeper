"""Локальное состояние и процессы Telegram-заданий MeetKeeper."""
import asyncio
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import fcntl
import json
import math
import os
import select
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import wave


ENV_KEYS = {"TG_BOT_TOKEN", "TG_CHAT_ID", "TG_NOTIFY_ENV"}
READY = b"ready\n"
INHIBIT_HELPER = "import sys; print('ready', flush=True); sys.stdin.buffer.read()"
PHASES = {"starting", "waiting", "recording", "reconnecting", "stopping", "asr",
          "pending", "failed", "delivered", "interrupted"}
PRODUCING = {"starting", "waiting", "recording", "reconnecting", "stopping", "asr"}
TRANSCRIPT = "transcript.md"
MEET_ASR = "transcript-gigaam.md"


def diagnostic(code):
    print(f"meetkeeper.telegram {code}", file=sys.stderr, flush=True)


def private_dir(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077):
        raise OSError("private_directory")
    return path


@contextmanager
def lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077):
            raise OSError("private_lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        # LOCK_UN снял бы блокировку также с унаследованного дескриптора.
        os.close(fd)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class State:
    owner: str
    platform: str
    phase: str = "starting"
    attempts: int = 0
    due: float = 0
    partial: bool = False
    rate_until: float = 0
    artifact: str = TRANSCRIPT


class Job:
    def __init__(self, path, state):
        self.path = path
        self.state = state

    def commit(self, **fields):
        data = asdict(self.state) | fields
        fd, temp = tempfile.mkstemp(prefix=".state-", dir=self.path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path / "state.json")
            sync_dir(self.path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp)
        self.state = State(**data)

    @classmethod
    def load(cls, path, owner):
        private_dir(path)
        file = path / "state.json"
        if not regular(file):
            return None
        state = State(**json.loads(file.read_text(encoding="utf-8")))
        if (state.owner == owner and state.platform in {"meet", "telemost"}
                and (state.artifact == TRANSCRIPT
                     or state.platform == "meet" and state.artifact == MEET_ASR)
                and state.phase in PHASES and type(state.attempts) is int
                and 0 <= state.attempts <= 4 and type(state.partial) is bool
                and all(type(value) in {int, float} and math.isfinite(value) and value >= 0
                        for value in (state.due, state.rate_until))):
            return cls(path, state)
        return None

    def folder(self):
        folders = []
        for entry in self.path.iterdir():
            if entry.is_symlink():
                return None
            if entry.is_dir():
                folders.append(private_dir(entry))
        return folders[0] if len(folders) == 1 else None

    def transcript(self):
        folder = self.folder()
        file = folder / self.state.artifact if folder else None
        return file if file and regular(file, nonempty=True) else None

    def producer(self):
        return lock(self.path / ".producer.lock")


def regular(path, *, nonempty=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and info.st_nlink == 1 and (not nonempty or info.st_size > 0))


@contextmanager
def open_transcript(path):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    job = os.open(path.parent.parent, flags)
    try:
        folder = os.open(path.parent.name, flags, dir_fd=job)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_size <= 0):
                    raise OSError("transcript_file")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    yield stream, folder
            finally:
                os.close(fd)
        finally:
            os.close(folder)
    finally:
        os.close(job)


class Events:
    def __init__(self, job):
        self.job = job
        self.offset = 0

    def read(self):
        folder = self.job.folder()
        file = folder / "events.jsonl" if folder else None
        if not file or not regular(file):
            return
        with file.open("rb") as stream:
            stream.seek(self.offset)
            while row := stream.readline():
                if not row.endswith(b"\n"):
                    break
                self.offset = stream.tell()
                try:
                    event = json.loads(row)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict):
                    yield event


def has_audio(folder, *, complete=False):
    if not folder or not regular(folder / "events.jsonl") or not regular(folder / "audio.wav"):
        return False
    try:
        with wave.open(str(folder / "audio.wav")) as audio:
            frames = audio.getnframes()
            if not frames:
                return False
            if complete:
                audio.setpos(frames - 1)
                return len(audio.readframes(1)) == audio.getnchannels() * audio.getsampwidth()
            return bool(audio.readframes(1))
    except (OSError, EOFError, wave.Error):
        return False


class ProducerStuck(RuntimeError):
    pass


async def wait_bounded(process, limit):
    try:
        return await asyncio.wait_for(process.wait(), limit)
    except TimeoutError:
        raise ProducerStuck from None


def stop_descendants(pid, children):
    # Playwright создаёт отдельную группу Chrome. pidfd защищает от повторного использования PID.
    for thread in Path(f"/proc/{pid}/task").glob("*"):
        try:
            pids = (thread / "children").read_text().split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        for child in map(int, pids):
            if child in children:
                continue
            try:
                fd = os.pidfd_open(child)
            except ProcessLookupError:
                continue
            try:
                status = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()
                if int(status[1]) != pid:
                    os.close(fd)
                    continue
            except FileNotFoundError:
                os.close(fd)
                continue
            children[child] = fd
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGSTOP)
            stop_descendants(child, children)


async def kill_group(process):
    children = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    try:
        try:
            # Пока родитель жив, удерживаем его и потомков до завершения обхода.
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGSTOP)
                    stop_descendants(process.pid, children)
        finally:
            for fd in reversed(children.values()):
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        await wait_bounded(process, max(0, deadline - loop.time()))
        pending = set(children.values())
        poller = select.poll()
        for fd in pending:
            poller.register(fd, select.POLLIN)
        while pending:
            for fd, _ in poller.poll(0):
                pending.remove(fd)
                poller.unregister(fd)
            if pending:
                if loop.time() >= deadline:
                    raise ProducerStuck
                await asyncio.sleep(.05)
    finally:
        for fd in children.values():
            os.close(fd)


class Executor:
    ready_limit = 10
    stop_limit = 30
    tick = 0.1

    def __init__(self, asr_python, models):
        self.asr_python = asr_python
        self.models = models
        self.env = {key: value for key, value in os.environ.items() if key not in ENV_KEYS}

    @contextmanager
    def _pipe(self):
        reader, writer = os.pipe()
        try:
            yield reader, writer
        finally:
            os.close(reader)
            os.close(writer)

    async def record(self, active, fd, on_event):
        inhibitor = None
        process = None
        try:
            with self._pipe() as (reader, writer):
                try:
                    inhibitor = await self.inhibit(reader)
                    ready = await asyncio.wait_for(inhibitor.stdout.readline(), 5)
                    if ready != READY or inhibitor.returncode is not None:
                        return None
                    if active.stop.is_set():
                        return None
                    process = await self.recorder(active, fd, writer)
                    return await self.monitor(active, process, on_event)
                finally:
                    if process is not None:
                        process.stdin.close()
                        process.stdout.close()
        finally:
            if inhibitor is not None:
                try:
                    await wait_bounded(inhibitor, 2)
                except ProducerStuck:
                    if process is None or process.poll() is not None:
                        await kill_group(inhibitor)

    async def inhibit(self, reader):
        return await asyncio.create_subprocess_exec(
            "systemd-inhibit", "--what=sleep", "--mode=block", "--who=MeetKeeper",
            "--why=Запись встречи", sys.executable, "-c", INHIBIT_HELPER,
            stdin=reader, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=self.env, start_new_session=True,
        )

    async def spawn(self, *args, pass_fds):
        return await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, env=self.env, pass_fds=pass_fds,
            start_new_session=True,
        )

    async def spawn_recorder(self, *args, pass_fds):
        descriptor_list = ",".join(map(str, pass_fds))
        # Popen не убивает помощника при закрытии asyncio loop после ошибки очистки.
        process = subprocess.Popen(
            [sys.executable, "-m", "meetkeeper.record_supervisor", descriptor_list, *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=self.env, pass_fds=pass_fds, start_new_session=True, bufsize=0,
        )
        os.set_blocking(process.stdout.fileno(), False)
        return process

    async def recorder(self, active, fd, writer):
        module = "meetkeeper.google_meet" if active.job.state.platform == "meet" else "meetkeeper"
        return await self.spawn_recorder(sys.executable, "-m", module, "--ready-event",
                                         "--output", str(active.job.path), active.url,
                                         pass_fds=(fd, writer))

    async def monitor(self, active, process, on_event):
        events = Events(active.job)
        ready = sent = False
        deadline = None
        force_deadline = None
        loop = asyncio.get_running_loop()
        response = b""
        try:
            while True:
                data = process.stdout.read(64)
                if data == b"" and b"\n" not in response:
                    raise ProducerStuck
                response += data or b""
                if b"\n" in response:
                    if not response.startswith(b"closed "):
                        raise ProducerStuck
                    result = int(response.removeprefix(b"closed "))
                    async with asyncio.timeout(1):
                        while process.poll() is None:
                            await asyncio.sleep(.01)
                    for event in events.read():
                        on_event(event)
                    return result
                for event in events.read():
                    ready |= event.get("event") == "recorder_ready"
                    on_event(event)
                if active.stop.is_set() and force_deadline is None:
                    now = loop.time()
                    if deadline is None:
                        deadline = now + self.ready_limit
                    if ready and not sent:
                        self.signal_recorder(process, b"T")
                        sent = True
                        deadline = now + self.stop_limit
                    elif now >= deadline:
                        active.forced = True
                        self.signal_recorder(process, b"K")
                        force_deadline = now + 6
                if force_deadline is not None and loop.time() >= force_deadline:
                    raise ProducerStuck
                await asyncio.sleep(self.tick)
        except asyncio.CancelledError:
            self.signal_recorder(process, b"K")
            raise
        except (OSError, ValueError, TimeoutError):
            self.signal_recorder(process, b"K")
            raise ProducerStuck from None

    @staticmethod
    def signal_recorder(process, command):
        with suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(command)

    async def asr(self, folder, fd, *, meet_output=None):
        extra = ("--platform", "google_meet", "--output", str(meet_output)) if meet_output else ()
        process = await self.spawn(str(self.asr_python), "-m", "meetkeeper.transcribe",
                                   str(folder), "--models", str(self.models), *extra, pass_fds=(fd,))
        try:
            return await process.wait()
        finally:
            if process.returncode is None:
                await kill_group(process)
