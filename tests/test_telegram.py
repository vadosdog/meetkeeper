from collections import deque
from contextlib import redirect_stderr
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import web
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import GetMe
from aiogram.types import Message, Update

from meetkeeper import telegram
from meetkeeper.telegram_jobs import Executor, INHIBIT_HELPER, Job, MEET_ASR, ProducerStuck, State, lock


TOKEN = "900000:synthetic_test_token"
OWNER = 880000
MEET = "https://meet.google.com/tst-fixt-aaa"
TELEMOST = "https://telemost.yandex.ru/j/990?item=test"
USER = {"id": OWNER, "is_bot": False, "first_name": "Владелец"}
CHAT = {"type": "private", "id": OWNER}


def message(text=None, **fields):
    return {"message_id": 1, "date": int(time.time()) + 60, "chat": CHAT, "from": USER, "text": text} | fields


def update(number, text=None, **fields):
    return {"update_id": number, "message": message(text, **fields)}


async def until(check, timeout=5):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.01)


def make_job(listener, number, phase="starting", **fields):
    path = listener.directory / f"{listener.binding[:16]}-{number}"
    path.mkdir(mode=0o700)
    job = Job(path, State(listener.binding, "meet", phase, **fields))
    job.commit()
    folder = path / "recording"
    folder.mkdir(mode=0o700)
    (folder / "transcript.md").write_text("Синтетический Markdown", encoding="utf-8")
    return job


class Input(unittest.TestCase):
    def test_owner_requires_strictly_new_message(self):
        date = int(time.time())
        fresh = Message.model_validate(message(MEET, date=date))
        self.assertTrue(telegram.owned(fresh, OWNER, date - 1))
        self.assertFalse(telegram.owned(fresh, OWNER, date))

    def test_links(self):
        for body, expected in {
            f"Созвон ({TELEMOST})": {TELEMOST: ("telemost", "990")},
            f"{MEET} и {MEET}": {MEET: ("meet", "tst-fixt-aaa")},
            "https://meet.google.com.evil.example/tst-fixt-aaa": {},
            "https://meet.google.com/tst-fixt-aaa/extra": {},
            f"https://example.test/redirect={MEET}": {},
            f"{MEET}\\evil": {},
            f"{MEET}?data=abc\x00def": {},
            f"{MEET}?data=abc\u202edef": {},
            "https://[broken": {},
        }.items():
            with self.subTest(body=body):
                self.assertEqual(telegram.links(Message.model_validate(message(body))), expected)
        self.assertEqual(telegram.candidate("https://telemost.360.yandex.ru/private-join/990/"),
                         ("telemost", "990"))

    def test_entities_use_utf16_and_validate_boundaries(self):
        # Ссылка примыкает к буквам и попадает только через сущность url.
        text = "🙂→" + MEET
        entity = {"type": "url", "offset": 3, "length": len(MEET)}
        self.assertIn(MEET, telegram.links(Message.model_validate(message(text, entities=[entity]))))
        entity["offset"] = 1
        self.assertFalse(telegram.links(Message.model_validate(message(text, entities=[entity]))))
        for prefix in ("x", "https://example.test/?q=", "https://example.test/q("):
            entity["offset"] = len(prefix)
            self.assertFalse(telegram.links(Message.model_validate(
                message(prefix + MEET, entities=[entity]))))
        visible = Message.model_validate(message(f"🙂 («{MEET}»)", entities=[{"type": "url",
                                          "offset": 5, "length": len(MEET)}]))
        self.assertIn(MEET, telegram.links(visible))
        hidden = {"type": "text_link", "offset": 3, "length": 6, "url": TELEMOST}
        self.assertIn(TELEMOST, telegram.links(Message.model_validate(
            message(caption="🙂 Встреча", caption_entities=[hidden]))))
        hidden["url"] = TELEMOST + "\tinvalid"
        self.assertFalse(telegram.links(Message.model_validate(
            message(caption="🙂 Встреча", caption_entities=[hidden]))))

    def test_config_data_only_and_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "fixture.env")
            marker = Path(temp, "must_not_exist")
            path.write_text(f"export TG_BOT_TOKEN='{TOKEN}' # test\n"
                            f'TG_CHAT_ID="{OWNER}"\n'
                            f"UNUSED=$(touch {marker})\n", encoding="utf-8")
            path.chmod(0o600)
            with patch.dict(os.environ, {"TG_NOTIFY_ENV": str(path)}):
                self.assertEqual(telegram.config(), (TOKEN, OWNER))
                path.chmod(0o640)
                with self.assertRaises(ValueError):
                    telegram.config()
            self.assertFalse(marker.exists())

    def test_cli_local_lock_and_config_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            settings = path / "fixture.env"
            settings.write_text(f"TG_BOT_TOKEN={TOKEN}\nTG_CHAT_ID={OWNER}\n", encoding="utf-8")
            settings.chmod(0o600)
            data = path / "meetkeeper"
            data.mkdir()
            err = io.StringIO()
            args = ["--output", str(path / "out")]
            with patch.dict(os.environ, XDG_DATA_HOME=temp, TG_NOTIFY_ENV=str(settings)):
                with redirect_stderr(err), lock(data / ".telegram.lock"):
                    self.assertEqual(telegram.main(args), 1)
                settings.write_text(f"TG_BOT_TOKEN='{TOKEN}\n", encoding="utf-8")
                with redirect_stderr(err):
                    self.assertEqual(telegram.main(args), 1)
            self.assertIn("listener_locked", err.getvalue())
            self.assertIn("config_invalid", err.getvalue())
            self.assertNotIn(TOKEN, err.getvalue())
            self.assertFalse((path / "out").exists())


RECORDER = r"""
import json, os, signal, subprocess, sys, time, wave
from pathlib import Path

root, mode, platform, artifact = sys.argv[1:]
print("вывод рекордера", flush=True)
root = Path(root)
assert json.loads((root / "state.json").read_text())["artifact"] == artifact
assert not {"TG_BOT_TOKEN", "TG_CHAT_ID", "TG_NOTIFY_ENV"} & os.environ.keys()
assert sys.stdin.read() == ""
folder = root / "recording"
folder.mkdir(mode=0o700)
if mode == "early":
    sys.exit(1)
events = folder / "events.jsonl"
def emit(kind, **fields):
    with events.open("a") as out:
        print(json.dumps(dict(event=kind, **fields)), file=out)
if mode == "delay":
    (root / "spawned").touch()
    time.sleep(.25)
that_child = None
def terminate(*args):
    (root / "term").touch()
    if mode == "force":
        return
    time.sleep(.08)
    if that_child:
        that_child.terminate()
        that_child.wait()
    if mode in {"after", "reconnect"} and platform == "meet":
        (folder / "transcript.md").write_text("# Test\n")
    emit("stopped", reason="manual_stop")
    sys.exit(0)
signal.signal(signal.SIGTERM, terminate)
emit("recorder_ready")
if mode in {"force", "crash", "after", "delay", "reconnect", "lobby"}:
    that_child = subprocess.Popen([sys.executable, "-c",
        "import pathlib,signal,sys,time; p=pathlib.Path(sys.argv[1]); "
        "signal.signal(signal.SIGTERM, lambda *_: (p.touch(), sys.exit(0))); "
        "p.with_suffix('.ready').touch(); time.sleep(60)", str(root / "child-term")],
        start_new_session=mode in {"force", "crash"})
    (root / "child-pid").write_text(str(that_child.pid))
    while not (root / "child-term.ready").exists():
        time.sleep(.01)
if mode in {"lobby", "force", "crash", "delay", "deny"}:
    emit("waiting_admission")
    if mode == "crash":
        os._exit(17)
    if mode == "deny":
        emit("stopped", reason="admission_denied")
        sys.exit(2)
else:
    with wave.open(str(folder / "audio.wav"), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes(b"\0\1"*16)
    emit("entered")
    if mode == "truncated_wav":
        with (folder / "audio.wav").open("r+b") as out:
            out.truncate(50)
        emit("stopped", reason="meeting_ended")
        sys.exit(0)
    if mode == "reconnect":
        emit("connection_lost")
        emit("waiting_admission")
        emit("connection_restored")
        with events.open("a") as out:
            out.write('{"event":"connection_lost"}')
    if mode in {"done", "partial", "missing", "caption_gap", "cc_save_error", "cc_and_room_error",
                "no_final_event"}:
        if platform == "meet" and mode != "missing":
            (folder / "transcript.md").write_text("# Test\n")
            (folder / "captions.json").write_text("{}")
            emit("transcript", partial=mode in {"partial", "caption_gap"})
        if mode in {"cc_save_error", "cc_and_room_error"}:
            emit("transcript_error", code="captions_save_failed")
            phase = "room" if mode == "cc_and_room_error" else "save"
            emit("run_failed", phase=phase, code=phase + "_failed")
        failed = mode in {"partial", "cc_save_error", "cc_and_room_error"}
        if mode != "no_final_event":
            emit("stopped", reason="error" if failed else "meeting_ended")
        sys.exit(1 if failed else 0)
while True:
    time.sleep(.02)
"""

ASR = r"""
import os,sys
from pathlib import Path
assert not {"TG_BOT_TOKEN", "TG_CHAT_ID", "TG_NOTIFY_ENV"} & os.environ.keys()
assert sys.stdin.read() == ""
folder = Path(sys.argv[1])
with (folder.parent / "asr").open("a") as count:
    count.write("1")
mode, target = sys.argv[2:]
if target != "transcript.md":
    import json
    state = json.loads((folder.parent / "state.json").read_text())
    assert state["artifact"] == target
    assert state["phase"] == "asr"
if mode == "error":
    sys.exit(1)
if mode != "no_output":
    text = "> Голосовые группы недоступны.\n\n# ASR\n" if mode == "diarization_unavailable" else "# ASR\n"
    (folder / target).write_text(text)
sys.exit(1 if mode == "output_then_error" else 0)
"""


class FakeExecutor(Executor):
    tick = .015
    ready_limit = 1
    stop_limit = .25

    def __init__(self):
        super().__init__(Path("unused"), Path("unused"))
        self.mode = "done"
        self.asr_mode = "done"
        self.inhibitor = None
        self.urls = []
        self.procs = []

    async def inhibit(self, reader):
        self.inhibitor = await asyncio.create_subprocess_exec(
            sys.executable, "-c", INHIBIT_HELPER, stdin=reader,
            stdout=asyncio.subprocess.PIPE, env=self.env, start_new_session=True,
        )
        return self.inhibitor

    async def recorder(self, active, fd, writer):
        self.urls.append(active.url)
        process = await self.spawn_recorder(sys.executable, "-c", RECORDER, str(active.job.path), self.mode,
                                           active.job.state.platform, active.job.state.artifact,
                                           pass_fds=(fd, writer))
        self.procs.append(process)
        return process

    async def asr(self, folder, fd, *, meet_output=None):
        self.assert_inhibitor_ended()
        target = meet_output.name if meet_output else "transcript.md"
        process = await self.spawn(sys.executable, "-c", ASR, str(folder), self.asr_mode, target,
                                   pass_fds=(fd,))
        return await process.wait()

    def assert_inhibitor_ended(self):
        if self.inhibitor.returncode != 0:
            raise AssertionError("inhibitor still active")


class Processes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def asyncSetUp(self):
        self.bot = Bot(TOKEN)
        self.addAsyncCleanup(self.bot.session.close)
        with patch.dict(os.environ, TG_BOT_TOKEN=TOKEN, TG_CHAT_ID=str(OWNER), TG_NOTIFY_ENV="synthetic"):
            self.executor = FakeExecutor()
        self.listener = telegram.Listener(self.bot, OWNER, self.root, self.executor)
        self.listener.username = "test_bot"

    def handle(self, number, text, **fields):
        self.listener.handle(Update.model_validate(update(number, text, **fields)))

    def take_messages(self):
        queue = self.listener.messages
        return [queue.get_nowait() for _ in range(queue.qsize())]

    async def test_cancel_before_start_and_repeat(self):
        self.handle(1, MEET)
        self.handle(2, "/stop")
        self.handle(3, "/stop")
        await self.listener.work
        self.assertEqual(self.executor.urls, [])
        self.assertIsNone(self.executor.inhibitor)
        self.assertIn("Остановка уже идёт.", self.take_messages())
        self.handle(1, MEET)
        self.assertIsNone(self.listener.active)

    async def test_stop_after_spawn_before_ready(self):
        self.executor.mode = "delay"
        self.handle(1, TELEMOST)
        active = self.listener.active
        await until((active.job.path / "spawned").exists)
        self.assertIsNone(self.executor.inhibitor.returncode)
        self.handle(2, "/stop@test_bot")
        await self.listener.work
        self.assertTrue((active.job.path / "term").exists())
        self.assertEqual(self.executor.procs[-1].returncode, 0)
        self.assertFalse((active.job.folder() / "audio.wav").exists())
        self.assertFalse((active.job.path / "asr").exists())
        self.assertEqual(self.executor.inhibitor.returncode, 0)

    async def test_stop_lobby_and_force_detached_child(self):
        for number, mode in enumerate(("lobby", "force"), 1):
            self.executor.mode = mode
            self.handle(number, MEET)
            active = self.listener.active
            await until(lambda: active.phase == "waiting" and (active.job.path / "child-pid").exists())
            child = int((active.job.path / "child-pid").read_text())
            self.handle(100, "/stop")
            await self.listener.work
            self.assertTrue((active.job.path / "term").exists())
            self.assertEqual(active.forced, mode == "force")
            self.assertEqual((active.job.path / "child-term").exists(), mode == "lobby")
            self.assertFalse((active.job.folder() / "audio.wav").exists())
            self.assertEqual(self.executor.inhibitor.returncode, 0)

            def gone():
                try:
                    return Path(f"/proc/{child}/stat").read_text().split()[2] == "Z"
                except FileNotFoundError:
                    return True

            await until(gone)

    async def test_crashed_recorder_reaps_detached_child_before_releasing_slot(self):
        self.executor.mode = "crash"
        self.handle(1, MEET)
        active = self.listener.active
        await self.listener.work
        child = int((active.job.path / "child-pid").read_text())
        self.assertFalse(Path(f"/proc/{child}").exists())
        self.assertEqual(self.executor.procs[-1].returncode, 0)
        self.assertEqual(self.executor.inhibitor.returncode, 0)
        self.assertIsNone(self.listener.active)
        self.assertFalse(self.listener.shutdown.is_set())
        self.assertEqual(active.job.state.phase, "interrupted")

    async def test_unconfirmed_cleanup_closes_listener_and_keeps_slot(self):
        with patch.object(self.executor, "monitor", side_effect=ProducerStuck):
            self.handle(1, MEET)
            active = self.listener.active
            await self.listener.work
        await until(lambda: self.executor.procs[-1].poll() is not None)
        self.assertTrue(self.listener.shutdown.is_set())
        self.assertEqual(self.listener.exit_code, 1)
        self.assertIs(self.listener.active, active)

    async def test_record_stop_reconnect_and_plain_markdown(self):
        self.executor.mode = "reconnect"
        self.handle(1, MEET)
        active = self.listener.active
        await until(lambda: active.entered and active.phase == "recording")
        self.assertIsNone(self.executor.inhibitor.returncode)
        self.handle(2, "/stop@foreign_bot")
        self.assertFalse(active.stop.is_set())
        self.handle(3, "/stop")
        self.handle(4, "/stop")
        await self.listener.work
        self.assertEqual(active.job.state.phase, "pending")
        self.assertTrue(active.job.state.partial)
        messages = self.take_messages()
        self.assertIn(telegram.POSITIONS["reconnecting"], messages)
        self.assertNotIn(telegram.POSITIONS["waiting"], messages)
        self.assertEqual(messages.count(telegram.POSITIONS["recording"]), 2)
        self.assertIn("Остановка уже идёт.", messages)
        self.assertTrue(active.job.transcript().exists())

    async def test_results_both_platforms_failures_and_asr_count(self):
        for number, (url, mode, expected) in enumerate((
            (MEET, "done", "pending"), (TELEMOST, "done", "pending"),
            (TELEMOST, "partial", "pending"), (TELEMOST, "deny", "interrupted"),
            (MEET, "missing", "pending"), (MEET, "early", "interrupted"),
            (MEET, "truncated_wav", "interrupted"),
            (MEET, "caption_gap", "pending"), (MEET, "cc_save_error", "pending"),
            (MEET, "cc_and_room_error", "pending"), (MEET, "no_final_event", "pending"),
        ), 1):
            self.executor.mode = mode
            self.handle(number, url)
            job = self.listener.active.job
            await self.listener.work
            self.assertEqual(job.state.phase, expected)
            self.assertEqual(job.state.partial, mode in {"partial", "cc_and_room_error", "no_final_event"})
            if expected == "pending":
                self.assertEqual((job.path / "asr").read_text(), "1")
                self.assertEqual(job.transcript().read_bytes(), b"# ASR\n")
            else:
                self.assertFalse((job.path / "asr").exists())
            self.assertEqual(self.executor.inhibitor.returncode, 0)

    async def test_meet_asr_errors_keep_recording_and_cc(self):
        for number, mode in enumerate(("error", "no_output", "output_then_error"), 1):
            self.executor.asr_mode = mode
            self.handle(number, MEET)
            job = self.listener.active.job
            await self.listener.work
            self.assertEqual(job.state.phase, "interrupted")
            self.assertEqual((job.path / "asr").read_text(), "1")
            self.assertEqual((job.folder() / "transcript.md").read_bytes(), b"# Test\n")
            self.assertTrue((job.folder() / "audio.wav").is_file())
            self.assertTrue((job.folder() / "events.jsonl").is_file())
            self.assertTrue((job.folder() / "captions.json").is_file())
            self.assertTrue(any("Не удалось распознать" in text for text in self.take_messages()))

    async def test_asr_calls_cli_with_explicit_meet_target(self):
        folder = self.root
        executor = Executor(Path("python-asr"), Path("models"))
        with patch.object(executor, "spawn") as spawn:
            spawn.return_value.returncode = 0
            async def wait():
                return 0
            spawn.return_value.wait = wait
            self.assertEqual(await executor.asr(folder, 12, meet_output=folder / MEET_ASR), 0)
            spawn.assert_awaited_once_with(
                "python-asr", "-m", "meetkeeper.transcribe", str(folder), "--models", "models",
                "--platform", "google_meet", "--output", str(folder / MEET_ASR), pass_fds=(12,),
            )

    def test_private_artifact_paths(self):
        job = make_job(self.listener, 1)
        file = job.transcript()
        self.assertIsNotNone(file)
        file.rename(job.path / "other.md")
        file.symlink_to(job.path / "other.md")
        self.assertIsNone(job.transcript())
        file.unlink()
        (job.path / "another").mkdir(mode=0o700)
        self.assertIsNone(job.folder())

    async def test_recover_waits_for_inherited_lock(self):
        job = make_job(self.listener, 1, "asr")
        with job.producer() as fd:
            process = await self.executor.spawn(sys.executable, "-c", "import time; time.sleep(.3)",
                                                pass_fds=(fd,))
        self.listener.load()
        self.listener.recover()
        self.assertIn(job.path, self.listener.recovering)
        self.handle(2, MEET)
        self.assertIsNone(self.listener.active)
        await process.wait()
        self.listener.recover()
        self.assertNotIn(job.path, self.listener.recovering)
        self.assertEqual(self.listener.jobs[job.path].state.phase, "pending")
        self.assertEqual(self.executor.urls, [])

    def test_artifact_state_legacy_and_fixed_names(self):
        job = make_job(self.listener, 1)
        path = job.path / "state.json"
        state = json.loads(path.read_text())
        state.pop("artifact")
        path.write_text(json.dumps(state))
        self.assertEqual(Job.load(job.path, self.listener.binding).transcript().name, "transcript.md")
        for platform, target in (("meet", "../transcript.md"), ("meet", None), ("telemost", MEET_ASR)):
            path.write_text(json.dumps(state | {"platform": platform, "artifact": target}))
            self.assertIsNone(Job.load(job.path, self.listener.binding))


class FakeAPI:
    def __init__(self):
        self.queue = []
        self.polls = []
        self.poll_errors = deque()
        self.document_errors = deque()
        self.documents = []
        self.messages = []
        self.webhook = ""
        self.conflict = False
        self.methods = []

    async def dispatch(self, request):
        method = request.match_info["method"]
        self.methods.append(method)
        form = await request.post()
        if method == "getMe":
            # Набор обязательных флагов getMe меняется с версией Bot API.
            required_flags = {name: False for name, field in GetMe.__returning__.model_fields.items()
                              if field.is_required() and field.annotation is bool}
            result = required_flags | {"id": 900000, "is_bot": True, "first_name": "Test", "username": "test_bot"}
        elif method == "getWebhookInfo":
            result = {"url": self.webhook, "has_custom_certificate": False, "pending_update_count": 0}
        elif method == "getUpdates":
            offset = int(form["offset"]) if "offset" in form else None
            self.polls.append((offset, json.loads(form["allowed_updates"])))
            if self.poll_errors:
                error = self.poll_errors.popleft()
                if error == "disconnect":
                    request.transport.close()
                    return web.Response()
                return self.error(error)
            if self.conflict:
                return self.error(409)
            result = [row for row in self.queue if offset is None or row["update_id"] >= offset]
            if not result:
                await asyncio.sleep(.035)
        elif method in {"sendMessage", "sendDocument"}:
            chat = int(form["chat_id"])
            if method == "sendDocument":
                name = form["document"]
                file = form[name.removeprefix("attach://")] if isinstance(name, str) else name
                self.documents.append((chat, file.filename, file.file.read(), form.get("caption"),
                                       time.monotonic()))
                if self.document_errors:
                    return self.error(self.document_errors.popleft())
            else:
                self.messages.append((chat, form["text"]))
            result = {"message_id": 1, "date": int(time.time()), "chat": CHAT}
        else:
            return self.error(404)
        return web.json_response({"ok": True, "result": result})

    @staticmethod
    def error(code):
        result = {"ok": False, "description": f"synthetic error {TOKEN}", "error_code": code}
        if code == 429:
            result["parameters"] = {"retry_after": 1}
        return web.json_response(result, status=code)


class LocalAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = FakeAPI()
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self.api.dispatch)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        self.executor = FakeExecutor()

    def listener(self, token=TOKEN, owner=OWNER):
        session = AiohttpSession(api=TelegramAPIServer.from_base(self.url))
        bot = Bot(token, session=session)
        self.addAsyncCleanup(bot.session.close)
        return telegram.Listener(bot, owner, self.root, self.executor)

    async def launch(self, listener):
        task = asyncio.create_task(listener.run())

        async def cleanup():
            listener.stop()
            await asyncio.wait_for(task, 5)

        self.addAsyncCleanup(cleanup)
        return task

    async def test_poll_owner_fresh_forward_duplicate_second_room_conflict(self):
        self.executor.mode = "after"
        self.api.poll_errors.append("disconnect")
        old_origin = {"type": "hidden_user", "date": int(time.time()) - 100, "sender_user_name": "Исходник"}
        mixed = [
            update(1, MEET, date=0),
            update(2, MEET, chat=CHAT | {"id": 7}),
            update(3, MEET, chat=CHAT | {"type": "group"}),
            update(4, MEET, **{"from": USER | {"id": 7}}),
            update(5, MEET, sender_chat=CHAT),
            update(6, MEET, **{"from": USER | {"is_bot": True}}),
            {"update_id": 7, "edited_message": message(MEET)},
            update(8, TELEMOST, forward_origin=old_origin),
            update(8, MEET),
            update(9, "https://telemost.360.yandex.ru/private-join/990/"),
            update(10, MEET),
        ]
        self.api.queue.extend(mixed)
        listener = self.listener()
        err = io.StringIO()
        with redirect_stderr(err):
            worker = await self.launch(listener)
            await until(lambda: listener.active and listener.active.entered)
            active = listener.active
            await until(lambda: any("Слот занят" in text for _, text in self.api.messages))
            self.api.conflict = True
            self.assertEqual(await asyncio.wait_for(worker, 5), 1)
        self.assertIn("polling_conflict", err.getvalue())
        # aiohttp повторяет прерванное соединение самостоятельно для некоторых версий.
        self.assertNotIn(TOKEN, err.getvalue())
        self.assertEqual(self.executor.urls, [TELEMOST])
        self.assertEqual(active.job.state.phase, "pending")
        self.assertTrue(active.job.transcript().exists())
        self.assertEqual((active.job.path / "asr").read_text(), "1")
        self.assertFalse(self.api.documents)
        self.assertIsNone(self.api.polls[0][0])
        self.assertIn((11, ["message"]), self.api.polls)
        self.assertEqual(len([text for _, text in self.api.messages if text == telegram.POSITIONS["starting"]]), 2)
        self.assertTrue(all(chat == OWNER for chat, _ in self.api.messages))

    async def test_webhook_exits_before_polling(self):
        self.api.webhook = "https://example.test/secret_webhook"
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(await self.listener().run(), 1)
        self.assertEqual(self.api.methods, ["getMe", "getWebhookInfo"])
        self.assertIn("webhook_configured", err.getvalue())
        self.assertNotIn(self.api.webhook, err.getvalue())

    async def test_rate_limit_restart_temporary_and_permanent_then_retry(self):
        listener = self.listener()
        self.api.document_errors.extend([429, 500, 400])
        with patch.object(telegram, "DELAYS", (.025, .04, .05)):
            self.api.queue.append(update(1, TELEMOST))
            worker = await self.launch(listener)
            await until(lambda: listener.jobs and
                        next(iter(listener.jobs.values())).state.rate_until > 0)
            job = next(iter(listener.jobs.values()))
            listener.stop()
            self.assertEqual(await worker, 0)
            self.assertEqual((job.path / "asr").read_text(), "1")
            self.assertEqual(job.state.attempts, 1)
            listener = self.listener()
            worker = await self.launch(listener)
            await until(lambda: job.path in listener.jobs and
                        listener.jobs[job.path].state.phase == "failed")
            self.assertEqual(len(self.api.documents), 3)
            self.assertGreaterEqual(self.api.documents[1][4] - self.api.documents[0][4], 1)
            self.assertGreaterEqual(self.api.documents[2][4] - self.api.documents[1][4], .04)
            self.api.queue.extend([update(2, "/retry"), update(3, "/retry")])
            await until(lambda: listener.jobs[job.path].state.phase == "delivered")
            listener.stop()
            self.assertEqual(await worker, 0)
        self.assertEqual(len(self.api.documents), 4)
        self.assertEqual(self.executor.urls, [TELEMOST])
        self.assertEqual((job.path / "asr").read_text(), "1")
        markdown = job.transcript().read_bytes()
        for owner, name, data, _, _ in self.api.documents:
            self.assertEqual((owner, name, data), (OWNER, "transcript.md", markdown))
        listener = self.listener()
        worker = await self.launch(listener)
        await until(lambda: listener.jobs)
        self.api.queue.append(update(4, "/retry"))
        await until(lambda: any(offset == 5 for offset, _ in self.api.polls))
        self.assertEqual(len(self.api.documents), 4)
        listener.stop()
        self.assertEqual(await worker, 0)

    async def test_orphan_ready_document_binding_four_attempts(self):
        listener = self.listener()
        other = self.listener(owner=OWNER + 1)
        job = make_job(listener, 1, "starting")
        make_job(other, 2, "pending")
        self.api.document_errors.extend([500, 500, 500, 429])
        with patch.object(telegram, "DELAYS", (.02, .02, .02)):
            worker = await self.launch(listener)
            await until(lambda: job.path in listener.jobs and listener.jobs[job.path].state.phase == "failed")
            deadline = listener.jobs[job.path].state.rate_until
            self.assertEqual(len(self.api.documents), 4)
            self.api.queue.append(update(1, "/retry"))
            await until(lambda: listener.jobs[job.path].state.phase == "delivered")
            self.assertGreaterEqual(time.time(), deadline)
            listener.stop()
            self.assertEqual(await worker, 0)
        self.assertEqual(len(listener.jobs), 1)
        self.assertEqual(self.executor.urls, [])
        self.assertEqual(len(self.api.documents), 5)
        self.assertTrue(all(row[3] for row in self.api.documents))

    async def test_new_meet_delivers_asr_and_recovers_partial(self):
        listener = self.listener()
        missing = make_job(listener, 1, "asr", artifact=MEET_ASR)
        finished = make_job(listener, 2, "asr", artifact=MEET_ASR, partial=True)
        (finished.folder() / MEET_ASR).write_bytes(b"# Recovered ASR\n")
        for number, phase, platform in ((3, "recording", "meet"), (4, "pending", "meet"),
                                        (5, "asr", "telemost")):
            legacy = make_job(listener, number, phase)
            path = legacy.path / "state.json"
            state = json.loads(path.read_text())
            state.pop("artifact")
            path.write_text(json.dumps(state | {"platform": platform}))

        worker = await self.launch(listener)
        await until(lambda: len(self.api.documents) == 4)
        self.assertEqual(listener.jobs[missing.path].state.phase, "interrupted")
        self.assertEqual(self.api.documents[0][2], b"# Recovered ASR\n")
        self.assertTrue(self.api.documents[0][3])
        self.assertEqual([row[2] for row in self.api.documents[1:]],
                         ["Синтетический Markdown".encode()] * 3)
        self.assertEqual(self.executor.urls, [])

        self.executor.mode = "caption_gap"
        self.api.queue.append(update(10, MEET))
        await until(lambda: len(self.api.documents) == 5)
        await until(lambda: all(job.state.phase in {"delivered", "interrupted"}
                                for job in listener.jobs.values()))
        new = next(job for job in listener.jobs.values() if job.path.name.endswith("-10"))
        self.assertEqual(new.state.artifact, MEET_ASR)
        self.assertEqual(self.api.documents[-1][2:4], (b"# ASR\n", None))
        self.assertEqual((new.folder() / "transcript.md").read_bytes(), b"# Test\n")
        self.assertEqual((new.path / "asr").read_text(), "1")

        self.executor.mode = "reconnect"
        self.api.queue.append(update(11, MEET))
        await until(lambda: listener.active and listener.active.connection_lost)
        self.api.queue.append(update(12, "/stop"))
        await until(lambda: len(self.api.documents) == 6)
        disconnected = next(job for job in listener.jobs.values() if job.path.name.endswith("-11"))
        await until(lambda: disconnected.state.phase == "delivered")
        self.assertEqual(self.api.documents[-1][2:4], (b"# ASR\n", "Транскрипт встречи может быть неполным."))
        self.assertEqual((disconnected.path / "asr").read_text(), "1")
        listener.stop()
        self.assertEqual(await worker, 0)

    async def test_new_meet_retry_uses_the_same_asr_bytes(self):
        listener = self.listener()
        self.api.queue.append(update(1, MEET))
        self.api.document_errors.extend([500] * 4)
        with patch.object(telegram, "DELAYS", (.025, .025, .025)):
            worker = await self.launch(listener)
            await until(lambda: listener.jobs and next(iter(listener.jobs.values())).state.phase == "failed")
            job = next(iter(listener.jobs.values()))
            self.assertEqual(job.state.attempts, 4)
            self.api.queue.append(update(2, "/retry"))
            await until(lambda: job.state.phase == "delivered")
            listener.stop()
            self.assertEqual(await worker, 0)
        self.assertEqual((job.path / "asr").read_text(), "1")
        self.assertEqual([row[2] for row in self.api.documents], [b"# ASR\n"] * 5)
        self.assertEqual(job.state.attempts, 1)

    async def test_degraded_meet_retry_preserves_status_and_saved_bytes(self):
        listener = self.listener()
        self.executor.asr_mode = "diarization_unavailable"
        self.api.queue.append(update(1, MEET))
        self.api.document_errors.append(400)
        worker = await self.launch(listener)
        await until(lambda: listener.jobs and next(iter(listener.jobs.values())).state.phase == "failed")
        job = next(iter(listener.jobs.values()))
        expected = "> Голосовые группы недоступны.\n\n# ASR\n".encode()
        self.assertEqual((job.folder() / MEET_ASR).read_bytes(), expected)
        self.api.queue.append(update(2, "/retry"))
        await until(lambda: job.state.phase == "delivered")
        listener.stop()
        self.assertEqual(await worker, 0)
        self.assertEqual((job.path / "asr").read_text(), "1")
        self.assertEqual([row[2] for row in self.api.documents], [expected, expected])

    async def test_telemost_retry_reuses_saved_diarization_fallback(self):
        listener = self.listener()
        self.executor.asr_mode = "diarization_unavailable"
        self.api.queue.append(update(1, TELEMOST))
        self.api.document_errors.append(400)
        worker = await self.launch(listener)
        await until(lambda: listener.jobs and next(iter(listener.jobs.values())).state.phase == "failed")
        job = next(iter(listener.jobs.values()))
        expected = "> Голосовые группы недоступны.\n\n# ASR\n".encode()
        self.assertEqual((job.folder() / "transcript.md").read_bytes(), expected)
        self.api.queue.append(update(2, "/retry"))
        await until(lambda: job.state.phase == "delivered")
        listener.stop()
        self.assertEqual(await worker, 0)
        self.assertEqual((job.path / "asr").read_text(), "1")
        self.assertEqual([row[1:3] for row in self.api.documents], [("transcript.md", expected)] * 2)

    async def test_missing_meet_artifact_in_delivery_never_uses_cc(self):
        listener = self.listener()
        missing = make_job(listener, 1, "pending", artifact=MEET_ASR)
        worker = await self.launch(listener)
        await until(lambda: missing.path in listener.jobs
                    and listener.jobs[missing.path].state.phase == "failed")
        self.api.queue.append(update(2, "/retry"))
        await until(lambda: any("Поставлено" in text for _, text in self.api.messages))
        await until(lambda: listener.jobs[missing.path].state.phase == "failed")
        self.assertEqual(self.api.documents, [])
        self.assertEqual(self.executor.urls, [])
        self.assertEqual(listener.jobs[missing.path].state.attempts, 0)
        listener.stop()
        self.assertEqual(await worker, 0)


if __name__ == "__main__":
    unittest.main()
