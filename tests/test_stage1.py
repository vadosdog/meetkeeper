import argparse
import io
import json
import os
import shutil
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit
import unittest
from unittest.mock import patch
import wave

from meetkeeper import __main__ as cli
from meetkeeper import audio
from meetkeeper.telemost import Presence, room_snapshot


class States(unittest.TestCase):
    def test_pactl_next_to_python_without_activation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            bin_dir = path / "bin"
            bin_dir.mkdir()
            executable = bin_dir / "pactl"
            executable.write_text('#!/bin/sh\nprintf "%s\\n" "$1"\n', encoding="utf-8")
            executable.chmod(0o700)

            with patch.dict(os.environ, PATH=str(path)), patch.object(audio.sys, "executable", str(bin_dir / "python")):
                self.assertEqual(audio.pactl("get-default-sink"), "get-default-sink")

    def test_unknown_resets_grace_without_reporting_departure(self):
        p = Presence(0, 10, 4)
        for t, count in [(0, 1), (10, 0), (15, None), (18, 0)]:
            self.assertIsNone(p.observe(count, t))
        self.assertEqual(p.observe(0, 22), 'participants_left')

    def test_unknown_roster_at_deadline(self):
        self.assertEqual(Presence(0, 1, 1).observe(None, 1), 'participants_unknown')

    def test_telemost_shares_grace_between_zero_and_unknown(self):
        for absent in (0, None):
            with self.subTest(absent=absent):
                p = Presence(0, 10, 4, leave_on_unknown=True)
                self.assertIsNone(p.observe(1, 0))
                self.assertIsNone(p.observe(absent, 1))
                other_absent = None if absent == 0 else 0
                self.assertIsNone(p.observe(other_absent, 4))
                self.assertEqual(p.observe(other_absent, 5), 'participants_left')

    def test_telemost_positive_resets_grace(self):
        p = Presence(0, 10, 4, leave_on_unknown=True)
        for t, count in [(0, 1), (1, None), (4, 2), (5, 0), (8, None)]:
            self.assertIsNone(p.observe(count, t))
        self.assertEqual(p.observe(None, 9), 'participants_left')

    def test_telemost_first_participant_deadline(self):
        for count, reason in [(0, 'participants_timeout'), (None, 'participants_unknown')]:
            with self.subTest(count=count):
                p = Presence(0, 10, 1, leave_on_unknown=True)
                self.assertIsNone(p.observe(count, 0))
                self.assertIsNone(p.observe(count, 9))
                self.assertEqual(p.observe(count, 10), reason)

    def test_links(self):
        for url in ['https://telemost.yandex.ru.evil/j/990', 'http://telemost.yandex.ru/j/990',
                    'https://fixture@telemost.yandex.ru/j/990']:
            with self.assertRaises(argparse.ArgumentTypeError):
                cli.link(url)
        for url in ('https://telemost.yandex.ru/j/990?source=mail',
                    'https://telemost.360.yandex.ru/private-join/991'):
            self.assertEqual(cli.link(url), url)

    def test_damaged_wav_reports_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, 'audio.wav')
            path.write_bytes(b'')
            stream = io.StringIO()
            journal = cli.Journal(stream)
            with self.assertRaisesRegex(RuntimeError, 'длительность'), cli.logged_run(journal, path):
                journal.reason = 'meeting_ended'
            events = [json.loads(row) for row in stream.getvalue().splitlines()]
            self.assertEqual(events[0]['code'], 'wav_read_failed')
            self.assertEqual(events[-1]['reason'], 'error')

    def test_busy_profile(self):
        with tempfile.TemporaryDirectory() as temp, cli.profile_lock(Path(temp)):
            with self.assertRaisesRegex(RuntimeError, 'Профиль занят'), cli.profile_lock(Path(temp)):
                pass


class SpeakerTiles(unittest.TestCase):
    def test_nested_selectors_same_name_distinct_tiles_and_ambiguous_owner(self):
        from playwright.sync_api import sync_playwright

        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        if chrome is None:
            self.skipTest("Требуется Chrome")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome)
            page = browser.new_page()
            new_tile = """
                <div class="rootStroke_x">
                    <div class="avatarWithNameBlock_x Participant_dominant_x">
                        <span class="TextName_x" title="Ира" hidden></span>
                    </div>
                </div>
            """
            old_tile = """
                <div class="Participant_dominant_x">
                    <div class="Participant__inner_x">
                        <span class="TextName_x" title="Ира" hidden></span>
                    </div>
                </div>
            """
            for markup, names in (
                (new_tile, ["Ира"]),
                (new_tile + old_tile, ["Ира", "Ира"]),
                (f'<div class="rootStroke_x">{old_tile}</div>', [None, "Ира"]),
                ('<div class="rootStroke_x"><div class="Participant_dominant_x">'
                 '<span class="TextName_x" title="Ира" hidden></span></div></div>', ["Ира"]),
            ):
                with self.subTest(names=names):
                    page.set_content(markup)
                    self.assertEqual(room_snapshot(page), {"others": None, "speakers": names})
            browser.close()


@unittest.skipUnless(os.environ.get('MEETKEEPER_TEST_AUDIO') == '1' and os.environ.get('PULSE_SERVER'),
                     'Требуется отдельный звуковой сервер и MEETKEEPER_TEST_AUDIO=1')
class BrowserAudio(unittest.TestCase):
    def run_room(self, scenario, expected, code=0, signal_stop=False, kill_recorder=False,
                 fallback=False, delay_cleanup=False, leave_grace='0.25'):
        html = Path(__file__).with_name('telemost.html').read_text().replace('SCENARIO', scenario)
        open_context = cli.open_context
        paths = []
        public = '/j/990'
        private = '/private-join/990'
        def serve(route):
            path = urlsplit(route.request.url).path
            if route.request.resource_type == 'document':
                paths.append(path)
            body = html if path == (private if fallback else public) else '<main>Оболочка</main>'
            route.fulfill(content_type='text/html', body=body)

        def routed(*args, **kwargs):
            context = open_context(*args, **kwargs)
            context.route('**/*', serve)
            return context

        admitted = cli.Recorder.admitted
        def at_admission(rec, path):
            origin = admitted(rec, path)
            if signal_stop:
                import signal
                os.kill(os.getpid(), signal.SIGTERM)
            if kill_recorder:
                rec.proc.kill()
                rec.proc.wait()
            return origin

        close = cli.Recorder.__exit__
        def close_recorder(*args):
            close(*args)
            if delay_cleanup:
                time.sleep(0.7)

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_DATA_HOME=temp), \
                patch.object(cli, 'open_context', routed), patch.object(cli.Recorder, 'admitted', at_admission), \
                patch.object(cli.Recorder, '__exit__', close_recorder):
            profile = Path(temp, 'meetkeeper/chrome')
            profile.mkdir(parents=True)
            (profile / '.meetkeeper-ready').touch()
            output = Path(temp, 'out')
            result = cli.main(['https://telemost.yandex.ru/j/990', '--output', str(output),
                               '--admission-timeout', '1.8', '--participant-timeout', '2',
                               '--leave-grace', leave_grace])
            self.assertEqual(paths, [public, private] if fallback else [public])
            self.assertEqual(result, code)
            folder, = output.iterdir()
            events = [json.loads(row) for row in (folder / 'events.jsonl').read_text().splitlines()]
            self.assertEqual(events[-1]['reason'], expected)
            audio = folder / 'audio.wav'
            if expected == 'admission_timeout' or scenario == 'unknown-device':
                self.assertFalse(audio.exists())
                self.assertIsNone(events[-1]['audio_s'])
            else:
                with wave.open(str(audio)) as wav:
                    self.assertGreater(wav.getnframes(), 0)
                    self.assertEqual(wav.getframerate(), 48000)
                    self.assertEqual(events[-1]['audio_s'], wav.getnframes() / wav.getframerate())
            return events

    def test_room(self):
        events = self.run_room('ordinary', 'participants_left', leave_grace='1')
        self.assertIn('waiting_admission', [e['event'] for e in events])
        self.assertEqual([e['names'] for e in events if e['event'] == 'speakers'],
                         [[], ['Ира'], ['Ира', 'Пётр'], ['Пётр'], [None], [], ['Ира (с телефона)'], []])
        self.assertEqual([e['others'] for e in events if e['event'] == 'participants'],
                         [0, 2, None, 0, 1, 0])
        entered = next(e for e in events if e['event'] == 'entered')
        self.assertGreaterEqual(entered['audio_s'], 0)

    def test_room_unknown_after_positive(self):
        grace = 0.6
        events = self.run_room('participant-unknown-after-positive', 'participants_left',
                               leave_grace=str(grace))
        observations = [e for e in events if e['event'] == 'participants']
        self.assertEqual([e['others'] for e in observations], [1, None])
        self.assertEqual(events[-1]['event'], 'stopped')
        self.assertGreaterEqual(events[-1]['elapsed_s'] - observations[-1]['elapsed_s'], grace - 0.001)
        self.assertGreaterEqual(events[-1]['audio_s'] - observations[-1]['audio_s'], grace - 0.1)

    def test_toolbar_without_room(self):
        events = self.run_room('toolbar-only', 'admission_timeout', 2)
        self.assertNotIn('entered', [e['event'] for e in events])

    def test_toolbar_with_hidden_counter(self):
        for scenario in ('hidden-counter-parent', 'hidden-counter-badge',
                         'invisible-counter-badge', 'transparent-counter-parent'):
            with self.subTest(scenario=scenario):
                events = self.run_room(scenario, 'admission_timeout', 2)
                self.assertNotIn('entered', [e['event'] for e in events])

    def test_private_fallback_after_public_shell(self):
        self.run_room('ended', 'meeting_ended', fallback=True)

    def test_cleanup_delay(self):
        events = self.run_room('ended', 'meeting_ended', delay_cleanup=True)
        entered = next(e for e in events if e['event'] == 'entered')
        origin = entered['elapsed_s'] - entered['audio_s']
        self.assertGreater(events[-1]['elapsed_s'] - origin - events[-1]['audio_s'], 0.6)

    def test_bad_device(self):
        events = self.run_room('unknown-device', 'error', 1)
        self.assertNotIn('join_requested', [e['event'] for e in events])

    def test_admission_timeout(self):
        self.run_room('admission-timeout', 'admission_timeout', 2)

    def test_participant_timeout(self):
        self.run_room('participant-timeout', 'participants_timeout', 2)

    def test_ended(self):
        self.run_room('ended', 'meeting_ended')

    def test_manual(self):
        self.run_room('hold', 'manual_stop', signal_stop=True)

    def test_recorder_failure(self):
        self.run_room('hold', 'error', 1, kill_recorder=True)
