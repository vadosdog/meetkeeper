"""Изолированный выход и непрерывное чтение коротких блоков PCM."""
from collections import deque
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave


ROUTE_EVENT = re.compile(rb" on (sink|source|sink-input|source-output|server) #")


def audio_command(*args):
    # Ctrl+C адресуется всей группе. Рекордер сам завершает дочерние
    # процессы после последней проверки маршрута через SIGTERM.
    return ["/usr/bin/env", "--block-signal=INT", *args]


def pactl_executable():
    executable = shutil.which("pactl") or shutil.which("pactl", path=str(Path(sys.executable).parent))
    if executable is None:
        raise RuntimeError("Команда pactl не найдена. Установите пакет pulseaudio-utils.")
    return executable


def pactl(*args, timeout=8):
    try:
        return subprocess.check_output(audio_command(pactl_executable(), *args), text=True,
                                       stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Ошибка pactl {args[0]}. Проверьте PipeWire-Pulse.") from exc


@contextmanager
def virtual_sink():
    default = pactl("get-default-sink")
    name = "meetkeeper_" + uuid.uuid4().hex
    module = pactl("load-module", "module-null-sink", f"sink_name={name}",
                   "rate=48000", "sink_properties=device.class=abstract")
    try:
        if pactl("get-default-sink") == name:
            pactl("set-default-sink", default)
        if pactl("get-default-sink") == name:
            raise RuntimeError("Выход бота стал общим выходом системы.")
        yield name
    except BaseException:
        # Потеря сервера или удаление выхода не должны скрыть причину записи.
        try:
            pactl("unload-module", module)
        except RuntimeError:
            pass
        raise
    else:
        pactl("unload-module", module)


class AudioError(RuntimeError):
    def __init__(self, code, *, role=None, reason=None):
        super().__init__(code)
        self.code = code
        self.details = {"role": role, "reason": reason} if role else {}


def stream_env(sink, role):
    env = os.environ.copy()
    env.pop("PULSE_PROP_node.dont-reconnect", None)
    env.pop("PULSE_PROP_meetkeeper.session", None)
    env["PULSE_PROP"] = f"node.dont-reconnect=true meetkeeper.session={sink}.{role}"
    return env


def pulse_objects(kind):
    return json.loads(pactl("-f", "json", "list", kind, timeout=1))


def profile_process(pid, profile_arg):
    """Опознаёт аудиопроцесс и его родителя по выделенному профилю Chrome."""
    seen = set()
    while pid > 1:
        if pid in seen:
            raise ValueError("Цикл в дереве процессов")
        seen.add(pid)
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid != os.getuid():
            return False
        argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        if profile_arg in argv:
            return True
        # Chrome может переписать заголовок процесса, соединив аргументы
        # пробелами. Путь профиля при этом сам может содержать пробелы.
        if len(argv) == 1 and (argv[0].endswith(b" " + profile_arg)
                               or b" " + profile_arg + b" --" in argv[0]):
            return True
        pid = int((proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[1])
    return False


def verifies_stream(row, tag, route_key, target):
    props = row["properties"]
    if props.get("meetkeeper.session") != tag or props.get("node.dont-reconnect") != "true":
        return "missing_protection"
    if row[route_key] in {-1, 4294967295}:
        return "stream_unconfirmed"
    if row[route_key] != target:
        return "wrong_device"
    return None


class RouteGuard:
    def __init__(self, sink, chrome_profile):
        self.sink = sink
        self.profile_arg = (os.fsencode(f"--user-data-dir={chrome_profile.resolve()}")
                            if chrome_profile is not None else None)
        self.subscription = None
        self.thread = None
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def subscribe(self):
        try:
            self.subscription = subprocess.Popen(
                audio_command(pactl_executable(), "subscribe"), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
            # Подключение второго клиента создаёт событие, подтверждающее
            # подписку. Pactl сам об успешной подписке не сообщает.
            with selectors.DefaultSelector() as selector:
                selector.register(self.subscription.stdout, selectors.EVENT_READ)
                limit = time.monotonic() + 2
                while time.monotonic() < limit and self.subscription.poll() is None:
                    pactl("info", timeout=1)
                    if selector.select(0.1) and os.read(self.subscription.stdout.fileno(), 65536):
                        return
            raise RuntimeError("Pulse не подтвердил подписку")
        except (OSError, RuntimeError) as exc:
            raise AudioError("audio_route", role="capture", reason="observer_lost") from exc

    def snapshot(self, recorder):
        if self.subscription.poll() is not None or self.thread is not None and not self.thread.is_alive():
            return "capture", "observer_lost"
        try:
            sinks = [row["index"] for row in pulse_objects("sinks") if row["name"] == self.sink]
            sources = [row["index"] for row in pulse_objects("sources")
                       if row["name"] == self.sink + ".monitor"]
            if len(sinks) != 1 or len(sources) != 1:
                return "capture", "target_missing"
            pid = str(recorder.pid)
            outputs = [row for row in pulse_objects("source-outputs")
                       if row["properties"].get("application.process.id") == pid
                       or row["properties"].get("meetkeeper.session") == self.sink + ".capture"]
            if not outputs and recorder.poll() is not None:
                # После выхода FFmpeg его поток уже может быть снят с графа.
                pass
            elif len(outputs) != 1 or outputs[0]["properties"].get("application.process.id") != pid:
                return "capture", "stream_unconfirmed"
            elif reason := verifies_stream(outputs[0], self.sink + ".capture", "source", sources[0]):
                return "capture", reason
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return "capture", "observer_lost"

        try:
            uncertain = False
            for row in pulse_objects("sink-inputs"):
                props = row["properties"]
                tagged = props.get("meetkeeper.session") == self.sink + ".playback"
                if self.profile_arg is not None:
                    try:
                        pid = int(props.get("application.process.id"))
                        if pid <= 1:
                            raise ValueError("Неизвестный PID Pulse")
                        own_profile = profile_process(pid, self.profile_arg)
                    except (ValueError, TypeError, FileNotFoundError, ProcessLookupError):
                        # У чужих потоков на другом выходе PID может быть
                        # произвольной строкой или успеть исчезнуть из /proc.
                        uncertain |= tagged or row["sink"] == sinks[0]
                        continue
                    if tagged and not own_profile:
                        return "playback", "stream_unconfirmed"
                else:
                    own_profile = False
                if tagged or own_profile:
                    if reason := verifies_stream(row, self.sink + ".playback", "sink", sinks[0]):
                        return "playback", reason
            if uncertain:
                return "playback", "stream_unconfirmed"
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return "capture", "observer_lost"
        if self.subscription.poll() is not None:
            return "capture", "observer_lost"
        return None

    def confirm(self, recorder, on_failure):
        # Снимки Pulse не атомарны. Повторяем при исчезновении потока
        # посреди списка или пока новая связь ещё не установилась.
        with self.lock:
            failure = self.snapshot(recorder)
            for _ in range(3):
                if failure is None or failure[1] != "stream_unconfirmed":
                    break
                time.sleep(0.08)
                failure = self.snapshot(recorder)
            if failure is not None:
                on_failure(*failure)

    def watch(self, recorder, on_failure):
        def watch():
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(self.subscription.stdout, selectors.EVENT_READ)
                    deadline = time.monotonic() + 1
                    buffer = b""
                    while not self.stop.is_set():
                        events = selector.select(0.2)
                        if self.stop.is_set():
                            break
                        changed = False
                        if events:
                            chunk = os.read(self.subscription.stdout.fileno(), 65536)
                            if not chunk:
                                on_failure("capture", "observer_lost")
                                return
                            rows = (buffer + chunk).split(b"\n")
                            buffer = rows.pop()
                            changed = any(ROUTE_EVENT.search(row) for row in rows)
                        if changed or time.monotonic() >= deadline:
                            self.confirm(recorder, on_failure)
                            deadline = time.monotonic() + 1
            except (OSError, ValueError):
                on_failure("capture", "observer_lost")

        self.thread = threading.Thread(target=watch, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join()
        if self.subscription is not None:
            stop_process(self.subscription)
            self.subscription.stdout.close()


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Recorder:
    rate = 48000
    block = 1920  # 20 мс, один канал, 16 бит

    def __init__(self, sink, chrome_profile=None):
        self.sink = sink
        self.guard = RouteGuard(sink, chrome_profile)
        self.lock = threading.Lock()
        self.pending = deque(maxlen=16)
        self.ready = threading.Event()
        self.proc = None
        self.thread = None
        self.stopping = False
        self.failed = None
        self.route_error = None
        self.capture_untrusted = False
        self.frames = 0
        self.muted = False
        self.wav = None
        self.wav_file = None
        self.path = None
        self.working_path = None
        self.origin = None

    def __enter__(self):
        try:
            self.guard.subscribe()
            self.proc = subprocess.Popen(audio_command(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "pulse",
                "-sample_rate", str(self.rate), "-channels", "1",
                "-fragment_size", str(self.block), "-probesize", "32", "-analyzeduration", "0",
                "-i", self.sink + ".monitor", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"
            ), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=stream_env(self.sink, "capture"))
            limit = time.monotonic() + 8
            while failure := self.guard.snapshot(self.proc):
                if (failure[1] != "stream_unconfirmed"
                        or self.proc.poll() is not None or time.monotonic() >= limit):
                    raise AudioError("audio_route", role=failure[0], reason=failure[1])
                time.sleep(0.06)
            self.check()
            self.guard.watch(self.proc, self._route_failed)
            self.thread = threading.Thread(target=self._read, daemon=True)
            self.thread.start()
            if not self.ready.wait(8):
                raise AudioError("ffmpeg_no_audio")
            self.check()
        except BaseException:
            self._close()
            raise
        return self

    def _route_failed(self, role, reason):
        with self.lock:
            self.pending.clear()
            if self.route_error is None or role == "capture" and not self.capture_untrusted:
                self.route_error = AudioError("audio_route", role=role, reason=reason)
            if role == "capture":
                self.capture_untrusted = True
            self.ready.set()

    def _read(self):
        try:
            while data := self.proc.stdout.read(self.block):
                start = time.monotonic() - len(data) / (2 * self.rate)
                with self.lock:
                    if self.stopping or self.route_error is not None:
                        break
                    if self.wav:
                        self._write(data)
                    else:
                        self.pending.append((start, data))
                self.ready.set()
        except (OSError, wave.Error):
            with self.lock:
                self.failed = "wav_write_failed"
        finally:
            with self.lock:
                if not self.stopping and not self.failed and self.route_error is None:
                    self.failed = "ffmpeg_stopped"
                self.ready.set()

    def check(self):
        with self.lock:
            self._check()

    def _check(self):
        if self.route_error is not None:
            raise self.route_error
        if self.failed or self.proc.poll() is not None:
            raise AudioError(self.failed or "ffmpeg_stopped")

    def admitted(self, path):
        self.guard.confirm(self.proc, self._route_failed)
        with self.lock:
            self._check()
            if self.wav is not None:
                raise AudioError("wav_already_open")
            working_path = path.with_name("audio-unverified.wav")
            fd = os.open(working_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self.path = path
            self.working_path = working_path
            self.wav_file = os.fdopen(fd, "wb")
            self.wav = wave.open(self.wav_file, "wb")
            self.wav.setparams((1, 2, self.rate, 0, "NONE", ""))
            # Короткий запас покрывает интервал между появлением комнаты и опросом DOM.
            self.origin = self.pending[-1][0] - sum(len(b) for _, b in list(self.pending)[:-1]) / (2 * self.rate)
            for _, data in self.pending:
                self._write(data)
            self.pending.clear()
            return self.origin

    def _write(self, data):
        self.wav.writeframesraw(bytes(len(data)) if self.muted else data)
        self.frames += len(data) // 2

    def position(self, *, muted=None):
        with self.lock:
            if muted is not None:
                self.muted = muted
            return self.frames / self.rate if self.wav is not None else None

    def __exit__(self, *_):
        publish = False
        try:
            with self.lock:
                self.stopping = True
            self.guard.confirm(self.proc, self._route_failed)
            publish = True
        finally:
            self._close(publish=publish)
        if self.route_error is not None:
            raise self.route_error

    def _close(self, *, publish=False):
        with self.lock:
            self.stopping = True
        self.guard.close()
        if self.proc is not None:
            stop_process(self.proc)
            if self.thread is not None:
                self.thread.join()
            self.proc.stdout.close()
        try:
            try:
                if self.wav is not None:
                    self.wav.close()
            finally:
                if self.wav_file is not None:
                    self.wav_file.close()
        except (OSError, wave.Error) as exc:
            raise AudioError("wav_finalize_failed") from exc
        if publish and not self.capture_untrusted and self.wav is not None:
            try:
                self.working_path.rename(self.path)
            except OSError as exc:
                raise AudioError("wav_finalize_failed") from exc
