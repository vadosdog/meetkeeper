from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

from meetkeeper import meet_speakers as speakers
from meetkeeper.transcribe import CaptionAttribution, MODEL_FILES, TimedWord, wave_duration


def seconds(value):
    return Decimal(str(value))


def timed(index, start, end):
    return TimedWord((index, 0), seconds(start), seconds(end), f"Реплика {index}")


def event(kind, at, **fields):
    return {"event": kind, "audio_s": seconds(at), **fields}


def snapshot(at, names):
    return event("speaker_signal", at, names=names, elapsed_s=seconds(at))


def heartbeat(at, name):
    return [snapshot(at + offset, [name]) for offset in range(3)] + [snapshot(at + 3, [])]


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.journal = Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.jsonl"

    def inspect(self, events, captions=None):
        self.journal.write_text("".join(json.dumps(row, default=float) + "\n" for row in events))
        return speakers.inspect_journal(self.journal, seconds(60), captions)

    def test_heartbeat_closes_on_unknown_staleness_failure_and_connection(self):
        events = [
            event("entered", .1),
            snapshot(1, ["Ира"]), snapshot(2, ["Ира"]),
            snapshot(5, ["Ира"]), snapshot(6, ["Ира"]),
            event("room_read_failed", 6.5),
            snapshot(7, ["Ира"]), snapshot(8, ["Ира"]),
            snapshot(9, ["Ира", None]), snapshot(10, ["Ира", "Анна"]),
            snapshot(11, []), snapshot(12, None),
            snapshot(13, ["Анна"]), snapshot(14, ["Анна"]),
            event("connection_lost", 15),
            snapshot(16, ["Анна"]), snapshot(17, ["Анна"]),
            event("connection_restored", 20),
            snapshot(21, ["Ира"]), snapshot(23, ["Ира"]),
            event("stopped", 60),
        ]
        spans, raw, error, limited = self.inspect(events)
        self.assertEqual(spans, [(0, 15), (20, 60)])
        self.assertEqual(raw, [(1, 2, "Ира"), (5, 6, "Ира"), (7, 8, "Ира"),
                               (13, 14, "Анна"), (21, 23, "Ира")])
        self.assertFalse(error)
        self.assertFalse(limited)

    def test_legacy_windows_cap_at_two_seconds_and_do_not_mix_with_heartbeat(self):
        events = [
            event("entered", .1), event("participants", .2, others=1),
            event("speakers", 1, names=["Ира"]),
            event("speakers", 13, names=["Ира"]), event("room_read_failed", 14),
            event("speakers", 15, names=[None]), event("connection_lost", 18),
            event("speakers", 20, names=["Анна"]),
        ]
        self.assertEqual(self.inspect(events)[:2], ([(0, 18)], [(1, 3, "Ира"), (13, 14, "Ира")]))
        self.assertEqual(self.inspect(events + [snapshot(21, None)])[1], [])

    def test_wall_clock_staleness_breaks_an_apparently_fresh_audio_window(self):
        events = [event("entered", 0), snapshot(1, ["Ира"]) | {"elapsed_s": 2},
                  snapshot(2, ["Ира"]) | {"elapsed_s": 3},
                  snapshot(3, ["Ира"]) | {"elapsed_s": 7},
                  snapshot(4, ["Ира"]) | {"elapsed_s": 8}]
        self.assertEqual(self.inspect(events)[1], [(1, 2, "Ира"), (3, 4, "Ира")])

    def test_missing_elapsed_does_not_bridge_a_wall_clock_gap(self):
        events = [event("entered", 0), snapshot(1, ["Ира"]) | {"elapsed_s": 2},
                  event("speaker_signal", 2, names=["Ира"]),
                  snapshot(3, ["Ира"]) | {"elapsed_s": 22}]
        self.assertEqual(self.inspect(events)[1], [])

    def test_bad_signal_preserves_journal_boundaries_and_disagreement_limits_them(self):
        captions = [(seconds(0), seconds(19), []), (seconds(25), seconds(58), [])]
        events = [event("entered", 0), snapshot(1, "Ошибка"),
                  event("connection_lost", 20), event("connection_restored", 24)]
        self.assertEqual(self.inspect(events, captions), ([(0, 19), (25, 58)], [], True, True))
        self.journal.write_text("{\n")
        self.assertEqual(speakers.inspect_journal(self.journal, seconds(60), captions),
                         ([(0, 19), (25, 58)], [], True, False))
        self.journal.unlink()
        self.assertEqual(speakers.inspect_journal(self.journal, seconds(60), None),
                         ([], [], True, False))

    def test_out_of_order_signal_and_nonfinite_or_unpaired_connections(self):
        boundary = event("entered", 0)
        self.assertEqual(self.inspect([boundary, snapshot(4, ["Ира"]), snapshot(3, None)]),
                         ([(0, 60)], [], True, False))
        for invalid in (event("connection_restored", 10), event("connection_lost", 61),
                        event("connection_lost", 'NaN')):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.inspect([boundary, invalid]), ([], [], True, False))


class GroupTest(unittest.TestCase):
    def setUp(self):
        self.connections = [(seconds(0), seconds(50)), (seconds(55), seconds(80))]
        self.rows = [[(0, 8, 0), (12, 21, 0), (22, 30, 1), (35, 44, 1), (45, 50, 0)],
                     [(55, 66, 0), (67, 80, 0)]]
        self.windows = [(1, 3, "Ира"), (14, 16, "Ира"),
                        (23, 25, "Ира"), (37, 39, "Ира")]
        self.words = [timed(i, a, b) for i, (a, b) in enumerate((
            (2, 2.4), (7, 7.4), (15, 15.4), (24, 24.4), (29, 29.4), (38, 38.4),
            (47, 47.4), (51, 51.4), (56, 56.4), (79, 79.4),
        ))]

    def render(self, windows, direct=None, regular=None):
        originals = [[word] for word in self.words]
        direct = direct or CaptionAttribution(seconds(80), {})
        authors, _, counters = speakers.group_authors(
            originals, direct.authors, self.connections,
            {"regular": regular or self.rows, "exclusive": self.rows}, windows, caption_supports=direct.supports,
        )
        return authors, counters

    def test_two_groups_get_same_name_independently_and_reentry_preserves_new_key(self):
        journal = [event("entered", 0)]
        for a in (1, 14, 23, 37):
            journal.extend(heartbeat(a, "Ира"))
        journal.extend([event("connection_lost", 50), event("connection_restored", 55)])
        windows = speakers.signal_windows(journal, seconds(80))
        authors, counts = self.render(windows)
        self.assertEqual(list(authors.values()), [
            "Спикер 1 (Ира)", "Спикер 1 (Ира)", "Спикер 1 (Ира)",
            "Спикер 2 (Ира)", "Спикер 2 (Ира)", "Спикер 2 (Ира)",
            "Спикер 1 (Ира)", None, "Спикер 3", "Спикер 3",
        ])
        self.assertEqual(counts["journal"], 7)
        again, _ = self.render(windows + [(seconds(55.8), 58, "Ира"), (77, 80, "Ира")])
        self.assertEqual(again[(8, 0)], "Спикер 3 (Ира)")

    def test_short_direct_conflict_vetoes_one_group_and_keeps_direct_name(self):
        key = self.words[6].key
        direct = CaptionAttribution(seconds(80), {key: "Анна"})
        authors, counts = self.render(self.windows, direct)
        self.assertEqual(authors[key], "Спикер 1 (Анна)")
        self.assertEqual(authors[(0, 0)], "Спикер 1")
        self.assertEqual(authors[(4, 0)], "Спикер 2 (Ира)")
        self.assertEqual(counts["direct"], 1)

    def test_disputed_word_at_eighty_five_percent_blocks_group_transfer(self):
        self.words[6] = timed(6, seconds("44.85"), seconds("45.85"))
        key = self.words[6].key
        authors, _ = self.render(self.windows, CaptionAttribution(seconds(80), {key: "Анна"}))
        self.assertEqual(authors[key], "Спикер 1 (Анна)")
        self.assertEqual(authors[(0, 0)], "Спикер 1")
        self.assertEqual(authors[(4, 0)], "Спикер 2 (Ира)")

    def test_sparse_asr_cannot_split_a_continuous_acoustic_utterance(self):
        self.rows[0] = [(0, 21, 0), *self.rows[0][2:]]
        authors, _ = self.render(self.windows)
        self.assertEqual(authors[(0, 0)], "Спикер 1")
        self.assertEqual(authors[(4, 0)], "Спикер 2 (Ира)")
        self.rows[0] = [(0, 8, 0), (12, 21, 0), *self.rows[0][1:]]
        self.words[2] = timed(2, 19, 19.4)
        authors, _ = self.render(self.windows)
        self.assertEqual(authors[(0, 0)], "Спикер 1")

    def test_short_and_repeated_observations_do_not_transfer_and_ambiguity_keeps_cc(self):
        self.words += [timed(10, 7.65, 8.6), timed(11, 49.8, 50.2)]
        direct = CaptionAttribution(seconds(80), {(0, 0): "Ира", (11, 0): "Анна"},
                                    (("Ира", ((0, 0),)),))
        ordinary = [[(0, 8, 0), (1, 3, 1), *self.rows[0][1:]], self.rows[1]]
        authors, _ = self.render([(1, 3, "Ира"), (14, seconds(14.8), "Ира")], direct, ordinary)
        self.assertEqual(authors[(0, 0)], "Ира")
        self.assertEqual(authors[(1, 0)], "Спикер 1")
        self.assertIsNone(authors[(10, 0)])
        self.assertEqual(authors[(11, 0)], "Анна")

    def test_cc_and_journal_on_same_utterance_are_single_support(self):
        self.words.extend([timed(10, 1.5, 1.75), timed(11, 2.5, 3), timed(12, 3.1, 3.3)])
        keys = tuple(self.words[i].key for i in (10, 0, 11, 12))
        direct = CaptionAttribution(seconds(80), dict.fromkeys(keys, "Ира"), (("Ира", keys),))
        authors, counts = self.render([(1, 3, "Ира")], direct)
        self.assertEqual(authors[(2, 0)], "Спикер 1")
        self.assertEqual(counts["journal"], 0)
        self.assertEqual(counts["captions"], 0)


class MapTest(unittest.TestCase):
    def test_checks_identity_bounds_and_labels(self):
        request = {"version": 1, "wav_sha256": "digest", "connections": [[0, 4]]}
        connections = [(seconds(0), seconds(4))]
        data = {**request, "regular": [[[0, 4, 0]]], "exclusive": [[[0, 4, 0]]]}
        self.assertEqual(speakers.validate_maps(data, request, connections)["exclusive"], [[(0, 4, 0)]])
        for bad in ({"wav_sha256": "other"}, {"connections": [[0, 5]]},
                    {"exclusive": [[[0, 3, 0], [1, 4, 1]]]},
                    {"exclusive": [[[0, 4, 2]]]}, {"exclusive": [[[0, 5, 0]]]},
                    {"regular": [[[0, Decimal("Infinity"), 0]]]}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, ArithmeticError)):
                speakers.validate_maps({**data, **bad}, request, connections)


class WorkerProcessTest(unittest.TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        audio = self.audio = root / "audio.wav"
        with wave.open(str(audio), "wb") as stream:
            stream.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(48_001 * 2))
        ffmpeg = root / "ffmpeg"
        marker = self.marker = root / "decoder-pid"
        ffmpeg.write_text(
            f"#!{sys.executable}\n"
            "import os, time\n"
            "from pathlib import Path\n"
            f"marker = Path({str(marker)!r})\n"
            "pending = marker.with_suffix('.tmp')\n"
            "pending.write_text(f'{os.getpid()} {os.getppid()}')\n"
            "pending.replace(marker)\n"
            "time.sleep(30)\n"
        )
        ffmpeg.chmod(0o700)

        executable = root / "runtime/bin/python"
        executable.parent.mkdir(parents=True)
        executable.write_text(
            f"#!{sys.executable}\n"
            "import signal, sys, types\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
            "from meetkeeper import community1_worker as worker\n"
            "worker.load_pipeline = lambda path: (None, None, 0)\n"
            "sys.modules['numpy'] = types.ModuleType('numpy')\n"
            "sys.argv.pop(1)\n"
            "signal.signal(signal.SIGTERM, worker.terminate)\n"
            "worker.main()\n"
        )
        executable.chmod(0o700)

    def wait_for_decoder(self):
        deadline = time.monotonic() + 5
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        return list(map(int, self.marker.read_text().split()))

    def test_timeout_and_keyboard_interrupt_reap_worker_and_decoder(self):
        root, audio, marker = self.root, self.audio, self.marker
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                marker.unlink(missing_ok=True)
                children = []

                wait_for_decoder = self.wait_for_decoder

                class InterruptedWait(subprocess.Popen):
                    def wait(self, timeout=None):
                        if timeout == 120:
                            children.extend(wait_for_decoder())
                            if cancel:
                                raise KeyboardInterrupt
                            raise subprocess.TimeoutExpired(self.args, timeout)
                        return super().wait(timeout)

                with patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}), patch.object(
                    speakers.subprocess, "Popen", InterruptedWait
                ):
                    if cancel:
                        with self.assertRaises(KeyboardInterrupt):
                            speakers.run_model(audio, [(seconds(0), seconds(1))], seconds(1), root)
                    else:
                        with self.assertRaisesRegex(speakers.DiarizationError, "worker_timeout"):
                            speakers.run_model(audio, [(seconds(0), seconds(1))], seconds(1), root)
                self.assertEqual(len(children), 2)
                for pid in children:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)

    def test_cli_sigterm_reaps_both_children_and_preserves_output(self):
        root = self.root
        weights = root / "gigaam-models"
        weights.mkdir()
        for name in MODEL_FILES:
            (weights / name).write_bytes(b"fixture")
        temp = root / "tmp"
        temp.mkdir()
        (root / "events.jsonl").write_text(
            '{"event":"entered","audio_s":0,"platform":"google_meet"}\n'
            f'{{"event":"stopped","audio_s":{float(wave_duration(self.audio))}}}\n'
        )
        (root / "torch.py").write_text("set_num_threads = set_num_interop_threads = lambda _: None\n")
        (root / "gigaam.py").write_text(
            "from types import SimpleNamespace as Record\n"
            "def load_model(*args, **kwargs):\n"
            "    return Record(transcribe_longform=lambda *args, **kwargs: {\n"
            "        'e2e': Record(segments=[Record(words=[Record(start=.2, end=.6, text='Тест')])])})\n"
        )
        output = root / "transcript-gigaam.md"
        output.write_text("Предыдущий результат", encoding="utf-8")
        with subprocess.Popen(
            [sys.executable, "-m", "meetkeeper.transcribe",
             str(root), "--models", str(weights), "--community1-dir", str(root)],
            env=os.environ | {"PATH": f"{root}:{os.environ['PATH']}", "PYTHONPATH": str(root),
                              "TMPDIR": str(temp)}, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as process:
            try:
                children = self.wait_for_decoder()
                process.terminate()
                self.assertEqual(process.wait(timeout=5), 143)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, 9)
        for pid in children:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertEqual(output.read_text(), "Предыдущий результат")
        self.assertEqual(list(temp.iterdir()), [])
