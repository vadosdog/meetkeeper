"""Изолированный выход и непрерывное чтение коротких блоков PCM."""
from collections import deque
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave


def pactl(*args):
    executable = shutil.which("pactl") or shutil.which("pactl", path=str(Path(sys.executable).parent))
    if executable is None:
        raise RuntimeError("Команда pactl не найдена. Установите пакет pulseaudio-utils.")
    try:
        return subprocess.check_output([executable, *args], text=True,
                                       stderr=subprocess.DEVNULL, timeout=8).strip()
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
    finally:
        pactl("unload-module", module)


class AudioError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Recorder:
    rate = 48000
    block = 1920  # 20 мс, один канал, 16 бит

    def __init__(self, sink):
        self.sink = sink
        self.lock = threading.Lock()
        self.pending = deque(maxlen=16)
        self.ready = threading.Event()
        self.stopping = False
        self.failed = None
        self.frames = 0
        self.muted = False
        self.wav = None
        self.origin = None

    def __enter__(self):
        self.proc = subprocess.Popen([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "pulse",
            "-sample_rate", str(self.rate), "-channels", "1",
            "-fragment_size", str(self.block), "-probesize", "32", "-analyzeduration", "0",
            "-i", self.sink + ".monitor", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()
        try:
            if not self.ready.wait(8):
                raise AudioError("ffmpeg_no_audio")
            self.check()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _read(self):
        try:
            while data := self.proc.stdout.read(self.block):
                start = time.monotonic() - len(data) / (2 * self.rate)
                with self.lock:
                    if self.wav:
                        self._write(data)
                    else:
                        self.pending.append((start, data))
                self.ready.set()
        except (OSError, wave.Error):
            self.failed = "wav_write_failed"
        finally:
            if not self.stopping and not self.failed:
                self.failed = "ffmpeg_stopped"
            self.ready.set()

    def check(self):
        if self.failed or self.proc.poll() is not None:
            raise AudioError(self.failed or "ffmpeg_stopped")

    def admitted(self, path):
        with self.lock:
            self.check()
            if self.wav is not None:
                raise AudioError("wav_already_open")
            self.wav = wave.open(str(path), "wb")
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
        self.stopping = True
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.thread.join()
        self.proc.stdout.close()
        if self.wav:
            try:
                self.wav.close()
            except (OSError, wave.Error) as exc:
                raise AudioError("wav_finalize_failed") from exc
