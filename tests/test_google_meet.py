import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import wave

from playwright.sync_api import Error as BrowserError, sync_playwright

from meetkeeper import __main__ as cli
from meetkeeper import google_meet

URL = "https://meet.google.com/tst-fixt-aaa"


class GoogleMeetCLI(unittest.TestCase):
    def test_links(self):
        for suffix in ("", "/", "?authuser=1"):
            self.assertEqual(google_meet.link(URL + suffix), URL + suffix)
        for url in (
            "http://meet.google.com/tst-fixt-aaa",
            "https://meet.google.com.evil/tst-fixt-aaa",
            "https://fixture@meet.google.com/tst-fixt-aaa",
            "https://meet.google.com:444/tst-fixt-aaa",
            "https://meet.google.com/tst-fixt-aaa/extra",
            "https://meet.google.com/invalid",
        ):
            with self.subTest(url=url), self.assertRaises(argparse.ArgumentTypeError):
                google_meet.link(url)

    def test_only_meet_uses_native_chrome_storage(self):
        for main, profile_name, url, ignored in (
            (google_meet.main, google_meet.PROFILE, URL,
             ["--mute-audio", "--password-store=basic", "--use-mock-keychain"]),
            (cli.main, "chrome", "https://telemost.yandex.ru/j/990", ["--mute-audio"]),
        ):
            with self.subTest(profile=profile_name), tempfile.TemporaryDirectory() as temp:
                profile = Path(temp, "meetkeeper", profile_name)
                profile.mkdir(parents=True)
                (profile / ".meetkeeper-ready").touch()
                pw = Mock()
                launch = pw.chromium.launch_persistent_context
                launch.side_effect = RuntimeError("Остановить тест на запуске Chrome.")
                with patch.dict(os.environ, XDG_DATA_HOME=temp), \
                        patch.object(cli.shutil, "which", return_value="/usr/bin/google-chrome"), \
                        patch.object(cli, "virtual_sink", return_value=nullcontext("test-sink")), \
                        patch.object(cli, "Recorder", return_value=nullcontext()), \
                        patch("playwright.sync_api.sync_playwright", return_value=nullcontext(pw)), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(main([url, "--output", str(Path(temp, "out"))]), 1)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args, (str(profile),))
                self.assertEqual(launch.call_args.kwargs["ignore_default_args"], ignored)

    def test_setup_marks_only_meet_profile(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_DATA_HOME=temp), \
                patch.object(cli.shutil, "which", return_value="/usr/bin/google-chrome"), \
                patch.object(google_meet, "setup") as setup:
            self.assertEqual(google_meet.main(["--setup"]), 0)
            profile = Path(temp, "meetkeeper", google_meet.PROFILE)
            setup.assert_called_once_with(profile, "/usr/bin/google-chrome")
            self.assertTrue((profile / ".meetkeeper-ready").is_file())
            self.assertFalse(Path(temp, "meetkeeper/chrome").exists())

    def test_caption_save_error_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            audio = folder / "audio.wav"
            audio.write_bytes(b"test audio")
            output = folder / "transcript.md"
            output.hardlink_to(audio)
            journal = Mock()
            captions = google_meet.Captions(folder, journal)
            captions.capture([("block", "Ира", "PRIVATE_CC_TOKEN")], 1)
            with self.assertRaises(ValueError):
                captions.finish(partial=False)
            with self.assertRaises(ValueError):
                captions.finish(partial=True)
            self.assertCountEqual(folder.glob("*"), [audio, output])
            self.assertEqual(output.read_bytes(), b"test audio")
            self.assertEqual(journal.event.call_args.args, ("transcript_error",))
            self.assertNotIn("PRIVATE_CC_TOKEN", str(journal.event.call_args))

    def test_caption_history_keeps_time_and_disambiguates_shifts(self):
        captions = google_meet.Captions(Path("."), Mock())
        captions.capture([("a", None, "исходный вариант")], 1.8)
        captions.capture([("a", "Ира", "в начале осталось два слова")], 3.2)
        captions.capture([("a", "Ира", "два слова и конец")], 4)
        captions.capture([("a", "Ира", "два слова и правка")], 5)
        captions.capture([("b", "Ира", "слово слово слово слово")], 5.5)
        captions.capture([("b", "Ира", "слово слово слово конец")], 6)
        captions.capture([("a", "Пётр", "")], 7)
        captions.capture([("a", "Пётр", "без склейки")], 8)
        self.assertEqual([(r.start, r.name, " ".join(r.prefix + r.window)) for r in captions.replies], [
            (1.8, "Ира", "в начале осталось два слова и правка"),
            (5.5, "Ира", "слово слово слово конец"),
            (8, "Пётр", "без склейки"),
        ])

    def test_new_anonymous_text_in_existing_caption_node_has_no_author(self):
        captions = google_meet.Captions(Path("."), Mock())
        captions.connected(0)
        captions.capture([("a", "Алиса", "Проверка новых данных")], 1)
        captions.capture([("a", None, "Проверка новых данных")], 2)
        captions.capture([("a", None, "Выкатываем новые релизы")], 3)
        self.assertEqual([(reply.name, reply.window) for reply in captions.replies], [
            ("Алиса", ["Проверка", "новых", "данных"]),
            (None, ["Выкатываем", "новые", "релизы"]),
        ])
        captions.capture([("a", "Борис", "Выкатываем новые релизы")], 4)
        self.assertEqual([reply.name for reply in captions.replies], ["Алиса", "Борис"])
        self.assertEqual([reply.start for reply in captions.replies], [1, 3])

    def test_caption_times_track_text_growth_not_empty_or_stale_snapshots(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            captions = google_meet.Captions(path, Mock())
            captions.connected(0.0)
            for observed, name, content in (
                (0.25, None, ""),
                (1.7, None, "Первая вторая"),
                (3.2, None, "Первая вторая третья"),
                (5.2, "Стенд", "Первая вторая третья четвёртая пятая"),
                (7, "Стенд", "Первая вторая третья четвёртая пятая"),
                (8, "Стенд", ""),
                (9, "Стенд", "Первая вторая третья четвёртая пятая"),
            ):
                captions.capture([("a", name, content)], observed)
            captions.close_connection(10)
            captions.finish(partial=False)
            reply, = json.loads((path / "captions.json").read_text())["replies"]
            self.assertEqual((reply["start"], reply["last_text_at"], reply["name"]), (1.7, 5.2, "Стенд"))
            self.assertEqual(reply["text"], "Первая вторая третья четвёртая пятая")

    def test_caption_final_snapshot_can_be_unavailable(self):
        captions = google_meet.Captions(Path("."), Mock())
        captions.capture([("a", "Ира", "собранная реплика")], 1)
        page = Mock()
        page.evaluate.side_effect = BrowserError("страница уже закрылась")
        with self.assertRaises(BrowserError):
            captions.read(page, 0, active=False)
        self.assertEqual(len(captions.replies), 1)
        self.assertEqual(captions.replies[0].window, ["собранная", "реплика"])

    def test_caption_snapshot_survives_interrupted_control_read(self):
        for error in (BrowserError("страница уже закрылась"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                captions = google_meet.Captions(Path("."), Mock())
                with patch.object(google_meet, "caption_switch", side_effect=error), \
                        self.assertRaises(type(error)):
                    captions.observe(Mock(), [("a", "Ира", "полученный текст")], 1, active=True)
                self.assertEqual(captions.replies[0].window, ["полученный", "текст"])

    def test_caption_state_is_unknown_if_toggle_disappears_during_read(self):
        on, off = Mock(), Mock()
        on.evaluate_all.return_value = ["false"]
        off.evaluate_all.return_value = []
        with patch.object(google_meet, "caption_action", side_effect=[on, off]), \
                patch.object(google_meet, "visible", return_value=[]):
            self.assertEqual(google_meet.caption_switch(Mock(), None), (None, None))


@unittest.skipUnless(os.environ.get("MEETKEEPER_TEST_AUDIO") == "1" and os.environ.get("PULSE_SERVER"),
                     "Требуется отдельный звуковой сервер и MEETKEEPER_TEST_AUDIO=1")
class GoogleMeetBrowser(unittest.TestCase):
    def run_room(self, scenario, reason, code=0, *, entered=True, interrupt=False,
                 participant_timeout="1.3", leave_grace="0.5", with_transcript=False,
                 after_caption=None):
        html = Path(__file__).with_name("google_meet.html").read_text(encoding="utf-8")
        open_context = cli.open_context
        opened = []
        room_messages = []

        def serve(route):
            parts = urlsplit(route.request.url)
            if route.request.resource_type == "document":
                opened.append(route.request.url)
            if parts.hostname == "meet.google.com" and parts.path == "/tst-fixt-aaa":
                route.fulfill(content_type="text/html", body=html.replace("SCENARIO", scenario))
            else:
                route.abort()

        def routed(*args, **kwargs):
            context = open_context(*args, **kwargs)
            context.route("**/*", serve)
            context.on("console", lambda message: room_messages.append(message.text))
            return context

        original_admitted = cli.Recorder.admitted

        def admitted(rec, path):
            origin = original_admitted(rec, path)
            if interrupt:
                os.kill(os.getpid(), signal.SIGTERM)
            return origin

        original_capture = google_meet.Captions.capture

        def capture(collector, blocks, observed):
            original_capture(collector, blocks, observed)
            if after_caption and collector.replies:
                after_caption()

        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_DATA_HOME=temp), \
                patch.object(cli, "open_context", routed), patch.object(cli.Recorder, "admitted", admitted), \
                patch.object(google_meet.Captions, "capture", capture), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            profile = Path(temp, "meetkeeper", google_meet.PROFILE)
            profile.mkdir(parents=True)
            (profile / ".meetkeeper-ready").touch()
            output = Path(temp, "out")
            result = google_meet.main([
                URL, "--output", str(output), "--admission-timeout", "1.2",
                "--participant-timeout", participant_timeout, "--leave-grace", leave_grace,
            ])
            self.assertEqual(opened, [URL], stdout.getvalue() + stderr.getvalue())
            folder, = output.iterdir()
            log = (folder / "events.jsonl").read_text(encoding="utf-8")
            events = [json.loads(row) for row in log.splitlines()]
            self.assertEqual(result, code, stdout.getvalue() + stderr.getvalue() + log)
            self.assertEqual(events[-1]["reason"], reason)
            self.assertNotIn(URL, log + stdout.getvalue() + stderr.getvalue())
            self.assertNotIn("PRIVATE_CC_TOKEN", log + stdout.getvalue() + stderr.getvalue())
            audio = folder / "audio.wav"
            if entered:
                with wave.open(str(audio)) as wav:
                    self.assertGreater(wav.getnframes(), 0)
                    self.assertEqual(wav.getframerate(), 48000)
                    self.assertEqual(wav.getnchannels(), 1)
                    self.assertEqual(events[-1]["audio_s"], wav.getnframes() / wav.getframerate())
                    self.pcm = wav.readframes(wav.getnframes())
            else:
                self.assertFalse(audio.exists())
                self.assertFalse((folder / "transcript.md").exists())
                self.assertTrue(all(e["audio_s"] is None for e in events))
                self.assertNotIn("entered", [e["event"] for e in events])
            if entered and (folder / "captions.json").exists():
                self.caption_data = json.loads((folder / "captions.json").read_text())
            if with_transcript:
                return events, (folder / "transcript.md").read_text(encoding="utf-8"), room_messages
            return events, stderr.getvalue()

    def test_direct_and_lobby(self):
        for scenario in ("direct", "ru-direct", "ru-lobby", "late-device"):
            with self.subTest(scenario=scenario):
                events, transcript, _ = self.run_room(scenario, "meeting_ended", with_transcript=True)
                kinds = [e["event"] for e in events]
                expected = ["prepared", "join_requested"]
                if scenario == "ru-lobby":
                    expected.append("waiting_admission")
                self.assertEqual(kinds[:len(expected) + 1], expected + ["entered"])
                self.assertTrue(all(e["audio_s"] is None for e in events[:len(expected)]))
                self.assertEqual(transcript, google_meet.CC_UNAVAILABLE + "\n")

    def test_ambiguous_admission(self):
        for scenario in ("toolbar", "hidden-tile", "hidden-count", "transparent-tile", "stale-lobby",
                         "stale-preview", "offscreen-grid", "clipped-grid", "expired"):
            with self.subTest(scenario=scenario):
                events, _ = self.run_room(scenario, "admission_timeout", 2, entered=False)
                if scenario in {"offscreen-grid", "clipped-grid"}:
                    self.assertIn("waiting_admission", [event["event"] for event in events])

    def test_denial(self):
        self.run_room("denied", "admission_denied", 2, entered=False)

    def test_localized_denial_before_join(self):
        events, stderr = self.run_room("ru-denied-before", "admission_denied", 2, entered=False)
        self.assertEqual([event["event"] for event in events], ["stopped"])
        self.assertIn("приглашён ли аккаунт бота", stderr)

    def test_consent(self):
        for scenario in ("consent-before", "consent-after"):
            with self.subTest(scenario=scenario):
                events, stderr = self.run_room(scenario, "admission_needs_manual", 2, entered=False)
                self.assertEqual("join_requested" in [e["event"] for e in events], scenario == "consent-after")
                self.assertIn("ручного действия", stderr)

    def test_missing_device_and_auth(self):
        for scenario, diagnostic in (("unknown-device", "events.jsonl"), ("auth", "--setup")):
            with self.subTest(scenario=scenario):
                events, stderr = self.run_room(scenario, "error", 1, entered=False)
                self.assertNotIn("join_requested", [e["event"] for e in events])
                self.assertIn(diagnostic, stderr)

    def test_presence(self):
        events, _ = self.run_room("ru-roster", "participants_left", participant_timeout="3.0", leave_grace="1.0")
        others = [e["others"] for e in events if e["event"] == "participants"]
        self.assertEqual(others, [None, 1, 0, None, 0, 1, 0, None, 0, 1, 0])

    def test_presence_roster_badges(self):
        events, _ = self.run_room("ru-roster-badge", "meeting_ended", participant_timeout="3.0")
        others = [e["others"] for e in events if e["event"] == "participants"]
        self.assertEqual(others, [
            None, 1, 2, None, 2, None, 2, None, 1, None, 1, None, 1, None, 1, 2, None, 2,
        ])

    def test_first_participant_timeout(self):
        for scenario, reason in (("participant-timeout", "participants_timeout"),
                                 ("participant-unknown", "participants_unknown")):
            with self.subTest(scenario=scenario):
                self.run_room(scenario, reason, 2)

    def test_manual_stop(self):
        self.run_room("hold", "manual_stop", interrupt=True)

    def test_two_speaker_signals(self):
        events, _ = self.run_room("signals", "meeting_ended")
        names = [e["names"] for e in events if e["event"] == "speakers"]
        expected = [[], ["Ира"], ["Ира", "Ира"], [None], None, ["Пётр (телефон)"], []]
        self.assertIn(names, (expected, expected + [None]))
        self.assertEqual([reply["name"] for reply in self.caption_data["replies"]], ["Ира", "Ира", "Пётр"])

    def test_caption_controls(self):
        for mode, status, expected in (
            ("enabled", google_meet.CC_SILENT, []),
            ("pressed", google_meet.CC_SILENT, []),
            ("labelledby", google_meet.CC_SILENT, ["cc-toggle-click"]),
            ("conflict", google_meet.CC_SILENT, []),
            ("ambiguous", google_meet.CC_UNAVAILABLE, []),
            ("language", google_meet.CC_SETUP, []),
            ("settings", google_meet.CC_SILENT, [
                "cc-toggle-click", "live-cc-selected", "cc-settings-closed",
            ]),
            ("bad-dialog", google_meet.CC_SETUP, ["cc-toggle-click"]),
            ("unrelated-dialog", google_meet.CC_SILENT, ["cc-toggle-click"]),
        ):
            with self.subTest(mode=mode):
                events, transcript, messages = self.run_room(f"cc-{mode}", "meeting_ended", with_transcript=True)
                self.assertEqual(transcript, status + "\n", repr((messages, events)))
                self.assertEqual(messages, expected)

    def test_caption_hover_controls(self):
        for mode, status, hovered, clicked, final_stage in (
            ("name", google_meet.CC_SILENT, True, True, "enabled"),
            ("linked", google_meet.CC_SILENT, True, True, "enabled"),
            ("unlinked", google_meet.CC_UNAVAILABLE, True, False, "action_missing"),
            ("checked", google_meet.CC_SILENT, True, False, "enabled"),
            ("split", google_meet.CC_UNAVAILABLE, False, False, "action_missing"),
        ):
            with self.subTest(mode=mode):
                events, transcript, messages = self.run_room(
                    f"cc-hover-{mode}", "meeting_ended", with_transcript=True,
                )
                activation = [e for e in events if e["event"] == "captions_activation"]
                diagnostics = repr((activation, messages))
                self.assertEqual(transcript, status + "\n", diagnostics)
                self.assertEqual(
                    messages, ["cc-panel-hover"] * hovered + ["cc-toggle-click"] * clicked, diagnostics,
                )
                expected = ["panel_found", "hovered"] * hovered
                if clicked:
                    expected.extend(["action_found", "click_attempted", "clicked"])
                self.assertEqual([e["stage"] for e in activation], expected + [final_stage], diagnostics)
                entered = next(e for e in events if e["event"] == "entered")
                self.assertLess(events.index(entered), events.index(activation[0]))

    def test_caption_hover_controls_rechecks_linked_hint(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            page.set_content("""
                <button role="menuitem" aria-describedby="hint">CC</button>
                <span id="hint" role="tooltip" hidden>Turn on captions (c)</span>
            """)
            enabled, action = google_meet.caption_switch(page, None)
            self.assertIs(enabled, False)
            self.assertIsNotNone(action)
            page.locator("#hint").evaluate("el => el.textContent = 'Translated captions'")
            self.assertEqual(action.count(), 0)
            browser.close()

    def test_caption_shortcut_and_named_region_through_cli(self):
        events, transcript, messages = self.run_room(
            "cc-shortcut-off", "meeting_ended", with_transcript=True,
        )
        self.assertEqual(messages, ["cc-shortcut"])
        self.assertEqual([e["event"] for e in events[:4]],
                         ["prepared", "join_requested", "waiting_admission", "entered"])
        activation = [e for e in events if e["event"] == "captions_activation"]
        self.assertEqual([e["stage"] for e in activation], ["action_found", "shortcut_attempted", "enabled"])
        self.assertGreater(activation[1]["audio_s"], events[3]["audio_s"])
        first_caption = self.caption_data["replies"][0]["start"]
        self.assertLess(activation[-1]["audio_s"], first_caption)
        self.assertEqual([row.split("] ", 1)[1] for row in transcript.splitlines()[::2]], [
            "Ира — Meeting ended", "Ира — Meeting ended", "Пётр — После API",
        ])
        self.assertEqual(events[-2]["replies"], 3)

        events, transcript, messages = self.run_room(
            "cc-shortcut-enabled", "meeting_ended", with_transcript=True,
        )
        self.assertEqual(messages, [])
        self.assertEqual(transcript, google_meet.CC_SILENT + "\n")
        self.assertEqual([e["stage"] for e in events if e["event"] == "captions_activation"], ["enabled"])

    def test_caption_retry_recovers_named_region_through_cli(self):
        for mode, second_message, second_stage in (
            ("direct", "cc-toggle-click", "click_attempted"),
            ("key", "cc-shortcut", "shortcut_attempted"),
        ):
            with self.subTest(mode=mode):
                events, transcript, messages = self.run_room(
                    f"cc-shortcut-retry-{mode}", "meeting_ended", with_transcript=True,
                )
                self.assertEqual(messages, ["cc-shortcut", "cc-panel-hover", second_message])
                activation = [e for e in events if e["event"] == "captions_activation"]
                commands = [e for e in activation if e["stage"] in ("click_attempted", "shortcut_attempted")]
                self.assertEqual([(e["stage"], e["attempt"]) for e in commands],
                                 [("shortcut_attempted", 1), (second_stage, 2)])
                self.assertGreaterEqual(commands[1]["audio_s"] - commands[0]["audio_s"], 2.0)
                self.assertEqual([(e["attempt"], e["reason"]) for e in activation if e["stage"] == "unconfirmed"],
                                 [(1, "confirmation_timeout")])
                self.assertEqual(activation[-1]["stage"], "enabled")
                self.assertIn("Ира — Meeting ended", transcript)
                self.assertEqual(self.caption_data["replies"][0]["name"], "Ира")

    def test_caption_retry_guards_after_first_command(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        panel = '<button aria-label="Captions and translation" aria-pressed="false">CC</button>'
        with sync_playwright() as pw, patch.object(google_meet, "time") as clock:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            for case, changed in (
                ("unknown", panel.replace(' aria-pressed="false"', '')),
                ("duplicates", panel + '<button>Turn on captions</button>' * 2),
                ("focus", panel + '<textarea autofocus></textarea>'),
                ("dialog", panel + '<div role="dialog">Диалог</div>'),
                ("settings", panel + '<button>Caption language: English</button>'),
                ("inactive", panel + '<button>Turn on captions</button>'),
                ("late_on", panel.replace('="false"', '="true"') + '<button>Turn on captions</button>'),
                ("on_at_deadline", panel.replace('="false"', '="true"')),
            ):
                with self.subTest(case=case):
                    page.set_content(panel)
                    collector = google_meet.Captions(Path("."), Mock())
                    clock.monotonic.return_value = 10.0
                    collector.observe(page, None, 1, active=True)
                    self.assertEqual(collector.activation_commands, 1)
                    clock.monotonic.return_value = 11.9
                    collector.observe(page, None, 50, active=True)
                    self.assertEqual(collector.activation_commands, 1)
                    page.set_content(changed)
                    if case == "focus":
                        page.locator("textarea").focus()
                    if case == "late_on":
                        collector.observe(page, None, 51, active=True)
                        page.set_content(panel)
                    clock.monotonic.return_value = 12.0
                    for observed in (52, 53):
                        collector.observe(page, None, observed, active=case != "inactive")
                    self.assertEqual(collector.activation_commands, 1)
                    confirmed = case in {"late_on", "on_at_deadline"}
                    self.assertEqual(collector.activation_confirmed, confirmed)
                    self.assertEqual("unconfirmed" in collector.activation_stages, not confirmed)
            browser.close()

    def test_caption_retry_counts_timed_out_clicks(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        with sync_playwright() as pw, patch.object(google_meet, "time") as clock, \
                patch.object(google_meet, "click_caption", return_value=False) as click:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            page.set_content('<button>Turn on captions</button>')
            collector = google_meet.Captions(Path("."), Mock())
            for now in (10, 11.9, 12, 14, 16):
                clock.monotonic.return_value = now
                collector.observe(page, None, now, active=True)
            self.assertEqual(click.call_count, 2)
            self.assertEqual(collector.activation_commands, 2)
            self.assertNotIn("clicked", collector.activation_stages)
            self.assertIsNone(collector.confirmation_deadline)
            browser.close()

    def test_caption_mixed_panels_keep_enabled_state(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        old_panel = '<button aria-label="Captions and translation" aria-pressed="false">CC</button>'
        with sync_playwright() as pw, patch.object(google_meet, "time") as clock:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            page.set_content(old_panel)
            page.evaluate("""() => {
                document.addEventListener('keydown', event => {
                    if (event.key !== 'c') return;
                    const panel = document.querySelector('[data-tooltip]');
                    if (panel) {
                        panel.setAttribute('aria-pressed', 'false');
                    } else {
                        document.body.insertAdjacentHTML('beforeend',
                            '<button data-tooltip="Captions and translation" aria-pressed="true">CC</button>');
                    }
                });
            }""")
            collector = google_meet.Captions(Path("."), Mock())
            clock.monotonic.return_value = 10
            collector.observe(page, None, 1, active=True)
            clock.monotonic.return_value = 12
            collector.observe(page, None, 3, active=True)
            self.assertEqual(collector.activation_commands, 1)
            self.assertTrue(collector.activation_confirmed)
            self.assertNotIn("unconfirmed", collector.activation_stages)
            self.assertEqual(page.locator("[data-tooltip]").get_attribute("aria-pressed"), "true")

            for label_type in ("aria-label", "data-tooltip"):
                with self.subTest(label_type=label_type):
                    page.set_content(old_panel +
                                     f'<button {label_type}="Captions and translation" aria-pressed="true">CC</button>'
                                     '<button onclick="this.remove()">Turn on captions</button>')
                    collector = google_meet.Captions(Path("."), Mock())
                    collector.observe(page, None, 1, active=True)
                    self.assertTrue(collector.activation_confirmed)
                    self.assertEqual(collector.activation_commands, 0)
                    self.assertEqual(page.get_by_role("button", name="Turn on captions").count(), 1)
            browser.close()

    def test_caption_retry_exhaustion_late_block_and_reconnect(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        panel = '<button aria-label="Captions and translation" aria-pressed="false">CC</button>'
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as temp, \
                patch.object(google_meet, "time") as clock:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=panel))
            page.goto(URL)
            folder = Path(temp)
            collector = google_meet.Captions(folder, Mock())
            collector.connected(0)
            clock.monotonic.return_value = 10
            collector.read(page, 1, active=True)
            clock.monotonic.return_value = 12
            collector.read(page, 3, active=True)
            self.assertEqual(collector.activation_commands, 1)
            collector.read(page, 3.2, active=True)
            clock.monotonic.return_value = 14
            collector.read(page, 5.2, active=True)
            collector.read(page, 6, active=True)
            self.assertEqual(collector.activation_commands, 2)

            page.set_content(panel + '<div jsname="tgaKEf"><div jsname="YSxPC">'
                             '<span jsname="r4nke">Стенд</span><span jsname="bVV8Bd">Поздний блок</span>'
                             '</div></div>')
            collector.read(page, 7, active=True)
            self.assertTrue(collector.activation_confirmed)
            collector.close_connection(8)
            page.set_content(panel)
            collector.connected(9)
            collector.read(page, 10, active=True)
            self.assertEqual(collector.activation_commands, 1)
            self.assertFalse(collector.activation_confirmed)
            collector.close_connection(11)
            collector.close_connection(11)
            collector.finish(partial=False)
            activations = [call.kwargs for call in collector.journal.event.call_args_list
                           if call.args == ("captions_activation",)]
            self.assertEqual([e for e in activations if e["stage"] == "unconfirmed"], [
                dict(stage="unconfirmed", attempt=1, reason="confirmation_timeout"),
                dict(stage="unconfirmed", attempt=2, reason="confirmation_timeout"),
                dict(stage="unconfirmed", attempt=1, reason="connection_ended"),
            ])
            self.assertEqual([e["attempt"] for e in activations if e["stage"] == "shortcut_attempted"], [1, 2, 1])
            self.assertNotIn("Поздний блок", str(activations))
            self.assertIn("Стенд — Поздний блок", (folder / "transcript.md").read_text())
            data = json.loads((folder / "captions.json").read_text())
            self.assertEqual([(r["name"], r["connection"]) for r in data["replies"]], [("Стенд", 0)])
            self.assertEqual([(c["start"], c["end"]) for c in data["connections"]], [(0, 8), (9, 11)])
            browser.close()

    def test_caption_shortcut_guards_and_direct_priority(self):
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        self.assertIsNotNone(chrome)
        panel = '<button aria-label="Captions and translation" aria-pressed="false">CC</button>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            for content, editor in (
                (panel.replace(' aria-pressed="false"', ''), None),
                (panel * 2, None),
                (panel + '<button data-tooltip="Captions and translation" aria-pressed="false">CC</button>', None),
                (panel + '<div role="dialog">Диалог</div>', None),
                (panel + '<textarea></textarea>', 'textarea'),
                (panel + '<div contenteditable>Черновик</div>', '[contenteditable]'),
                (panel.replace('<button ', '<button disabled '), None),
                ('<button title="Captions and translation" aria-pressed="false">CC</button>', None),
                (panel + '<button>Turn on captions</button>' * 2, None),
            ):
                with self.subTest(content=content):
                    page.set_content(content)
                    page.evaluate("() => { window.onkeydown = () => { document.body.dataset.key = 'pressed'; }; }")
                    if editor:
                        page.locator(editor).focus()
                    collector = google_meet.Captions(Path("."), Mock())
                    collector.observe(page, None, 1, active=True)
                    self.assertEqual(collector.activation_commands, 0)
                    self.assertIsNone(page.locator("body").get_attribute("data-key"))
            page.set_content(panel)
            page.evaluate("() => { window.onkeydown = () => { window.keyCount = (window.keyCount || 0) + 1; }; }")
            collector = google_meet.Captions(Path("."), Mock())
            collector.observe(page, None, 1, active=True)
            collector.observe(page, None, 2, active=True)
            self.assertEqual(page.evaluate("window.keyCount"), 1)

            page.set_content(panel + '<button onclick="this.remove()">Turn on captions</button>')
            page.evaluate("() => { window.onkeydown = () => { document.body.dataset.key = 'pressed'; }; }")
            collector = google_meet.Captions(Path("."), Mock())
            collector.observe(page, None, 1, active=True)
            collector.observe(page, None, 2, active=True)
            self.assertIn("clicked", collector.activation_stages)
            self.assertNotIn("shortcut_attempted", collector.activation_stages)
            self.assertIsNone(page.locator("body").get_attribute("data-key"))
            browser.close()

    def test_caption_history_end_to_end(self):
        events, transcript, messages = self.run_room("cc-history", "meeting_ended", with_transcript=True)
        self.assertEqual(messages, ["cc-toggle-click"])
        self.assertEqual([event["event"] for event in events[:4]],
                         ["prepared", "join_requested", "waiting_admission", "entered"])
        rows = transcript.splitlines()[::2]
        self.assertEqual([row.split("] ", 1)[1] for row in rows], [
            r"Ира \[К\] — Первая правка \*API\* \<тест\>",
            r"Ира \[К\] — Первая правка \*API\* \<тест\>",
            "Пётр — начало фразы и важные слова уточнили здесь",
            "Ира — Последняя реплика",
        ])
        self.assertEqual(sorted(row[:7] for row in rows), [row[:7] for row in rows])
        first_caption = self.caption_data["replies"][0]
        self.assertLess(events[3]["audio_s"], first_caption["start"])
        self.assertEqual(first_caption["name"], "Ира [К]")
        self.assertGreater(first_caption["last_text_at"], first_caption["start"])
        self.assertGreater(self.caption_data["connections"][0]["end"] - first_caption["last_text_at"], 1)
        self.assertEqual(events[-2]["replies"], 4)

    def test_caption_partial_on_signal_or_page_error(self):
        def signal_stop():
            os.kill(os.getpid(), signal.SIGTERM)

        original_switch = google_meet.caption_switch

        failed = False

        def fail_first_control_read(page, blocks):
            nonlocal failed
            if not failed and blocks and any(text for _, _, text in blocks):
                failed = True
                raise BrowserError("PRIVATE_CC_TOKEN")
            return original_switch(page, blocks)

        events, transcript, _ = self.run_room("cc-history", "manual_stop", with_transcript=True,
                                               after_caption=signal_stop)
        self.assertEqual(events[-2]["status"], google_meet.CC_PARTIAL)
        self.assertIn("PRIVATE\\_CC\\_TOKEN", transcript)
        with patch.object(google_meet, "caption_switch", side_effect=fail_first_control_read):
            events, transcript, _ = self.run_room("cc-history", "meeting_ended", with_transcript=True)
        self.assertEqual(events[-2]["status"], google_meet.CC_PARTIAL)
        self.assertIn("Последняя реплика", transcript)
        failures = [event for event in events if event["event"] == "captions_read_failed"]
        self.assertEqual(len(failures), 1)
        failure, = failures
        self.assertEqual((failure["phase"], failure["target"], failure["room_ok"]),
                         ("captions", "available", True))
        self.assertNotIn("reconnect_started", {event["event"] for event in events})
        midpoint = int(failure["audio_s"] * 48000) * 2
        self.assertTrue(any(self.pcm[max(0, midpoint - 9600):midpoint]))
        self.assertTrue(any(self.pcm[midpoint:midpoint + 9600]))


    def test_reused_caption_node_keeps_both_replies_and_late_name(self):
        _, transcript, _ = self.run_room("cc-reused", "meeting_ended", with_transcript=True)
        self.assertEqual([line.split("] ", 1)[1] for line in transcript.splitlines()[::2]], [
            "Алиса — Проверка новых данных",
            "Борис — Выкатываем новые релизы",
        ])
        self.assertEqual([(reply["name"], reply["text"]) for reply in self.caption_data["replies"]], [
            ("Алиса", "Проверка новых данных"),
            ("Борис", "Выкатываем новые релизы"),
        ])

    def test_signal_while_closing_target_preserves_collected_captions(self):
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(stop_signal=stop_signal):
                def interrupted_close(target):
                    os.kill(os.getpid(), stop_signal)

                with patch.object(cli.Target, "close", interrupted_close):
                    events, transcript, _ = self.run_room("cc-reused", "manual_stop", with_transcript=True)
                self.assertIn("Алиса — Проверка новых данных", transcript)
                self.assertIn("Борис — Выкатываем новые релизы", transcript)
                self.assertEqual([reply["name"] for reply in self.caption_data["replies"]], ["Алиса", "Борис"])
                self.assertTrue(events[-2]["partial"])
                self.assertNotIn("reconnect_started", {event["event"] for event in events})
