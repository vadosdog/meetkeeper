"""Команды владельца и доставка транскриптов через Telegram."""
import argparse
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import sys
import time
import unicodedata
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError, TelegramAPIError, TelegramConflictError, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from aiogram.methods import GetUpdates
from aiogram.types import InputFile

from . import __main__ as telemost_cli, google_meet
from .telegram_jobs import (
    Executor, Job, MEET_ASR, ProducerStuck, PRODUCING, State, TRANSCRIPT, diagnostic,
    has_audio, lock, open_transcript, private_dir, sync_dir,
)


POSITIONS = {
    "starting": "Запускаю запись.",
    "waiting": "Жду допуска на встречу.",
    "recording": "Идёт запись.",
    "reconnecting": "Связь прервалась. Повторно подключаюсь.",
    "stopping": "Остановка уже идёт.",
    "asr": "Распознаю запись.",
}
EVENT_PHASE = {
    "waiting_admission": "waiting", "entered": "recording",
    "connection_lost": "reconnecting", "connection_restored": "recording",
}
REASONS = {
    "admission_denied": "Во входе отказано.",
    "admission_timeout": "Время ожидания допуска истекло.",
    "admission_needs_manual": "Для входа требуется действие в браузере.",
    "meeting_ended": "Встреча завершилась.",
    "participants_timeout": "Собеседники не появились.",
    "participants_unknown": "Не удалось определить состав встречи.",
    "error": "Запись прервалась из-за ошибки.",
    "manual_stop": "Встреча остановлена.",
    "participants_left": "Участники вышли.",
    "reconnect_exhausted": "Не удалось восстановить подключение.",
}
HELP = ("Пришлите или перешлите одну ссылку Google Meet или Яндекс Телемоста. "
        "/status — состояние, /stop — остановка записи, /retry — повтор доставки.")
DELAYS = (5, 15, 45)
POLL_SECONDS = 20
POLL_TIMEOUT = 30
REQUEST_TIMEOUT = 10
UPLOAD_TIMEOUT = 60


def config():
    path = Path(os.environ.get("TG_NOTIFY_ENV") or Path.home() / ".config/tg-notify.env")
    values = {}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("config_permissions")
        for line in stream:
            keys = shlex.split(line, comments=True, posix=True)
            if keys[:1] == ["export"]:
                keys.pop(0)
            if len(keys) == 1:
                key, _, value = keys[0].partition("=")
                values[key] = value
    token = values["TG_BOT_TOKEN"]
    owner = values["TG_CHAT_ID"]
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"[0-9]+", owner):
        raise ValueError("config_format")
    if not 0 < int(owner) < 2**52:
        raise ValueError("config_owner")
    return token, int(owner)


def owned(message, owner, cutoff):
    sender = message.from_user
    return (message.chat.type == "private" and message.chat.id == owner
            and sender is not None and sender.id == owner and not sender.is_bot
            and message.sender_chat is None and message.date.timestamp() > cutoff)


def command(message, username):
    if not message.text or message.forward_origin is not None or message.is_automatic_forward:
        return None
    match = re.match(r"^/([a-z]+)(?:@([A-Za-z0-9_]+))?(?=\s|$)", message.text)
    if not match:
        return None
    name, target = match.groups()
    if target is not None and target.casefold() != username.casefold():
        return ""
    return name


def candidate(value):
    if not value.startswith("https://") or any(
        char.isspace() or char == "\\" or unicodedata.category(char).startswith("C")
        for char in value
    ):
        return None
    try:
        parts = urlsplit(value)
        if parts.netloc == "meet.google.com":
            google_meet.link(value)
            return "meet", parts.path.strip("/")
        telemost_cli.link(value)
        return "telemost", parts.path.strip("/").split("/")[-1]
    except (ValueError, argparse.ArgumentTypeError):
        return None


def entity_url(entity, body):
    if entity.offset < 0 or entity.length <= 0:
        return None
    try:
        encoded = body.encode("utf-16-le")
        start = entity.offset * 2
        end = start + entity.length * 2
        if end > len(encoded):
            return None
        display = entity.extract_from(body)
        prefix = encoded[:start].decode("utf-16-le")
        suffix = encoded[end:].decode("utf-16-le")
        if entity.type == "text_link":
            return entity.url
        # Сущность url не может превратить фрагмент чужого адреса в отдельную ссылку.
        before = re.split(r"\s", prefix)[-1]
        after = re.split(r"\s", suffix)[0]
        if any(char not in "([{<«\"'“‘\u200d\ufe0f" and
               (char.isascii() or unicodedata.category(char) not in {"So", "Sm", "Sk"})
               for char in before):
            return None
        if after and not re.fullmatch(r"[)\]}>»\"',.!;:”’…]+", after):
            return None
        return display
    except UnicodeError:
        return None


def links(message):
    body = message.text if message.text is not None else message.caption or ""
    entities = message.entities if message.text is not None else message.caption_entities
    # Убираем только обрамление. Для URL с query/fragment значащую пунктуацию сохраняем.
    candidates = []
    for token in re.findall(r"[^ \t\r\n]+", body):
        plain = token.lstrip("([{<«\"'")
        if "?" not in plain and "#" not in plain:
            plain = plain.rstrip(")]}>»\"',.!;:")
        elif plain != token:
            closing = {"(": ")", "[": "]", "{": "}", "<": ">", "«": "»", '"': '"', "'": "'"}
            for opener in token[:len(token) - len(plain)]:
                if plain.endswith(closing[opener]):
                    plain = plain[:-1]
        candidates.append(plain)
    candidates.extend(entity_url(entity, body) for entity in entities or ()
                      if entity.type in {"url", "text_link"})
    return {value: key for value in candidates if value and (key := candidate(value))}


class MarkdownDocument(InputFile):
    def __init__(self, stream):
        super().__init__(filename="transcript.md")
        self.stream = stream

    async def read(self, bot):
        while chunk := await asyncio.to_thread(self.stream.read, self.chunk_size):
            yield chunk


@dataclass
class Active:
    job: Job
    url: str
    room: tuple
    phase: str = "starting"
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    entered: bool = False
    partial: bool = False
    forced: bool = False
    reason: str = ""
    connection_lost: bool = False
    captions_save_failed: bool = False
    captions_only_failure: bool = False
    recording_failed: bool = False

    def audio_partial(self, result):
        if self.forced or self.connection_lost or self.recording_failed or not self.reason:
            return True
        if self.reason in {"reconnect_exhausted", "admission_denied"}:
            return True
        return (result != 0 or self.reason == "error") and not self.captions_only_failure


class Listener:
    def __init__(self, bot, owner, directory, executor):
        self.bot = bot
        self.owner = owner
        self.directory = directory
        self.executor = executor
        self.binding = hashlib.sha256(f"{bot.token}\0{owner}".encode()).hexdigest()
        self.username = ""
        self.cutoff = 0
        self.active = None
        self.work = None
        self.sending = False
        self.jobs = {}
        self.recovering = {}
        self.shutdown = asyncio.Event()
        self.changed = asyncio.Event()
        self.messages = asyncio.Queue(maxsize=32)
        self.exit_code = 0

    def stop(self, code=0):
        self.exit_code = self.exit_code or code
        if self.active and self.active.phase in POSITIONS.keys() - {"asr"}:
            self.active.stop.set()
            self.active.phase = "stopping"
        self.shutdown.set()

    def notify(self, text):
        if not self.shutdown.is_set():
            with suppress(asyncio.QueueFull):
                self.messages.put_nowait(text)

    def commit(self, job, **fields):
        try:
            job.commit(**fields)
        except (OSError, ValueError):
            diagnostic("state_write_failed")
            self.stop(1)
            return False
        return True

    def status(self):
        if self.active:
            result = POSITIONS[self.active.phase]
        elif self.recovering:
            result = "Жду завершения процесса предыдущего задания."
        elif self.sending:
            result = "Отправляю Markdown."
        else:
            result = "Активной встречи нет."
        count = sum(job.state.phase in {"pending", "failed"} for job in self.jobs.values())
        if count:
            result += f" Файлов к доставке: {count}."
        return result

    def handle(self, update):
        message = update.message
        if message is None or not owned(message, self.owner, self.cutoff):
            return
        name = command(message, self.username)
        if name == "start":
            self.notify(HELP)
        elif name == "status":
            self.notify(self.status())
        elif name == "stop":
            active = self.active
            if active is not None and active.phase not in {"asr", "stopping"}:
                active.stop.set()
                active.phase = "stopping"
                self.notify("Останавливаю запись.")
            else:
                self.notify(self.status())
        elif name == "retry":
            count = 0
            for job in self.jobs.values():
                if job.state.phase == "failed" and self.commit(job, phase="pending", attempts=0):
                    count += 1
            self.changed.set()
            self.notify(f"Поставлено на повторную доставку: {count}. {self.status()}")
        elif name is None:
            self.accept(update.update_id, links(message))

    def accept(self, number, found):
        if len(found) != 1:
            self.notify("Пришлите одну ссылку на встречу." if found else
                        "Подойдёт ссылка Google Meet или Яндекс Телемоста.")
            return
        url, room = next(iter(found.items()))
        if self.active:
            self.notify(self.status() if self.active.room == room else
                        f"Слот занят. {self.status()}")
            return
        if self.recovering:
            self.notify(self.status())
            return
        path = self.directory / f"{self.binding[:16]}-{number}"
        artifact = MEET_ASR if room[0] == "meet" else TRANSCRIPT
        job = Job(path, State(self.binding, room[0], artifact=artifact))
        try:
            path.mkdir(mode=0o700)
            sync_dir(self.directory)
        except FileExistsError:
            return
        except OSError:
            diagnostic("job_create_failed")
            self.stop(1)
            return
        if self.commit(job):
            self.jobs[path] = job
            self.active = Active(job, url, room)
            self.work = asyncio.create_task(self.produce(self.active))
            self.notify(POSITIONS["starting"])

    def event(self, active, row):
        kind = row.get("event")
        if not isinstance(kind, str):
            return
        active.entered |= kind == "entered"
        if kind == "connection_lost" and active.entered:
            active.connection_lost = True
        if kind == "transcript_error" and row.get("code") == "captions_save_failed":
            active.captions_save_failed = True
        if kind == "run_failed":
            captions_only = (active.captions_save_failed and row.get("phase") == "save"
                             and row.get("code") == "save_failed")
            active.captions_only_failure |= captions_only
            active.recording_failed |= not captions_only
        if kind == "transcript":
            active.partial |= row.get("partial") is True
        if kind == "stopped":
            reason = row.get("reason")
            if isinstance(reason, str):
                active.reason = reason
        phase = EVENT_PHASE.get(kind)
        if kind == "waiting_admission" and active.entered:
            return
        if phase and active.phase != phase and not active.stop.is_set():
            active.phase = phase
            self.notify(POSITIONS[phase])

    def pending(self, job, *, partial):
        file = job.transcript()
        if file is None:
            return False
        with open_transcript(file) as (stream, directory):
            os.fsync(stream.fileno())
            os.fsync(directory)
        return self.commit(job, phase="pending", partial=partial)

    async def produce(self, active):
        job = active.job
        release = False
        try:
            with job.producer() as fd:
                await self.run_producers(active, fd)
            release = True
        except ProducerStuck:
            diagnostic("producer_exit_unconfirmed")
            self.stop(1)
        except Exception:
            diagnostic("producer_internal_failure")
            self.stop(1)
        finally:
            if release:
                self.active = None
                self.changed.set()

    async def run_producers(self, active, fd):
        job = active.job
        result = None
        if not active.stop.is_set():
            try:
                result = await self.executor.record(active, fd, lambda row: self.event(active, row))
            except (OSError, TimeoutError):
                diagnostic("recorder_start_failed")
        if active.forced:
            self.notify("Процесс записи завершён принудительно.")
        elif result is None and not active.stop.is_set():
            diagnostic("inhibitor_failed")
            self.notify("Не удалось подготовить запись.")
        elif active.reason in REASONS and not (
            job.state.artifact == MEET_ASR and active.reason == "error"
            and not active.audio_partial(result)
        ):
            self.notify(REASONS[active.reason])
        elif active.stop.is_set() and not active.entered:
            self.notify("Запись остановлена до входа.")
        if job.state.artifact == MEET_ASR:
            await self.produce_meet_asr(active, fd, result)
            return
        if active.entered and job.state.platform == "telemost":
            folder = job.folder()
            if has_audio(folder):
                if not self.commit(job, phase="asr"):
                    return
                active.phase = "asr"
                self.notify(POSITIONS["asr"])
                try:
                    active.partial |= await self.executor.asr(folder, fd) != 0
                except OSError:
                    diagnostic("asr_start_failed")
                    active.partial = True
        if self.pending(job, partial=active.partial or active.forced or result != 0):
            self.notify("Markdown сохранён. Отправляю документ.")
        elif not self.shutdown.is_set():
            self.commit(job, phase="interrupted")
            if active.entered or (not active.reason and not active.stop.is_set() and result is not None):
                self.notify("Готового Markdown нет. Материалы встречи сохранены локально.")

    async def produce_meet_asr(self, active, fd, result):
        job = active.job
        folder = job.folder() if active.entered else None
        if not has_audio(folder, complete=True):
            self.commit(job, phase="interrupted")
            if active.entered:
                self.notify("Нет пригодной аудиозаписи. Материалы встречи сохранены локально.")
            return
        if not self.commit(job, phase="asr", partial=active.audio_partial(result)):
            return
        active.phase = "asr"
        self.notify(POSITIONS["asr"])
        try:
            code = await self.executor.asr(folder, fd, meet_output=folder / job.state.artifact)
            if code == 0 and self.pending(job, partial=job.state.partial):
                self.notify("Markdown сохранён. Отправляю документ.")
                return
        except OSError:
            diagnostic("asr_artifact_failed")
        self.commit(job, phase="interrupted")
        self.notify("Не удалось распознать запись. Материалы встречи сохранены локально.")

    def load(self):
        for path in sorted(self.directory.iterdir()):
            if not re.fullmatch(f"{self.binding[:16]}-[0-9]+", path.name):
                continue
            try:
                job = Job.load(path, self.binding)
                if job is not None:
                    self.jobs[path] = job
                    if job.state.phase in PRODUCING:
                        self.recovering[path] = job
            except (OSError, TypeError, ValueError):
                diagnostic("job_read_failed")
                self.stop(1)

    def recover(self):
        for path, job in tuple(self.recovering.items()):
            try:
                with job.producer():
                    partial = (job.state.partial if job.state.artifact == MEET_ASR
                               and job.state.phase == "asr" else True)
                    if not self.pending(job, partial=partial):
                        self.commit(job, phase="interrupted")
            except BlockingIOError:
                continue
            except (OSError, ValueError):
                diagnostic("job_recovery_failed")
                self.stop(1)
            del self.recovering[path]

    async def report(self):
        while True:
            text = await self.messages.get()
            try:
                await self.bot.send_message(self.owner, text, request_timeout=REQUEST_TIMEOUT)
            except (TelegramAPIError, ClientDecodeError):
                diagnostic("status_send_failed")

    async def deliver(self, job):
        state = job.state
        file = job.transcript()
        if file is None:
            self.commit(job, phase="failed")
            diagnostic("document_missing")
            return
        attempts = state.attempts + 1
        due = time.time() + DELAYS[attempts - 1] if attempts <= len(DELAYS) else 0
        if not self.commit(job, attempts=attempts, due=due):
            return
        caption = "Транскрипт встречи может быть неполным." if state.partial else None
        try:
            with open_transcript(file) as (stream, _):
                await self.bot.send_document(self.owner, MarkdownDocument(stream),
                                             caption=caption, request_timeout=UPLOAD_TIMEOUT)
        except TelegramRetryAfter as exc:
            until = time.time() + exc.retry_after
            self.commit(job, phase="pending" if attempts <= len(DELAYS) else "failed",
                        due=until, rate_until=until)
            diagnostic("document_rate_limited")
        except (TelegramNetworkError, TelegramServerError, ClientDecodeError):
            self.commit(job, phase="pending" if attempts <= len(DELAYS) else "failed",
                        due=time.time() + DELAYS[attempts - 1] if attempts <= len(DELAYS) else 0)
            diagnostic("document_temporary_failure")
        except (TelegramAPIError, OSError):
            self.commit(job, phase="failed", due=0)
            diagnostic("document_rejected")
        else:
            self.commit(job, phase="delivered", due=0)

    async def send_documents(self):
        while not self.shutdown.is_set():
            self.changed.clear()
            self.recover()
            delay = 1 if self.recovering else None
            for job in self.jobs.copy().values():
                state = job.state
                if state.phase != "pending":
                    continue
                if state.attempts > len(DELAYS):
                    self.commit(job, phase="failed")
                    continue
                rate_until = max(other.state.rate_until for other in self.jobs.values())
                remaining = max(state.due, rate_until) - time.time()
                if remaining > 0:
                    delay = remaining if delay is None else min(delay, remaining)
                elif not self.shutdown.is_set():
                    self.sending = True
                    try:
                        await self.deliver(job)
                    finally:
                        self.sending = False
                    self.changed.set()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), delay)

    async def poll(self):
        offset = None
        backoff = 1
        while not self.shutdown.is_set():
            try:
                updates = await self.bot(GetUpdates(offset=offset, limit=100, timeout=POLL_SECONDS,
                                                    allowed_updates=["message"]),
                                         request_timeout=POLL_TIMEOUT)
            except TelegramConflictError:
                diagnostic("polling_conflict")
                self.stop(1)
            except TelegramRetryAfter as exc:
                diagnostic("polling_rate_limited")
                await asyncio.sleep(exc.retry_after)
            except (TelegramNetworkError, TelegramServerError, ClientDecodeError):
                diagnostic("polling_temporary_failure")
                await asyncio.sleep(backoff)
                backoff = min(30, backoff * 2)
            except TelegramAPIError:
                diagnostic("polling_rejected")
                self.stop(1)
            else:
                backoff = 1
                for update in sorted(updates, key=lambda row: row.update_id):
                    if self.shutdown.is_set():
                        break
                    if offset is None or update.update_id >= offset:
                        self.handle(update)
                        offset = update.update_id + 1

    async def guard(self, task):
        try:
            await task()
        except Exception:
            diagnostic("listener_task_failed")
            self.stop(1)

    async def run(self):
        loop = asyncio.get_running_loop()
        signals = (signal.SIGINT, signal.SIGTERM)
        for sig in signals:
            loop.add_signal_handler(sig, self.stop)
        workers = []
        try:
            me = await self.bot.get_me(request_timeout=REQUEST_TIMEOUT)
            info = await self.bot.get_webhook_info(request_timeout=REQUEST_TIMEOUT)
            if info.url:
                diagnostic("webhook_configured")
                return 1
            self.username = me.username or ""
            self.load()
            self.cutoff = int(time.time())
            if not self.shutdown.is_set():
                diagnostic("ready")
                workers = [asyncio.create_task(self.guard(worker))
                           for worker in (self.poll, self.report, self.send_documents)]
                await self.shutdown.wait()
        finally:
            self.stop()
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            if self.work:
                try:
                    await asyncio.wait_for(self.work, 120)
                except TimeoutError:
                    diagnostic("shutdown_timeout")
                    self.exit_code = 1
            for sig in signals:
                loop.remove_signal_handler(sig)
        return self.exit_code


async def start(token, owner, directory, executor, *, session=None):
    async with Bot(token, session=session) as bot:
        return await Listener(bot, owner, directory, executor).run()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Слушатель личного чата MeetKeeper в Telegram")
    project = Path(__file__).absolute().parent.parent
    parser.add_argument("--output", type=Path, default=Path.home() / "MeetKeeper")
    parser.add_argument("--asr-python", type=Path, default=project / ".venv-asr/bin/python")
    parser.add_argument("--models", type=Path, default=project / ".venv-asr/models")
    args = parser.parse_args(argv)
    try:
        token, owner = config()
    except (OSError, ValueError, KeyError):
        diagnostic("config_invalid")
        return 1
    try:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "meetkeeper"
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock(data / ".telegram.lock"):
            directory = private_dir(args.output / "telegram", create=True)
            executor = Executor(args.asr_python.expanduser().absolute(), args.models.expanduser().absolute())
            return asyncio.run(start(token, owner, directory, executor))
    except BlockingIOError:
        diagnostic("listener_locked")
    except KeyboardInterrupt:
        return 130
    except Exception:
        diagnostic("startup_failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
