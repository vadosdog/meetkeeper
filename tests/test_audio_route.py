import array
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid
import wave

from meetkeeper import audio
from meetkeeper.__main__ import open_context
from meetkeeper.telegram_jobs import has_audio


def stream(kind, tag, *, linked=False):
    return next((row for row in audio.pulse_objects(kind)
                 if row["properties"].get("meetkeeper.session") == tag
                 and (not linked or row.get("sink", row.get("source")) not in {-1, 4294967295})), None)


def wait_for(predicate):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if result := predicate():
            return result
        time.sleep(0.03)
    raise AssertionError("Состояние аудиопотока не подтвердилось")


def amplitude(pcm, hz):
    phases = [2 * math.pi * hz * index / 48000 for index in range(len(pcm))]
    return 2 * math.hypot(sum(sample * math.cos(phase) for sample, phase in zip(pcm, phases)),
                          sum(sample * math.sin(phase) for sample, phase in zip(pcm, phases))) / len(pcm)


@unittest.skipUnless(os.environ.get("MEETKEEPER_TEST_AUDIO") == "1" and os.environ.get("PULSE_SERVER"),
                     "Нужны Xvfb и временный Pulse-сервер")
class Routes(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = "work_" + uuid.uuid4().hex
        module = audio.pactl("load-module", "module-null-sink", f"sink_name={self.work}", "rate=48000")
        self.addCleanup(audio.pactl, "unload-module", module)

    def test_pins_both_streams_with_tones(self):
        from playwright.sync_api import sync_playwright

        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        original_sink = audio.pactl("get-default-sink")
        original_source = audio.pactl("get-default-source")
        with audio.virtual_sink() as sink, sync_playwright() as pw:
            profile = self.temp / "profile"
            work_wav = self.temp / "work.wav"
            capture = subprocess.Popen([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "pulse", "-sample_rate", "48000",
                "-i", self.work + ".monitor", "-t", "1.5", "-ac", "1", str(work_wav)])
            desktop = subprocess.Popen([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi",
                "-i", "sine=frequency=1300:sample_rate=48000", "-f", "pulse", "-device", self.work, "control"])
            try:
                with audio.Recorder(sink, profile) as recorder:
                    out = self.temp / "audio.wav"
                    recorder.admitted(out)

                    def start_tone(page):
                        page.evaluate("""() => {
                            window.tone = new AudioContext();
                            const oscillator = tone.createOscillator();
                            const gain = tone.createGain();
                            gain.gain.value = 0.1;
                            oscillator.frequency.value = 700;
                            oscillator.connect(gain).connect(tone.destination);
                            oscillator.start();
                            return tone.resume();
                        }""")

                    with open_context(pw, profile, chrome, sink) as context:
                        start_tone(context.pages[0])
                        playback = wait_for(lambda: stream("sink-inputs", sink + ".playback", linked=True))
                        recorded = stream("source-outputs", sink + ".capture")
                        self.assertEqual(playback["properties"]["node.dont-reconnect"], "true")
                        self.assertEqual(recorded["properties"]["node.dont-reconnect"], "true")
                        self.assertEqual(recorded["properties"]["application.process.id"], str(recorder.proc.pid))
                        expected_sink = next(row["index"] for row in audio.pulse_objects("sinks")
                                             if row["name"] == sink)
                        expected_source = next(row["index"] for row in audio.pulse_objects("sources")
                                               if row["name"] == sink + ".monitor")
                        time.sleep(0.35)
                        before = recorder.position()
                        audio.pactl("set-default-sink", self.work)
                        audio.pactl("set-default-source", self.work + ".monitor")
                        with self.assertRaises(RuntimeError):
                            audio.pactl("move-sink-input", str(playback["index"]), self.work)
                        with self.assertRaises(RuntimeError):
                            audio.pactl("move-source-output", str(recorded["index"]), self.work + ".monitor")
                        time.sleep(0.35)
                        during = recorder.position()
                        self.assertEqual(stream("sink-inputs", sink + ".playback")["sink"], expected_sink)
                        self.assertEqual(stream("source-outputs", sink + ".capture")["source"], expected_source)
                        audio.pactl("set-default-source", original_source)
                        audio.pactl("set-default-sink", original_sink)
                        time.sleep(0.35)
                        after = recorder.position()
                        recorder.check()
                    wait_for(lambda: stream("sink-inputs", sink + ".playback") is None)
                    with open_context(pw, profile, chrome, sink) as context:
                        start_tone(context.pages[0])
                        recreated = wait_for(lambda: stream("sink-inputs", sink + ".playback", linked=True))
                        self.assertNotEqual(recreated["index"], playback["index"])
                        self.assertEqual(recreated["sink"], expected_sink)
                        self.assertEqual(recreated["properties"]["node.dont-reconnect"], "true")
                        recorder.check()
                with audio.Recorder(sink, profile) as second:
                    self.assertNotEqual(stream("source-outputs", sink + ".capture")["index"], recorded["index"])
                    second.check()
                self.assertEqual(capture.wait(timeout=5), 0)
            finally:
                audio.stop_process(desktop)
                audio.stop_process(capture)
                audio.pactl("set-default-sink", original_sink)
                audio.pactl("set-default-source", original_source)

        for position in (before, during, after):
            with wave.open(str(out)) as result:
                result.setpos(round((position - 0.18) * 48000))
                pcm = array.array("h", result.readframes(7200))
            self.assertGreater(amplitude(pcm, 700), 100)
            self.assertLess(amplitude(pcm, 1300), 5)
        with wave.open(str(work_wav)) as control:
            samples = array.array("h", control.readframes(control.getnframes()))
        self.assertGreater(amplitude(samples, 1300), 100)

    def test_rejects_unprotected_or_wrong_source_before_pcm(self):
        original = audio.subprocess.Popen
        with audio.virtual_sink() as sink:
            for reason in ("missing_protection", "wrong_device"):
                with self.subTest(reason=reason):
                    def replace_pulse(args, **kwargs):
                        if "ffmpeg" in args[:3]:
                            if reason == "wrong_device":
                                args[args.index("-i") + 1] = self.work + ".monitor"
                            else:
                                kwargs["env"]["PULSE_PROP"] = f"meetkeeper.session={sink}.capture"
                        return original(args, **kwargs)

                    recorder = audio.Recorder(sink)
                    with patch.object(audio.subprocess, "Popen", replace_pulse):
                        with self.assertRaises(audio.AudioError) as error, recorder:
                            self.fail("Открыт рекордер без подтверждённого маршрута")
                    self.assertEqual(error.exception.details, {"role": "capture", "reason": reason})
                    self.assertFalse(recorder.pending)
                    self.assertFalse(list(self.temp.iterdir()))

    def test_loss_of_observation_excludes_wav_from_asr(self):
        (self.temp / "events.jsonl").touch()
        out = self.temp / "audio.wav"
        with self.assertRaises(audio.AudioError) as error:
            with audio.virtual_sink() as sink, audio.Recorder(sink) as recorder:
                recorder.admitted(out)
                recorder.guard.subscription.kill()
                wait_for(lambda: recorder.capture_untrusted)
        self.assertEqual(error.exception.details, {"role": "capture", "reason": "observer_lost"})
        suspect = out.with_name("audio-unverified.wav")
        self.assertEqual(stat.S_IMODE(suspect.stat().st_mode), 0o600)
        self.assertFalse(out.exists())
        self.assertFalse(has_audio(self.temp, complete=True))

    def test_terminal_sigint_finishes_verified_wav(self):
        source = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from meetkeeper import __main__ as cli

folder = Path(sys.argv[1])
os.environ['XDG_DATA_HOME'] = str(folder)
profile = folder / 'meetkeeper/chrome'
profile.mkdir(parents=True)
(profile / '.meetkeeper-ready').touch()
html = Path('tests/telemost.html').read_text().replace('SCENARIO', 'hold')
open_context = cli.open_context
write_event = cli.Journal.event

def routed(*args, **kwargs):
    context = open_context(*args, **kwargs)
    context.route('**/*', lambda route: route.fulfill(content_type='text/html', body=html))
    return context

def event(journal, kind, **fields):
    write_event(journal, kind, **fields)
    if kind == 'entered':
        child_pids = journal.recorder.proc.pid, journal.recorder.guard.subscription.pid
        marker = folder / 'recording'
        marker.with_suffix('.tmp').write_text(' '.join(map(str, child_pids)))
        marker.with_suffix('.tmp').rename(marker)

with patch.object(cli, 'open_context', routed), patch.object(cli.Journal, 'event', event):
    sys.exit(cli.main(['https://telemost.yandex.ru/j/990', '--output', str(folder / 'out')]))
"""
        with subprocess.Popen([sys.executable, "-c", source, str(self.temp)], start_new_session=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            try:
                marker = self.temp / "recording"
                wait_for(marker.exists)
                child_pids = [int(pid) for pid in marker.read_text().split()]
                for pid in child_pids:
                    self.assertEqual(os.getpgid(pid), process.pid)
                os.killpg(process.pid, signal.SIGINT)
                output, _ = process.communicate(timeout=10)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
            self.assertEqual(process.returncode, 0, output)
            for pid in child_pids:
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
        self.assertIn("'reason': 'manual_stop'", output)
        folder, = (self.temp / "out").iterdir()
        self.assertTrue(has_audio(folder, complete=True))

    def test_removed_target_does_not_fall_back_to_desktop_monitor(self):
        out = self.temp / "audio.wav"
        default = audio.pactl("get-default-source")
        self.addCleanup(audio.pactl, "set-default-source", default)
        audio.pactl("set-default-source", self.work + ".monitor")
        sink = "meetkeeper_" + uuid.uuid4().hex
        module = audio.pactl("load-module", "module-null-sink", f"sink_name={sink}",
                             "rate=48000", "sink_properties=device.class=abstract")
        try:
            with self.assertRaises(audio.AudioError) as error, audio.Recorder(sink) as recorder:
                recorder.admitted(out)
                audio.pactl("unload-module", module)
                module = None
                wait_for(lambda: recorder.capture_untrusted)
                time.sleep(0.25)
                work_source = next(row["index"] for row in audio.pulse_objects("sources")
                                   if row["name"] == self.work + ".monitor")
                output = stream("source-outputs", sink + ".capture")
                if output is not None:
                    self.assertNotEqual(output["source"], work_source)
        finally:
            if module is not None:
                audio.pactl("unload-module", module)
        self.assertEqual(error.exception.details, {"role": "capture", "reason": "target_missing"})
        self.assertFalse(out.exists())

    def test_unmarked_chrome_aborts_but_preserves_verified_capture(self):
        from playwright.sync_api import sync_playwright

        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        out = self.temp / "audio.wav"
        profile = self.temp / "profile con espacios"
        (self.temp / "events.jsonl").touch()
        with audio.virtual_sink() as sink, sync_playwright() as pw:
            with self.assertRaises(audio.AudioError) as error, audio.Recorder(sink, profile) as recorder:
                recorder.admitted(out)
                self.assertFalse(out.exists())
                with patch("meetkeeper.__main__.stream_env", return_value={**os.environ, "PULSE_PROP": ""}):
                    context = open_context(pw, profile, chrome, sink)
                with context:
                    context.pages[0].evaluate("""() => {
                        window.ctx = new AudioContext();
                        const oscillator = ctx.createOscillator();
                        oscillator.connect(ctx.destination);
                        oscillator.start();
                        return ctx.resume();
                    }""")
                    wait_for(lambda: recorder.route_error)
                    recorder.check()
        self.assertEqual(error.exception.details, {"role": "playback", "reason": "missing_protection"})
        self.assertTrue(has_audio(self.temp, complete=True))

    def test_unknown_pid_is_local_to_playback_stream(self):
        (self.temp / "events.jsonl").touch()
        work_sink = next(row["index"] for row in audio.pulse_objects("sinks")
                         if row["name"] == self.work)

        def play_unknown(extra_props=""):
            player = subprocess.Popen([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi",
                "-i", "anullsrc=r=48000:cl=mono", "-f", "pulse", "-device", self.work, "unknown-pid"
            ], env={**os.environ, "PULSE_PROP":
                    f"application.process.id=unknown meetkeeper.test-sink={self.work} {extra_props}"})
            self.addCleanup(audio.stop_process, player)
            return player

        out = self.temp / "audio.wav"
        with audio.virtual_sink() as sink:
            with audio.Recorder(sink, self.temp / "profile") as recorder:
                recorder.admitted(out)
                foreign = play_unknown()
                row = wait_for(lambda: next((row for row in audio.pulse_objects("sink-inputs")
                                             if row["properties"].get("meetkeeper.test-sink") == self.work
                                             and row["sink"] == work_sink), None))
                self.assertEqual(row["properties"]["application.process.id"], "unknown")
                recorder.guard.confirm(recorder.proc, recorder._route_failed)
                recorder.check()
            self.assertIsNone(foreign.poll())
            self.assertTrue(has_audio(self.temp, complete=True))

            with self.assertRaises(audio.AudioError) as error, audio.Recorder(sink, self.temp / "profile") as recorder:
                play_unknown(f"meetkeeper.session={sink}.playback node.dont-reconnect=true")
                wait_for(lambda: recorder.route_error)
                recorder.check()
            self.assertEqual(error.exception.details, {"role": "playback", "reason": "stream_unconfirmed"})
