"""Локальный участник Яндекс Телемоста."""
import argparse
from contextlib import contextmanager, ExitStack, suppress
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import time
import wave
from urllib.parse import urlsplit

from . import telemost
from .audio import AudioError, Recorder, stream_env, virtual_sink
from .connection import (BrowserError, BudgetExpired, CONFIRM_SECONDS, MAX_ATTEMPTS,
                         RECOVERY_SECONDS, Target, safe_exception, timeout)
from .telemost import Presence


def link(value):
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.netloc not in {"telemost.yandex.ru", "telemost.yandex.com", "telemost.360.yandex.ru"}
            or not re.fullmatch(r"/(?:j|private-join)/[0-9]+/?", parts.path)):
        raise argparse.ArgumentTypeError("Нужна HTTPS-ссылка Телемоста вида /j/123456789.")
    return value


def seconds(value):
    n = float(value)
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("Введите положительное число секунд.")
    return n


@contextmanager
def profile_lock(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (path / ".meetkeeper.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Профиль занят другим процессом MeetKeeper.") from exc
        yield


def open_context(pw, path, chrome, sink=None, *, extra_ignored_browser_args=(), deadline=float("inf")):
    env = stream_env(sink, "playback") if sink else os.environ.copy()
    if sink:
        env["PULSE_SINK"] = sink
    try:
        return pw.chromium.launch_persistent_context(
            str(path.resolve()), executable_path=chrome, headless=False, env=env, locale="ru-RU",
            args=["--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required"],
            ignore_default_args=["--mute-audio", *extra_ignored_browser_args],
            handle_sigint=False, handle_sigterm=False, timeout=timeout(deadline, 30))
    except Exception as exc:
        if "Singleton" in str(exc) or "profile appears to be in use" in str(exc):
            raise RuntimeError("Профиль Chrome занят. Закройте окно профиля бота.") from exc
        raise RuntimeError("Не удалось запустить Chrome. Проверьте графический сеанс и профиль.") from exc


class Journal:
    def __init__(self, stream):
        self.stream = stream
        self.launch = time.monotonic()
        self.recorder = None
        self.phase = "save"
        self.failure = None
        self.reason = "error"

    def event(self, kind, **fields):
        now = time.monotonic()
        row = dict(event=kind, elapsed_s=round(now - self.launch, 3),
                   audio_s=self.recorder.position() if self.recorder is not None else None)
        row.update(fields)
        self.stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.stream.flush()
        if kind not in {"speakers", "speaker_signal"}:
            print(kind, fields, flush=True)


def record_room(target, rec, journal, adapter, collector, presence):
    page = target.page
    previous_names = previous_count = object()
    signal_state = object()
    signal_at = None
    room_failure = caption_failure = None
    last_caption = rec.position()
    disconnect_since = None
    departure_since = None

    def speaker_signal(names, observed):
        nonlocal signal_state, signal_at
        if observed is None:
            return
        if names is not None:
            names = sorted(" ".join(name.split()) for name in names) if all(
                isinstance(name, str) and name.strip() for name in names) else None
        if names != signal_state or signal_at is None or observed - signal_at >= 1:
            journal.event("speaker_signal", names=names, audio_s=observed)
            signal_state, signal_at = names, observed

    while True:
        journal.phase = "audio"
        rec.check()
        journal.phase = "room"
        connection = target.loss()
        if connection:
            speaker_signal(None, rec.position())
            return ("manual_stop", None) if target.leave_requested else (None, connection)
        try:
            if adapter.ended(page):
                if collector is not None:
                    with suppress(BrowserError):
                        collector.read(page, rec.position(), active=False)
                return ("manual_stop" if target.leave_requested else "meeting_ended"), None
            if adapter.denied_in_room(page):
                return "admission_denied", None
            if page.url in {"about:blank", "chrome-error://chromewebdata/"} or adapter.disconnected(page):
                speaker_signal(None, rec.position())
                disconnect_since = disconnect_since or time.monotonic()
                if time.monotonic() - disconnect_since >= CONFIRM_SECONDS:
                    return ("manual_stop", None) if target.leave_requested else (None, "connection_lost_ui")
                page.wait_for_timeout(100)
                continue
            disconnect_since = None
            state = adapter.room_snapshot(page)
            observed = rec.position()
            if target.leave_requested:
                if not adapter.room_visible(page, state):
                    return "manual_stop", None
                departure_since = departure_since or time.monotonic()
                if time.monotonic() - departure_since >= CONFIRM_SECONDS:
                    target.leave_requested = False
                    departure_since = None
            room_failure = None
        except BrowserError as exc:
            if target.loss():
                continue
            speaker_signal(None, rec.position())
            code = safe_exception(exc)
            if code != room_failure:
                journal.event("room_read_failed", phase="room", code="room_read_failed",
                              exception=code, target="available")
                room_failure = code
            try:
                page.wait_for_timeout(100)
            except BrowserError:
                time.sleep(0.1)
            continue

        speaker_signal(state["speakers"], observed)
        if state["speakers"] != previous_names:
            journal.event("speakers", names=state["speakers"])
            previous_names = state["speakers"]
        if state["others"] != previous_count:
            journal.event("participants", others=state["others"])
            previous_count = state["others"]
        reason = presence.observe(state["others"], time.monotonic())
        if collector is not None:
            journal.phase = "captions"
            observed = rec.position()
            try:
                collector.read(page, observed, active=not reason)
                last_caption = observed
                caption_failure = None
            except BrowserError as exc:
                collector.gap(last_caption)
                available = target.loss()
                room_ok = False
                if not available:
                    try:
                        room = adapter.room_snapshot(page)
                        room_ok = adapter.room_visible(page, room)
                    except BrowserError:
                        available = target.loss()
                diagnostic = safe_exception(exc), available or "available", room_ok
                if diagnostic != caption_failure:
                    journal.event("captions_read_failed", phase="captions", code="captions_read_failed",
                                  exception=diagnostic[0], target=diagnostic[1], room_ok=room_ok)
                    caption_failure = diagnostic
                if available:
                    continue
        if reason:
            return reason, None
        try:
            page.wait_for_timeout(100)
        except BrowserError:
            if not target.loss():
                time.sleep(0.1)


def run_meeting(open_target, rec, journal, folder, args, adapter, collector_type):
    target = None
    collector = None
    gap = False
    partial = True
    remaining = RECOVERY_SECONDS
    attempts = 0
    presence = Presence(time.monotonic(), args.participant_timeout, args.leave_grace,
                        leave_on_unknown=adapter is telemost)

    def admit(limit):
        journal.phase = "browser"
        nonlocal target
        target = open_target(target.context if target and not target.broken_context() else None, limit)
        journal.phase = "prepare"
        try:
            return adapter.admit(target.page, args.url, rec, journal, args, limit)
        except BudgetExpired:
            if journal.phase == "admission":
                return "admission_timeout"
            raise

    try:
        if reason := admit(float("inf")):
            return reason
        journal.phase = "audio"
        if collector_type is not None:
            collector = collector_type(folder, journal)
            collector.connected(0.0)
        rec.admitted(folder / "audio.wav")
        journal.event("entered", platform="google_meet" if collector else "telemost")
        presence.entered = time.monotonic()

        while True:
            reason, loss = record_room(target, rec, journal, adapter, collector, presence)
            if reason:
                partial = reason == "admission_denied"
                return reason
            gap = True
            limit = time.monotonic() + remaining
            boundary = rec.position(muted=True)
            journal.event("connection_lost", phase="room", code=loss, target=loss, audio_s=boundary)
            journal.event("speakers", names=None, audio_s=boundary)
            if collector:
                collector.partial = True
                collector.close_connection(boundary)
            room_started = time.monotonic()
            while attempts < MAX_ATTEMPTS and time.monotonic() < limit:
                journal.phase = "browser"
                target.close()
                if attempts:
                    time.sleep(max(0, min(1, limit - time.monotonic())))
                if time.monotonic() >= limit:
                    break
                journal.phase = "audio"
                rec.check()
                attempts += 1
                journal.event("reconnect_started", phase="browser", attempt=attempts)
                try:
                    reason = admit(limit)
                except (BrowserError, BudgetExpired, RuntimeError) as exc:
                    if isinstance(exc, AudioError):
                        raise
                    journal.event("reconnect_failed", phase=journal.phase, attempt=attempts,
                                  code="reconnect_failed", exception=safe_exception(exc))
                    continue
                if reason in {"meeting_ended", "admission_denied", "admission_needs_manual"}:
                    return reason
                if reason or time.monotonic() >= limit:
                    journal.event("reconnect_failed", phase=journal.phase, attempt=attempts,
                                  code=reason or "reconnect_exhausted")
                    continue
                boundary = rec.position(muted=False)
                if collector:
                    collector.connected(boundary)
                journal.event("connection_restored", phase="admission", attempt=attempts, audio_s=boundary)
                gap = False
                remaining = limit - time.monotonic()
                presence.entered += time.monotonic() - room_started
                presence.alone_since = None
                break
            if gap:
                return "reconnect_exhausted"
    except KeyboardInterrupt:
        return "manual_stop"
    except Exception:
        journal.failure = journal.phase
        raise
    finally:
        try:
            if target is not None:
                with suppress(BrowserError):
                    target.close()
        except KeyboardInterrupt:
            partial = True
            raise
        finally:
            if collector is not None and (position := rec.position()) is not None:
                collector.close_connection(position)
                journal.phase = "save"
                collector.finish(partial=partial)


@contextmanager
def logged_run(journal, audio):
    try:
        yield
    except KeyboardInterrupt:
        journal.reason = "manual_stop"
        raise
    except Exception as exc:
        journal.reason = "error"
        phase = "audio" if isinstance(exc, AudioError) else journal.failure or journal.phase
        code = exc.code if isinstance(exc, AudioError) else f"{phase}_failed"
        details = exc.details if isinstance(exc, AudioError) else {}
        journal.event("run_failed", phase=phase, code=code, exception=safe_exception(exc), **details)
        raise
    finally:
        duration = None
        try:
            if audio.exists():
                with wave.open(str(audio)) as wav:
                    duration = wav.getnframes() / wav.getframerate()
        except (OSError, EOFError, wave.Error) as exc:
            journal.reason = "error"
            journal.phase = "save"
            journal.event("run_failed", phase="save", code="wav_read_failed", exception=safe_exception(exc))
            raise RuntimeError("Не удалось прочитать длительность итогового WAV.") from exc
        finally:
            journal.event("stopped", reason=journal.reason, phase=journal.phase, audio_s=duration)


def main(argv=None, *, platform="Яндекс Телемост", parse_link=link, profile_name="chrome",
         module="meetkeeper", adapter=telemost, collector_type=None, setup_profile=None,
         extra_ignored_browser_args=(), description=None):
    parser = argparse.ArgumentParser(description=description or f"Запись звука и подсветки · {platform}")
    parser.add_argument("url", nargs="?", type=parse_link)
    parser.add_argument("--setup", action="store_true", help="войти в рабочий аккаунт бота")
    parser.add_argument("--output", type=Path, default=Path.home() / "MeetKeeper")
    parser.add_argument("--admission-timeout", type=seconds, default=300)
    parser.add_argument("--participant-timeout", type=seconds, default=900)
    parser.add_argument("--leave-grace", type=seconds, default=30)
    parser.add_argument("--ready-event", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if bool(args.url) == args.setup:
        parser.error("Укажите либо ссылку встречи, либо --setup.")
    profile = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "meetkeeper" / profile_name
    journal = None

    def interrupt(*_):
        raise KeyboardInterrupt

    try:
        with ExitStack() as run:
            if args.url:
                args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
                folder = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=args.output))
                journal = Journal(run.enter_context((folder / "events.jsonl").open("x", encoding="utf-8")))
                print(f"Каталог записи: {folder.resolve()}", flush=True)
                run.enter_context(logged_run(journal, folder / "audio.wav"))
            run.callback(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, interrupt))
            if journal:
                journal.phase = "browser"
                if args.ready_event:
                    journal.event("recorder_ready")
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise RuntimeError("Установите зависимости из requirements.txt.") from exc
            chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
            if not chrome:
                raise RuntimeError("Установите Google Chrome.")
            if args.url and not shutil.which("ffmpeg"):
                raise RuntimeError("Команда ffmpeg отсутствует в PATH.")
            run.enter_context(profile_lock(profile))
            ready = profile / ".meetkeeper-ready"
            if args.url and not ready.is_file():
                raise RuntimeError(f"Сначала выполните python -m {module} --setup.")
            if args.setup and setup_profile is not None:
                setup_profile(profile, chrome)
                ready.touch(mode=0o600)
                return 0
            if journal:
                journal.phase = "audio"
            sink = run.enter_context(virtual_sink()) if args.url else None
            rec = run.enter_context(Recorder(sink, profile)) if sink else None
            if journal:
                journal.recorder = rec
                journal.phase = "browser"
            pw = run.enter_context(sync_playwright())
            contexts = []

            def launch(limit=float("inf")):
                context = open_context(pw, profile, chrome, sink,
                                       extra_ignored_browser_args=extra_ignored_browser_args,
                                       deadline=limit)
                contexts.append(context)
                return context

            def close_contexts():
                for context in reversed(contexts):
                    with suppress(BrowserError):
                        context.close()

            run.callback(close_contexts)
            if args.setup:
                context = launch()
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://passport.yandex.ru/", wait_until="domcontentloaded")
                input("Войдите в аккаунт бота, проверьте отображаемое имя и нажмите Enter в терминале. ")
                ready.touch(mode=0o600)
                return 0

            parts = urlsplit(args.url)
            origin = f"{parts.scheme}://{parts.netloc}"

            def open_target(context, limit):
                if context is None:
                    context = launch(limit)
                    context.grant_permissions(["microphone", "camera"], origin=origin)
                    initial = context.pages
                    page = initial[0] if initial and initial[0].url == "about:blank" else context.new_page()
                    # Пустая вкладка оставляет контекст доступным при закрытии цели.
                    context.new_page()
                else:
                    page = context.new_page()
                page.bring_to_front()
                page.set_default_timeout(timeout(limit, 10))
                return Target(context, page, adapter.MANUAL)

            try:
                journal.reason = run_meeting(open_target, rec, journal, folder, args, adapter, collector_type)
            except KeyboardInterrupt:
                journal.reason = "manual_stop"
            if journal.reason != "manual_stop":
                rec.check()
        return 0 if journal.reason in {"participants_left", "meeting_ended", "manual_stop"} else 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Сообщения Playwright могут содержать адрес страницы, не выводим их.
        if journal is None or type(exc) is RuntimeError and exc.args and exc.args[0] in {
            f"Сначала выполните python -m {module} --setup.",
            "Требуется вход в Google. Повторите python -m meetkeeper.google_meet --setup.",
            "Профиль занят другим процессом MeetKeeper.",
        }:
            print(str(exc), file=sys.stderr)
        else:
            print(f"Ошибка записи ({safe_exception(exc)}). Подробности в events.jsonl.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
