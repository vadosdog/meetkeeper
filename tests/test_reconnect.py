import array
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch
import wave

from meetkeeper import __main__ as cli
from meetkeeper import google_meet, telemost


@unittest.skipUnless(os.environ.get("MEETKEEPER_TEST_AUDIO") == "1" and os.environ.get("PULSE_SERVER"),
                     "Требуется отдельный звуковой сервер и MEETKEEPER_TEST_AUDIO=1")
class BrowserRecovery(unittest.TestCase):
    def run_room(self, platform, recovery, action="close", stop_signal=None):
        meet = platform == "google_meet"
        adapter, main, profile = (google_meet, google_meet.main, google_meet.PROFILE) if meet else (
            telemost, cli.main, "chrome")
        url = ("https://meet.google.com/tst-fixt-aaa" if meet else
               "https://telemost.yandex.ru/j/990") + "?marker=PRIVATE_URL_TOKEN"
        html = Path(__file__).with_name(platform + ".html").read_text()
        open_context, read_room = cli.open_context, adapter.room_snapshot
        event = cli.Journal.event
        opened = []
        changed = False
        reads = 0

        def serve(route):
            if route.request.url == url and route.request.resource_type == "document":
                selected = "before" if not opened else recovery
                opened.append(selected)
                route.fulfill(content_type="text/html", body=html.replace("SCENARIO", f"reconnect-{selected}"))
            else:
                route.abort()

        def routed(*args, **kwargs):
            context = open_context(*args, **kwargs)
            context.route("**/*", serve)
            return context

        def snapshot(page):
            nonlocal changed, reads
            reads += 1
            if len(opened) == 1 and not changed and reads >= 8:
                changed = True
                if action == "leave":
                    adapter.leave_button(page).click()
                elif action == "browser":
                    page.context.browser.close()
                else:
                    page.close()
            return read_room(page)

        def observed(journal, kind, **fields):
            event(journal, kind, **fields)
            if stop_signal and kind == "waiting_admission" and len(opened) > 1:
                os.kill(os.getpid(), stop_signal)

        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_DATA_HOME=temp), \
                patch.object(cli, "open_context", routed), patch.object(adapter, "room_snapshot", snapshot), \
                patch.object(cli.Journal, "event", observed), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            user = Path(temp, "meetkeeper", profile)
            user.mkdir(parents=True)
            (user / ".meetkeeper-ready").touch()
            output = Path(temp, "out")
            result = main([
                url, "--output", str(output), "--admission-timeout", "0.95",
                "--participant-timeout", "3", "--leave-grace", "0.3",
            ])
            folder, = output.iterdir()
            result_text = console = stdout.getvalue() + stderr.getvalue()
            events = [json.loads(row) for row in (folder / "events.jsonl").read_text().splitlines()]
            result_text += "\n" + str(events)
            self.assertTrue(changed, result_text)
            expected = ["before"] if action == "leave" else ["before", recovery]
            if not stop_signal and recovery == "timeout":
                expected.append(recovery)
            self.assertEqual(opened, expected,
                             result_text)
            with wave.open(str(folder / "audio.wav")) as audio:
                rate = audio.getframerate()
                pcm = array.array("h", audio.readframes(audio.getnframes()))
            self.assertEqual(events[-1]["audio_s"], len(pcm) / rate)
            stamps = [event["audio_s"] for event in events if event["audio_s"] is not None]
            self.assertEqual(stamps, sorted(stamps))
            self.assertEqual(sum(event["event"] == "entered" for event in events), 1)
            for token in ("PRIVATE_URL_TOKEN", "PRIVATE_CC_TOKEN", "Стенд Первый", "Стенд Второй"):
                self.assertNotIn(token, console)
                private = {"speakers", "speaker_signal"} if token.startswith("Стенд") else set()
                protected = [event for event in events if event["event"] not in private]
                self.assertNotIn(token, str(protected))
            sidecar = json.loads((folder / "captions.json").read_text()) if meet else None
            return result, events, rate, pcm, sidecar

    def test_audio_and_names_across_closed_tab(self):
        for platform in ("google_meet", "telemost"):
            with self.subTest(platform=platform):
                result, events, rate, pcm, sidecar = self.run_room(platform, "after")
                self.assertEqual(result, 0)
                self.assertEqual(events[-1]["reason"], "meeting_ended")
                lost = next(event for event in events if event["event"] == "connection_lost")
                end = next(event for event in events if event["event"] == "connection_restored")
                self.assertEqual(lost["code"], "target_closed_unknown")
                first, last = (round(event["audio_s"] * rate) for event in (lost, end))
                self.assertGreater(last, first)
                self.assertFalse(any(pcm[first:last]))

                def tone(values, hz):
                    return max(
                        abs(sum(value * complex(math.cos(i * hz * math.tau / rate),
                                                math.sin(i * hz * math.tau / rate))
                                for i, value in enumerate(values[base:base + 2400]))) / 2400
                        for base in range(0, len(values), 2400)
                    )

                self.assertGreater(tone(pcm[:first], 701), 100)
                self.assertGreater(tone(pcm[last:], 911), 100)
                observations = [event for event in events if event["event"] == "speaker_signal"]
                self.assertTrue(any(event["audio_s"] <= lost["audio_s"] and event["names"] is None
                                    for event in observations))
                after = [event["names"] for event in observations
                         if event["audio_s"] >= end["audio_s"]]
                self.assertTrue(after)
                if sidecar:
                    self.assertEqual([reply["name"] for reply in sidecar["replies"]],
                                     ["Стенд Первый", "Стенд Второй"])
                    self.assertEqual([reply["connection"] for reply in sidecar["replies"]], [0, 1])
                else:
                    self.assertEqual(after[0], ["Стенд Второй"])
                    changes = [event["names"] for event in events if event["event"] == "speakers"]
                    self.assertEqual(changes, [["Стенд Первый"], None, ["Стенд Второй"]])

    def test_disconnected_browser_reopens_profile(self):
        result, events, _, _, sidecar = self.run_room("google_meet", "after", "browser")
        self.assertEqual(result, 0)
        self.assertEqual(events[-1]["reason"], "meeting_ended")
        lost = next(event for event in events if event["event"] == "connection_lost")
        self.assertEqual(lost["code"], "browser_unavailable")
        self.assertEqual([reply["name"] for reply in sidecar["replies"]], ["Стенд Первый", "Стенд Второй"])

    def test_refused_exhausted_and_manual_leave(self):
        for platform, recovery, action, reason in (
            ("google_meet", "denied", "close", "admission_denied"),
            ("telemost", "denied", "close", "admission_denied"),
            ("google_meet", "timeout", "close", "reconnect_exhausted"),
            ("telemost", "after", "leave", "manual_stop"),
            ("google_meet", "after", "leave", "manual_stop"),
        ):
            with self.subTest(platform=platform, reason=reason):
                result, events, _, _, sidecar = self.run_room(platform, recovery, action)
                self.assertEqual(result, 0 if action == "leave" else 2)
                self.assertEqual(events[-1]["reason"], reason)
                self.assertNotIn("connection_restored", {event["event"] for event in events})
                if sidecar:
                    self.assertEqual([reply["name"] for reply in sidecar["replies"]], ["Стенд Первый"])


    def test_signal_during_repeat_lobby(self):
        for platform, stop_signal in (("google_meet", signal.SIGINT), ("telemost", signal.SIGTERM)):
            with self.subTest(platform=platform):
                result, events, _, _, _ = self.run_room(platform, "timeout", stop_signal=stop_signal)
                self.assertEqual(result, 0)
                self.assertEqual(events[-1]["reason"], "manual_stop")
                self.assertNotIn("connection_restored", {event["event"] for event in events})


class RecoveryStateTest(unittest.TestCase):
    def execute(self, *, admit=None, clock=None):
        from types import SimpleNamespace
        from unittest.mock import Mock

        args = SimpleNamespace(url="fixture", participant_timeout=10, leave_grace=5)
        rec = Mock()
        rec.position.side_effect = lambda **_: 1.0
        target = Mock()
        target.broken_context.return_value = False
        open_target = Mock(return_value=target)
        adapter = Mock()
        adapter.admit.side_effect = admit or [None, None]
        journal = Mock()
        room = [(None, "target_crashed"), (None, "context_closed"), (None, "browser_unavailable")]
        with patch.object(cli, "record_room", side_effect=room), patch.object(cli.time, "sleep", side_effect=clock):
            reason = cli.run_meeting(open_target, rec, journal, Path("."), args, adapter, None)
        return reason, open_target, adapter, rec, journal

    def test_budget_is_shared_after_successful_recovery(self):
        reason, _, adapter, rec, journal = self.execute(admit=[None, None, None])
        self.assertEqual(adapter.admit.call_count, 3)
        self.assertEqual(reason, "reconnect_exhausted")
        rec.admitted.assert_called_once()
        self.assertEqual(sum(call.args == ("connection_restored",) for call in journal.event.call_args_list), 2)

    def test_stop_between_attempts_and_during_recovery_admission(self):
        reason, open_target, _, _, _ = self.execute(admit=[None, "admission_timeout"],
                                                    clock=KeyboardInterrupt())
        self.assertEqual(reason, "manual_stop")
        self.assertEqual(open_target.call_count, 2)
        reason, open_target, _, _, journal = self.execute(admit=[None, KeyboardInterrupt()])
        self.assertEqual(reason, "manual_stop")
        self.assertEqual(open_target.call_count, 2)
        self.assertFalse(any(call.args == ("connection_restored",) for call in journal.event.call_args_list))

    def test_target_events_distinguish_page_context_and_browser(self):
        from unittest.mock import Mock

        from meetkeeper.connection import Target

        context, page = Mock(), Mock()
        context.browser.is_connected.return_value = True
        page.is_closed.return_value = False
        target = Target(context, page, "script")
        self.assertIsNone(target.loss())
        page.is_closed.return_value = True
        self.assertEqual(target.loss(), "target_closed_unknown")
        page.on.call_args_list[0].args[1](page)
        self.assertEqual(target.loss(), "target_crashed")
        context.on.call_args.args[1](context)
        self.assertEqual(target.loss(), "context_closed")
        context.browser.on.call_args.args[1](context.browser)
        self.assertEqual(target.loss(), "browser_unavailable")

    def test_only_sustained_system_disconnect_causes_recovery(self):
        from unittest.mock import Mock

        def evaluate(disconnected, clock):
            target = Mock()
            target.loss.return_value = None
            target.leave_requested = False
            target.page.url = "https://fixture.invalid/room"
            adapter = Mock()
            adapter.ended.return_value = False
            adapter.denied_in_room.return_value = False
            adapter.disconnected.side_effect = disconnected
            presence = Mock()
            presence.observe.return_value = "participants_left"
            adapter.room_snapshot.return_value = {"speakers": None, "others": 0}
            with patch.object(cli.time, "monotonic", side_effect=clock):
                recorder = Mock()
                recorder.position.return_value = 0.1
                return cli.record_room(target, recorder, Mock(), adapter, None, presence)

        self.assertEqual(evaluate([True, True], [10, 10, 12.1]), (None, "connection_lost_ui"))
        self.assertEqual(evaluate([True, False], [10, 10, 10.1]), ("participants_left", None))

    def test_telemost_heartbeat_repeats_and_closes_without_captions(self):
        from playwright.sync_api import Error as BrowserError
        from unittest.mock import Mock

        target = Mock()
        target.loss.return_value = None
        target.leave_requested = False
        target.page.url = "https://fixture.invalid/room"
        adapter = Mock()
        adapter.ended.return_value = adapter.denied_in_room.return_value = False
        adapter.disconnected.side_effect = [False] * 5 + [True, False]
        room = {"speakers": ["Ира"], "others": 1}
        adapter.room_snapshot.side_effect = [room, room, room, BrowserError("private"), room, room]
        presence = Mock()
        presence.observe.side_effect = [None, None, None, None, "meeting_ended"]
        recorder = Mock()
        recorder.position.side_effect = [0, .1, .4, 1.2, 1.4, 1.5, 1.7, 1.8]
        stream = io.StringIO()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.record_room(target, recorder, cli.Journal(stream), adapter,
                                             None, presence), ("meeting_ended", None))
        observations = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([(row["audio_s"], row["names"]) for row in observations
                          if row["event"] == "speaker_signal"],
                         [(.1, ["Ира"]), (1.2, ["Ира"]), (1.4, None), (1.5, ["Ира"]),
                          (1.7, None), (1.8, ["Ира"])])
        self.assertEqual([row["names"] for row in observations if row["event"] == "speakers"],
                         [["Ира"]])
        self.assertNotIn("Ира", out.getvalue())

    def test_meet_heartbeat_starts_again_after_read_failure(self):
        from playwright.sync_api import Error as BrowserError
        from unittest.mock import Mock

        target = Mock()
        target.loss.return_value = None
        target.leave_requested = False
        target.page.url = "https://fixture.invalid/room"
        adapter = Mock()
        adapter.ended.return_value = adapter.denied_in_room.return_value = False
        adapter.disconnected.return_value = False
        room = {"speakers": [" Ира "], "others": 1}
        adapter.room_snapshot.side_effect = [room, room, room, BrowserError("private"), room]
        presence = Mock()
        presence.observe.side_effect = [None, None, None, "meeting_ended"]
        recorder = Mock()
        recorder.position.side_effect = [0, .1, .1, .4, .4, 1.2, 1.2, 1.4, 1.5, 1.5]
        stream = io.StringIO()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.record_room(target, recorder, cli.Journal(stream), adapter,
                                             Mock(), presence), ("meeting_ended", None))
        observations = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([(row["audio_s"], row["names"]) for row in observations
                          if row["event"] == "speaker_signal"],
                         [(.1, ["Ира"]), (1.2, ["Ира"]), (1.4, None), (1.5, ["Ира"])])
        self.assertNotIn("Ира", out.getvalue())
