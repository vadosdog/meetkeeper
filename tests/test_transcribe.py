from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from meetkeeper import transcribe


def save_journal(path, changes):
    events = [{"event": "entered", "audio_s": 0.1}]
    events.extend({"event": "speakers", "audio_s": stamp, "names": names}
                  for stamp, names in changes)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def word(text, start, end):
    return SimpleNamespace(text=text, start=start, end=end)


def segment(*words):
    return SimpleNamespace(words=words)


class TimelineTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        journal = Path(folder, "events.jsonl")
        save_journal(journal, [
            (None, ["Перед входом"]), (0.1, ["Ира"]), (0.3, ["Пётр"]),
            (0.5, ["Не должна остаться"]), (0.5, ["Ира"]),
            (1, []), (1.1, ["Ира"]), (2, None),
            (3, [None]), (4, ["Ира", "Пётр"]), (5, [" "]),
            (6, ["Пётр"]), (10, ["Ира"]),
        ])
        self.timeline = transcribe.SpeakerTimeline.from_journal(journal, Decimal(10))

    def test_authorship(self):
        cases = [
            ("0", "0.1", None),
            ("0.1", "0.25", "Ира"),
            ("0.2", "0.4", None),     # Ровно половина у каждого.
            ("0.28", "0.48", "Пётр"),
            ("0.1", "0.55", "Ира"),   # Два раздельных интервала одного имени.
            ("0.3", "0.3", "Пётр"),  # Правая граница предыдущего состояния.
            ("0.5", "0.5", "Ира"),   # Последнее состояние с той же отметкой.
            ("0.9", "1.2", "Ира"),   # Имя до и после короткого разрыва.
            ("1", "1.1", None),
            ("2", "2.5", None),
            ("3", "3.5", None),
            ("4", "4.5", None),
            ("5", "5.5", None),
            ("6", "6.5", "Пётр"),
            ("10", "10", None),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                self.assertEqual(self.timeline.author(Decimal(start), Decimal(end)), expected)

    def test_reply_boundaries_and_chronology(self):
        segments = [
            segment(word("Финал.", 9.5, 9.9)),
            segment(word("Смена.", 0.3, 0.4), word("Версия", 0.1, 0.2),
                    word("API.", 0.2, 0.25), word("Дальше.", 1.15, 1.3)),
            segment(word("Без", 3, 3.1), word("имени.", 3.1, 3.3), word("Пауза.", 5.3, 5.5)),
            segment(word("Новый сегмент.", 5.6, 5.8)),
        ]
        replies = transcribe.make_replies(segments, self.timeline)
        self.assertEqual(transcribe.markdown(replies), "\n\n".join([
            "[00:00] Ира — Версия API.",
            "[00:00] Пётр — Смена.",
            "[00:01] Ира — Дальше.",
            "[00:03] Неизвестный автор — Без имени.",
            "[00:05] Неизвестный автор — Пауза.",
            "[00:05] Неизвестный автор — Новый сегмент.",
            "[00:09] Пётр — Финал.",
        ]) + "\n")

    def test_timestamp_over_one_hour(self):
        reply = transcribe.Reply(Decimal("3723.99"), None, ["Текст."])
        self.assertEqual(transcribe.markdown([reply]), "[62:03] Неизвестный автор — Текст.\n")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.audio = self.folder / "audio.wav"
        with wave.open(str(self.audio), "wb") as stream:
            stream.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(8_000 * 3 * 2))
        self.journal = self.folder / "events.jsonl"
        save_journal(self.journal, [(1, ["Ира"]), (2, [])])
        self.models = self.folder / "models"
        self.models.mkdir()
        for name in transcribe.MODEL_FILES:
            (self.models / name).write_bytes(b"fixture")
        self.output = self.folder / "transcript.md"
        self.load = self.enterContext(patch.object(transcribe, "load_model"))
        self.diarize = self.enterContext(patch.object(transcribe.meet_speakers, "run_model"))
        self.diarize.side_effect = lambda _audio, spans, _duration, _runtime: {
            mode: [[] for _ in spans] for mode in ("regular", "exclusive")
        }
        self.asr = self.load.return_value.transcribe_longform
        self.asr.return_value = {"e2e": SimpleNamespace(segments=[
            segment(word("Вводная.", 0.5, 0.8), word("API.", 1.1, 1.8))
        ])}

    def run_cli(self, *args):
        audio, journal = self.audio.read_bytes(), self.journal.read_bytes()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = transcribe.main([str(self.folder), "--models", str(self.models), *args])
        self.assertEqual(self.audio.read_bytes(), audio)
        self.assertEqual(self.journal.read_bytes(), journal)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_writes_markdown_and_reports_metrics(self):
        code, stdout, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("groups=0, direct=1, journal=0", stderr)
        self.diarize.assert_called_once_with(
            self.audio, [(Decimal(0), Decimal(3))], Decimal(3),
            transcribe.meet_speakers.default_runtime(),
        )
        self.load.assert_called_once_with(self.models)
        self.asr.assert_called_once_with(
            str(self.audio), word_timestamps=True, fr_batch_size=4, vad_batch_size=8,
            vad_model_path=str(self.models / "vad.ckpt"),
        )
        self.assertEqual(self.output.read_text(encoding="utf-8"),
                         "[00:00] Неизвестный автор — Вводная.\n\n[00:01] Ира — API.\n")
        for value in (str(self.output), "WAV: 3.000 с", "Загрузка модели", "Распознавание с VAD",
                      "Полное время", "Отношение", "Слов: 2, реплик: 2",
                      "Неизвестный автор — слов: 1, реплик: 1"):
            self.assertIn(value, stdout)
        self.assertNotIn("Вводная.", stdout)
        self.assertNotIn("Ира", stdout)

    def test_no_speech_and_custom_output(self):
        self.asr.return_value["e2e"].segments = []
        output = self.folder / "custom.md"
        code, stdout, _ = self.run_cli("--output", str(output))
        self.assertEqual(code, 0)
        self.assertEqual(output.read_text(encoding="utf-8"), "Речь не распознана\n")
        self.assertIn("Слов: 0, реплик: 0", stdout)
        self.assertFalse(self.output.exists())

    def test_missing_weights_fail_before_loading(self):
        (self.models / "vad.ckpt").unlink()
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("vad.ckpt", stderr)
        self.load.assert_not_called()

    def test_bad_journal_reports_line_before_loading(self):
        with self.journal.open("ab") as stream:
            stream.write(b"{broken\n")
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("events.jsonl", stderr)
        self.assertIn("строка 4", stderr)
        self.load.assert_not_called()

    def test_truncated_wav_fails_before_loading(self):
        self.audio.write_bytes(self.audio.read_bytes()[:-2])
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("audio.wav", stderr)
        self.load.assert_not_called()

    def test_output_cannot_alias_input(self):
        symlink = self.folder / "symbolic.md"
        hardlink = self.folder / "hard.md"
        symlink.symlink_to(self.audio)
        hardlink.hardlink_to(self.journal)
        for path in (self.audio, self.journal, symlink, hardlink):
            with self.subTest(path=path):
                code, _, stderr = self.run_cli("--output", str(path))
                self.assertEqual(code, 1)
                self.assertIn("вывод совпадает с входным файлом", stderr)
        self.load.assert_not_called()

    def test_output_cannot_alias_model_weights(self):
        symlink = self.folder / "symbolic.md"
        symlink.symlink_to(self.models / "vad.ckpt")
        hardlink = self.folder / "hard.md"
        hardlink.hardlink_to(self.models / "v4_rnnt.ckpt")
        weights = list(self.models.iterdir())
        before = {path: path.read_bytes() for path in weights}
        for path in (*weights, symlink, hardlink):
            with self.subTest(path=path):
                code, _, stderr = self.run_cli("--output", str(path))
                self.assertEqual(code, 1)
                self.assertIn("вывод совпадает с входным файлом", stderr)
                self.assertEqual({path: path.read_bytes() for path in weights}, before)
        self.load.assert_not_called()

    def test_save_rechecks_model_weights_after_recognition(self):
        checkpoint = self.models / "vad.ckpt"
        before = checkpoint.read_bytes()
        previous_files = set(self.folder.iterdir())

        def link_output(*args, **kwargs):
            self.output.symlink_to(checkpoint)
            return self.asr.return_value

        self.asr.side_effect = link_output
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("сохранение Markdown", stderr)
        self.assertIn("вывод совпадает с входным файлом", stderr)
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertTrue(self.output.is_symlink())
        self.assertEqual(set(self.folder.iterdir()), previous_files | {self.output})

    def test_recognition_failure_preserves_result(self):
        self.asr.side_effect = RuntimeError("сбой фикстуры")
        self.output.write_text("Предыдущий результат", encoding="utf-8")
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("распознавание", stderr)
        self.assertIn("сбой фикстуры", stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "Предыдущий результат")

    def test_replace_failure_preserves_result_and_removes_temporary_file(self):
        self.output.write_text("Предыдущий результат", encoding="utf-8")
        previous_files = set(self.folder.iterdir())
        with patch.object(Path, "replace", side_effect=OSError("сбой фикстуры")):
            code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("сохранение Markdown", stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "Предыдущий результат")
        self.assertEqual(set(self.folder.iterdir()), previous_files)


    def save_telemost_events(self, *rows):
        self.journal.write_text("".join(
            json.dumps({"event": kind, "audio_s": stamp, **fields}) + "\n"
            for kind, stamp, fields in rows
        ))

    def test_telemost_legacy_anchors_and_direct_conflict(self):
        with wave.open(str(self.audio), "wb") as stream:
            stream.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(8_000 * 65 * 2))
        changes = [(1, ["Ира"]), (3, []), (14, ["Ира"]), (16, []),
                   (25, ["Ира"]), (27, []), (39, ["Ира"]), (41, [])]

        def save(changes):
            self.save_telemost_events(
                ("entered", 0.1, {"platform": "telemost"}),
                *(("speakers", at, {"names": names}) for at, names in changes),
                ("connection_lost", 50, {}), ("speakers", 51, {"names": ["Ложное имя"]}),
                ("connection_restored", 57, {}),
            )

        save(changes)
        self.asr.return_value["e2e"].segments = [
            segment(word(text, at, at + .3)) for text, at in (
                ("Первая", 2), ("Перенос", 7), ("Вторая", 15), ("Третья", 26),
                ("Без переноса", 33), ("Четвёртая", 40), ("Конфликт", 45),
                ("Пауза", 54), ("Повторный вход", 59),
            )
        ]
        rows = [[(0, 3, 0), (6, 8, 0), (13, 16, 0), (24, 27, 1),
                 (32, 34, 1), (38, 41, 1), (44, 46, 1)], [(58, 60, 0)]]
        self.diarize.side_effect = None
        self.diarize.return_value = {mode: rows for mode in ("regular", "exclusive")}
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("Спикер 1 (Ира) — Перенос", self.output.read_text())
        self.assertIn("Спикер 2 (Ира) — Без переноса", self.output.read_text())
        self.assertIn("groups=3, direct=4, journal=3, captions=0, numbered=8", stderr)

        save([*changes, (43, ["Анна"])])
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(self.diarize.call_args.args[1], [(0, 50), (57, 65)])
        self.assertIn("groups=3, direct=5, journal=1, captions=0, numbered=8", stderr)
        text = self.output.read_text()
        for line in ("Спикер 1 (Ира) — Перенос", "Спикер 2 (Ира) — Третья",
                     "Спикер 2 — Без переноса", "Спикер 2 (Анна) — Конфликт",
                     "Неизвестный автор — Пауза", "Спикер 3 — Повторный вход"):
            self.assertIn(line, text)

    def test_telemost_heartbeat_normalizes_name_for_conflict_check_only(self):
        with wave.open(str(self.audio), "wb") as stream:
            stream.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(8_000 * 20 * 2))
        self.save_telemost_events(
            ("entered", 0.1, {}),
            ("speakers", 1, {"names": ["Ира  Иванова"]}),
            ("speaker_signal", 1, {"names": ["Ира Иванова"], "elapsed_s": 1}),
            ("speaker_signal", 3, {"names": ["Ира Иванова"], "elapsed_s": 3}),
            ("speakers", 3, {"names": []}),
            ("speaker_signal", 14, {"names": ["Ира Иванова"], "elapsed_s": 14}),
            ("speaker_signal", 16, {"names": ["Ира Иванова"], "elapsed_s": 16}),
        )
        self.asr.return_value["e2e"].segments = [
            segment(word(text, at, at + .3))
            for text, at in (("Прямая", 2), ("Перенос", 7), ("Опора", 15))
        ]
        self.diarize.side_effect = None
        self.diarize.return_value = {
            mode: [[(0, 3, 0), (6, 8, 0), (13, 16, 0)]]
            for mode in ("regular", "exclusive")
        }
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("direct=1, journal=2", stderr)
        text = self.output.read_text()
        self.assertIn("Спикер 1 (Ира  Иванова) — Прямая", text)
        self.assertIn("Спикер 1 (Ира Иванова) — Перенос", text)

    def test_telemost_bad_heartbeat_preserves_groups_and_legacy_direct(self):
        self.save_telemost_events(
            ("entered", 0.1, {}), ("speakers", 0.9, {"names": ["Ира"]}),
            ("speaker_signal", 1, {"names": "private", "elapsed_s": 1}),
        )
        self.diarize.side_effect = None
        self.diarize.return_value = {mode: [[(0, 2, 0)]] for mode in ("regular", "exclusive")}
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("journal_unavailable", stderr)
        self.assertNotIn("private", stderr)
        text = self.output.read_text()
        self.assertIn("Именные события Телемоста недоступны", text)
        self.assertIn("Спикер 1 — Вводная.", text)
        self.assertIn("Спикер 1 (Ира) — API.", text)

    def test_telemost_bad_legacy_names_preserve_groups(self):
        save_journal(self.journal, [(1, "private")])
        self.diarize.side_effect = None
        self.diarize.return_value = {mode: [[(0, 2, 0)]] for mode in ("regular", "exclusive")}
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("direct_names_unavailable", stderr)
        self.assertNotIn("private", stderr)
        self.assertIn("Спикер 1 — Вводная. API.", self.output.read_text())

    def test_telemost_fallback_preserves_direct_names(self):
        self.diarize.side_effect = transcribe.meet_speakers.DiarizationError("worker_timeout")
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("worker_timeout", stderr)
        text = self.output.read_text()
        self.assertIn("Голосовые группы недоступны", text)
        self.assertIn("Ира — API.", text)
        self.save_telemost_events(("speakers", 1, {"names": ["Ира"]}))
        self.diarize.reset_mock()
        code, _, stderr = self.run_cli()
        self.assertEqual(code, 0)
        self.diarize.assert_not_called()
        self.assertIn("connections_unavailable", stderr)
        self.assertIn("Ира — API.", self.output.read_text())

    def test_telemost_output_cannot_alias_community1_weights(self):
        runtime = self.folder / "community1"
        source = transcribe.meet_speakers.runtime_files(runtime)[-1]
        source.parent.mkdir(parents=True)
        source.write_bytes(b"fixture")
        alias = self.folder / "alias.md"
        alias.hardlink_to(source)
        code, _, stderr = self.run_cli("--community1-dir", str(runtime), "--output", str(alias))
        self.assertEqual(code, 1)
        self.assertIn("вывод совпадает с входным файлом", stderr)
        self.load.assert_not_called()
        self.assertEqual(source.read_bytes(), b"fixture")

    def test_new_and_archived_meet_keep_cc_markdown(self):
        self.output.write_text("Штатный Markdown")
        self.assertEqual(self.run_cli("--platform", "google_meet")[0], 0)
        self.assertNotIn("Ира", (self.folder / "transcript-gigaam.md").read_text())
        self.assertEqual(self.output.read_text(), "Штатный Markdown")
        with self.journal.open("a") as stream:
            stream.write(json.dumps({"event": "speaker_signal", "source": "captions",
                                     "audio_s": 1.2, "names": ["Не использовать"]}) + "\n")
        fallback = self.folder / "transcript-gigaam.md"
        self.assertEqual(self.run_cli()[0], 0)
        self.assertNotIn("Ира", fallback.read_text())
        self.assertNotIn("Не использовать", fallback.read_text())
        self.assertEqual(self.output.read_text(), "Штатный Markdown")
        self.assertEqual(self.run_cli("--output", str(self.output))[0], 1)
        self.assertEqual(self.output.read_text(), "Штатный Markdown")

        sidecar = self.folder / "captions.json"
        sidecar.write_text(json.dumps({
            "platform": "google_meet", "connections": [{"start": 0, "end": 3, "gaps": []}],
            "replies": [{"connection": 0, "start": 2, "name": "Стенд", "text": "ёжик читает API"}],
        }))
        self.asr.return_value["e2e"].segments = [segment(
            word("Ежик", 1, 1.1), word("читает", 1.2, 1.4), word("API.", 1.6, 1.8))]
        self.assertEqual(self.run_cli()[0], 0)
        self.assertIn("Стенд — Ежик читает API.", fallback.read_text())
        self.assertEqual(self.run_cli("--output", str(sidecar))[0], 1)

    def test_bad_caption_data_keeps_asr_text_and_diagnostic_fixed(self):
        sidecar = self.folder / "captions.json"
        fallback = self.folder / "transcript-gigaam.md"
        self.asr.return_value["e2e"].segments = [segment(word("Ежик", 1, 1.1))]
        for contents in ("[", "null", json.dumps({
            "platform": "google_meet",
            "connections": [{"start": 0, "end": 2, "gaps": []},
                            {"start": 1, "end": 3, "gaps": []}],
            "replies": [],
        })):
            with self.subTest(contents=contents):
                sidecar.write_text(contents)
                result, _, error = self.run_cli("--platform", "google_meet")
                self.assertEqual(result, 0)
                self.assertIn("Субтитры Meet недоступны\n", error)
                self.assertEqual(fallback.read_text(), "[00:01] Неизвестный автор — Ежик\n")
        sidecar.write_text('{"platform":"google_meet","connections":[],"replies":[]}')
        result, _, error = self.run_cli("--platform", "google_meet")
        self.assertEqual(result, 0)
        self.assertNotIn("Субтитры Meet недоступны", error)
        self.assertEqual(fallback.read_text(), "[00:01] Неизвестный автор — Ежик\n")

    def test_meet_output_with_valid_maps_and_journal_or_worker_failure(self):
        sidecar = self.folder / "captions.json"
        sidecar.write_text(json.dumps({
            "platform": "google_meet", "connections": [{"start": 0, "end": 3, "gaps": []}],
            "replies": [{"connection": 0, "start": 2, "name": "Ира", "text": "ёжик читает API"}],
        }))
        self.asr.return_value["e2e"].segments = [segment(
            word("Ежик", 1, 1.1), word("читает", 1.2, 1.4), word("API.", 1.6, 1.8))]
        self.journal.write_text("{\n")
        self.diarize.side_effect = None
        self.diarize.return_value = {"regular": [[(0, 3, 0)]], "exclusive": [[(0, 3, 0)]]}
        fallback = self.folder / "transcript-gigaam.md"
        runtime = self.folder / "custom-community1"
        code, _, error = self.run_cli("--community1-dir", str(runtime))
        self.assertEqual(code, 0)
        self.assertIn("journal_unavailable", error)
        self.assertEqual(self.diarize.call_args.args[-1], runtime)
        self.assertIn("Именные события Google Meet недоступны", fallback.read_text())
        self.assertIn("[00:01] Спикер 1 (Ира) — Ежик читает API.", fallback.read_text())

        self.diarize.side_effect = transcribe.meet_speakers.DiarizationError("worker_timeout")
        result, _, error = self.run_cli("--platform", "google_meet")
        self.assertEqual(result, 0)
        self.assertIn("worker_timeout", error)
        text = fallback.read_text()
        self.assertIn("Голосовые группы недоступны.", text)
        self.assertIn("[00:01] Ира — Ежик читает API.", text)
        self.assertNotIn("Спикер", text)

    def test_fractional_wav_endpoint_keeps_groups_without_caption_sidecar(self):
        with wave.open(str(self.audio), "wb") as stream:
            stream.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(48_001 * 2))
        end = 48_001 / 48_000
        self.journal.write_text(
            '{"event":"entered","audio_s":0,"platform":"google_meet"}\n'
            f'{{"event":"stopped","audio_s":{end}}}\n'
        )
        self.asr.return_value["e2e"].segments = [segment(word("Реплика", 0.6, 0.9))]

        def verify_worker_result(audio, connections, duration, _runtime):
            self.assertEqual(connections, [(0, duration)])
            self.assertGreater(Decimal(str(end)), duration)
            args = {"version": 1, "wav_sha256": "fixture", "connections": [[0, end]]}
            data = {**args, "connections": [[0, Decimal(str(end))]],
                    "regular": [[[0, Decimal(str(end)), 0]]],
                    "exclusive": [[[0, Decimal(str(end)), 0]]]}
            maps = transcribe.meet_speakers.validate_maps(data, args, connections)
            self.assertEqual(maps["exclusive"], [[(0, duration, 0)]])
            with self.assertRaises(ValueError):
                bad = {**data, "regular": [[[0, Decimal(str(end)) + Decimal("0.000000000001"), 0]]]}
                transcribe.meet_speakers.validate_maps(bad, args, connections)
            return maps

        self.diarize.side_effect = verify_worker_result
        code, _, error = self.run_cli()
        self.assertEqual(code, 0, error)
        self.assertNotIn("journal_unavailable", error)
        self.assertEqual((self.folder / "transcript-gigaam.md").read_text(),
                         "[00:00] Спикер 1 — Реплика\n")

    def test_bad_caption_files_keep_asr_and_protect_source(self):
        sidecar = self.folder / "captions.json"
        fallback = self.folder / "transcript-gigaam.md"
        for kind in ("self-link", "broken-link", "fifo", "directory"):
            with self.subTest(kind=kind):
                fallback.unlink(missing_ok=True)
                if kind == "self-link":
                    sidecar.symlink_to(sidecar.name)
                elif kind == "broken-link":
                    sidecar.symlink_to("missing.json")
                elif kind == "fifo":
                    os.mkfifo(sidecar)
                else:
                    sidecar.mkdir()
                before = sidecar.lstat()
                result, _, error = self.run_cli()
                self.assertEqual(result, 0)
                self.assertIn("Субтитры Meet недоступны\n", error)
                self.assertEqual(fallback.read_text(),
                                 "[00:00] Неизвестный автор — Вводная. API.\n")
                result, _, error = self.run_cli("--platform", "google_meet", "--output", str(sidecar))
                self.assertEqual(result, 1)
                self.assertIn("вывод совпадает с входным файлом", error)
                self.assertEqual(sidecar.lstat().st_ino, before.st_ino)
                if kind == "directory":
                    sidecar.rmdir()
                else:
                    sidecar.unlink()

    def test_caption_utf8_validation_and_output_aliases(self):
        sidecar = self.folder / "captions.json"
        fallback = self.folder / "transcript-gigaam.md"
        self.asr.return_value["e2e"].segments = [segment(
            word("Ежик", 1, 1.1), word("читает", 1.2, 1.4), word("API.", 1.6, 1.8))]
        data = {
            "platform": "google_meet",
            "connections": [{"start": 0, "end": 3, "gaps": []}],
            "replies": [{"connection": 0, "start": 2, "name": "\ud800", "text": "ёжик читает API"}],
        }
        sidecar.write_text(json.dumps(data))
        result, _, error = self.run_cli("--platform", "google_meet")
        self.assertEqual(result, 0)
        self.assertIn("Субтитры Meet недоступны\n", error)
        self.assertEqual(fallback.read_text(), "[00:01] Неизвестный автор — Ежик читает API.\n")

        data["replies"][0]["name"] = "Стенд"
        written = json.dumps(data).encode()
        sidecar.write_bytes(written)
        result, _, error = self.run_cli()
        self.assertEqual(result, 0)
        self.assertNotIn("Субтитры Meet недоступны", error)
        self.assertEqual(fallback.read_text(), "[00:01] Стенд — Ежик читает API.\n")
        hardlink = self.folder / "hardlink.md"
        symlink = self.folder / "symlink.md"
        hardlink.hardlink_to(sidecar)
        symlink.symlink_to(sidecar.name)
        for output in (sidecar, hardlink, symlink):
            with self.subTest(output=output):
                result, _, error = self.run_cli("--output", str(output))
                self.assertEqual(result, 1)
                self.assertIn("вывод совпадает с входным файлом", error)
                self.assertTrue(output.samefile(sidecar))
                self.assertEqual(sidecar.read_bytes(), written)

        late_alias = self.folder / "late-alias.md"
        recognized = self.asr.return_value

        def link_after_first_check(*args, **kwargs):
            late_alias.symlink_to(sidecar.name)
            return recognized

        self.asr.side_effect = link_after_first_check
        result, _, error = self.run_cli("--output", str(late_alias))
        self.assertEqual(result, 1)
        self.assertIn("вывод совпадает с входным файлом", error)
        self.assertTrue(late_alias.samefile(sidecar))
        self.assertEqual(sidecar.read_bytes(), written)


class MeetAttributionTest(unittest.TestCase):
    def test_group_change_splits_even_when_visible_label_is_identical(self):
        segments = [segment(word("Слово", 1, 1.4), word("ответ", 1.5, 1.9))]
        timeline = transcribe.CaptionAttribution(
            Decimal(2), {(0, 0): "Спикер 1", (0, 1): "Спикер 1"}, groups={(0, 0): (0, 0)},
        )
        self.assertEqual([reply.words for reply in transcribe.make_replies(segments, timeline)],
                         [["Слово"], ["ответ"]])

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sidecar = self.folder / "captions.json"

    def assigned(self, words, replies, *, gaps=(), split=None):
        cuts = () if split is None else (split,) if isinstance(split, int) else split
        bounds = (0, *cuts, len(words))
        segments = [segment(*words[first:last]) for first, last in zip(bounds, bounds[1:])]
        self.sidecar.write_text(json.dumps({
            "platform": "google_meet",
            "connections": [{"start": 0, "end": 10, "gaps": gaps},
                            {"start": 12, "end": 30, "gaps": []}],
            "replies": [dict(connection=connection, start=start, name=name, text=text,
                             **({"last_text_at": last[0]} if last else {}))
                        for connection, start, name, text, *last in replies],
        }))
        result = transcribe.CaptionAttribution.from_captions(segments, self.sidecar, Decimal(30))
        rendered = transcribe.make_replies(segments, result)
        self.assertEqual([text for reply in rendered for text in reply.words], [item.text for item in words])
        self.assertEqual(
            [(reply.start, reply.words[0]) for reply in rendered],
            sorted((Decimal(str(item.start)), item.text)
                   for index, chunk in enumerate(segments) for offset, item in enumerate(chunk.words)
                   if not offset or result.author(index, offset) != result.author(index, offset - 1)
                   or Decimal(str(item.start)) - Decimal(str(chunk.words[offset - 1].end)) >= 2),
        )
        return [result.author(index, offset) for index, chunk in enumerate(segments)
                for offset in range(len(chunk.words))]

    @staticmethod
    def phrase(text, start):
        return [word(piece, start + index * 0.2, start + index * 0.2 + 0.1)
                for index, piece in enumerate(text.split())]

    def test_only_exact_words_get_names_on_both_sides_of_gap(self):
        first = self.phrase("Ежик, проверяет API!", 2)
        second = self.phrase("Зелёный тест прошёл", 14)
        words = [word("Начало", 1, 1.1), *first, word("Переход", 9.9, 10.1), *second]
        self.assertEqual(self.assigned(words, [
            (0, 4, "Первый", "ёжик проверяет api"),
            (1, 16, "Второй", "зеленый ТЕСТ прошел."),
        ]), [None, "Первый", "Первый", "Первый", None, "Второй", "Второй", "Второй"])

    def test_ambiguity_window_read_gap_missing_name_and_boundary(self):
        phrase = "раз два три"
        words = self.phrase(phrase, 2)
        for replies, timeline, gaps in (
            ([(0, 3, "Первый", phrase)], [*words, *self.phrase(phrase, 9)], []),
            ([(0, 3, "Первый", phrase), (0, 9, None, phrase)], words, []),
            ([(0, 8, "Первый", phrase)], words, []),
            ([(0, 3, None, phrase)], words, []),
            ([(0, 3, "Первый", "раз два нестыковка")], words, []),
            ([(0, 9.8, "Первый", phrase)], self.phrase(phrase, 9.7), []),
            ([(0, 3, "Первый", phrase)], [*words[:2], word("три", 2.4, 2.4)], []),
        ):
            with self.subTest(replies=replies, timeline=timeline, gaps=gaps):
                self.assertEqual(self.assigned(timeline, replies, gaps=gaps), [None] * len(timeline))

    def test_whole_reply_preserves_asr_when_caption_differs_inside(self):
        left = "красный белый синий"
        right = "вторник среда четверг"
        for asr_middle, cc_middle in (
            ("яблоко", "груша"),
            ("яблоко", ""),
            ("", "груша"),
        ):
            with self.subTest(asr_middle=asr_middle, cc_middle=cc_middle):
                words = self.phrase(f"{left} {asr_middle} {right}", 2)
                self.assertEqual(self.assigned(words, [
                    (0, 3, "Стенд", f"{left} {cc_middle} {right}"),
                ]), ["Стенд"] * len(words))

    def test_approximate_reply_requires_a_unique_bounded_five_word_anchor(self):
        spoken = "крыша ворота ступень лампа винтик коврик вторник среда"
        shown = spoken.replace("коврик", "бумага")
        words = self.phrase(spoken, 2)
        caption = (0, 3, "А", shown)
        self.assertEqual(self.assigned(words, [caption]), ["А"] * 8)
        repeated = self.phrase("начало крыша ворота ступень лампа винтик окончание", 3.7)
        self.assertEqual(self.assigned([*words, *repeated], [caption], split=8), [None] * 15)

        times = (.2, 1.95, 3.7, 5.45, 7.2, 7.55, 7.9, 8.2)
        words = [word(text, start, float(Decimal(str(start)) + Decimal(".2")))
                 for text, start in zip(spoken.split(), times)]
        self.assertEqual(self.assigned(words, [(0, 4, "А", shown, 9)]), [None] * 8)
        words[0].start = .4
        words[0].end = .6
        self.assertEqual(self.assigned(words, [(0, 4, "А", shown, 9)]), ["А"] * 8)

    def test_repeated_short_competitor_crossing_segment_boundary_blocks_extension(self):
        spoken = "крыша ворота ступень лампа коврик гайка вторник среда"
        words = (self.phrase(spoken, 2) + self.phrase("четверг", 3.6)
                 + self.phrase("вступление вторник среда четверг окончание", 4))
        blocks = [(0, 3, "А", spoken.replace("коврик", "бумага")),
                  (0, 3, "Б", "вторник среда четверг"),
                  (0, 3, "А", "крыша ворота ступень")]
        for gaps in ([], [[2.81, 2.88]]):
            with self.subTest(gaps=gaps):
                self.assertEqual(self.assigned(words, blocks, split=(8, 9), gaps=gaps),
                                 ["А"] * 3 + [None] * 11)

    def test_exact_whole_short_reply_survives_read_gap(self):
        phrase = "раз два три"
        words = [word("раз", 2, 2.1), word("два", 2.2, 2.3), word("три", 2.5, 2.6)]
        self.assertEqual(self.assigned(words, [(0, 3, "Стенд", phrase)], gaps=[[2.31, 2.44]]),
                         ["Стенд"] * 3)

    def test_approximate_whole_reply_requires_both_edges_across_read_gap(self):
        caption = (0, 3, "Стенд", "красный белый синий оригинал вторник среда четверг пятница")
        spoken = "красный белый синий замена вторник среда четверг пятница"
        words = self.phrase(spoken, 2)
        self.assertEqual(self.assigned(words, [caption], gaps=[[2.53, 2.65]]), ["Стенд"] * 8)
        words[0].text = "другой"
        self.assertEqual(self.assigned(words, [caption], gaps=[[2.53, 2.65]]), [None] * 8)

        spoken = "красный белый синий, замена вторник среда четверг пятница"
        words = self.phrase(spoken, 1)
        for word_info in words[4:]:
            word_info.start += 1.5
            word_info.end += 1.5
        self.assertEqual(self.assigned(words, [caption], gaps=[[1.8, 2.5]]), [None] * 8)

    def test_repeat_inside_neighboring_reply_blocks_extension(self):
        spoken = "красный белый синий яблоко вторник среда четверг"
        caption = (0, 3, "Стенд", "красный белый синий груша вторник среда четверг")
        words = self.phrase(spoken, 2)
        repeated = self.phrase(f"вступление {spoken} окончание", 3.5)
        self.assertEqual(self.assigned([*words, *repeated], [caption], split=len(words)),
                         [None] * (len(words) + len(repeated)))

    def test_short_competitor_inside_reply_prevents_extending_other_author(self):
        spoken = "красный белый синий яблоко вторник среда четверг"
        words = self.phrase(spoken, 2)
        blocks = [(0, 3, "А", "красный белый синий груша вторник среда четверг")]
        for name in ("Б", None):
            with self.subTest(name=name):
                self.assertEqual(self.assigned(words, [*blocks, (0, 3, name, "вторник среда четверг")]),
                                 [None] * 7)

    def test_disputed_exact_words_lose_old_author(self):
        spoken = "красный белый синий яблоко вторник среда четверг"
        words = self.phrase(spoken, 2)
        # Второй блок не дал прежнего якоря. Точно общие слова всё равно оспаривают подпись.
        captions = [(0, 3, "А", "синий яблоко вторник"),
                    (0, 3, "Б", "красный белый синий груша вторник среда четверг")]
        self.assertEqual(self.assigned(words, captions), [None] * 3 + ["А"] + [None] * 3)

    def test_equivalent_and_ambiguous_edits_in_a_word(self):
        caption = (0, 3, "Стенд", "красный белый синий ага вторник среда четверг")
        words = self.phrase("красный белый синий ага-ага вторник среда четверг", 2)
        self.assertEqual(self.assigned(words, [caption]), ["Стенд"] * 7)
        words = self.phrase("красный белый синий ага ага вторник среда четверг", 2)
        self.assertEqual(self.assigned(words, [caption]), [None] * 8)

    def test_crossed_order_or_overlapping_replies_have_no_names(self):
        words = self.phrase("раз два три", 3) + self.phrase("четыре пять шесть", 4)
        self.assertEqual(self.assigned(words, [
            (0, 5, "Первый", "раз два три"), (0, 4, "Второй", "четыре пять шесть"),
        ]), [None] * 6)
        self.assertEqual(self.assigned(words, [
            (0, 4, "Первый", "раз два три"), (0, 5, "Второй", "два три четыре"),
        ]), [None] * 6)


    def test_one_spoken_fragment_must_fit_entire_caption_window(self):
        caption = [(0, 2, "Стенд", "первый второй третий")]
        for words in (
            # Текст совпадает, но слова разделены длинными паузами.
            [word("Первый", 1, 1.1), word("второй", 5, 5.1), word("третий", 8, 8.1)],
            # Весь фрагмент внутри окна, но пауза ровно две секунды делит реплику.
            [word("Первый", 0.1, 0.2), word("второй", 2.2, 2.4), word("третий", 3, 3.2)],
            # Паузы короткие, но последнее слово заканчивается за окном.
            [word("Первый", 2, 2.2), word("второй", 2.9, 3.1), word("третий", 3.9, 4.1)],
        ):
            with self.subTest(words=words):
                self.assertEqual(self.assigned(words, caption), [None, None, None])
        words = [word("Первый", 0.7, 1), word("второй", 1.6, 1.8), word("третий", 3.2, 4)]
        self.assertEqual(self.assigned(words, caption), ["Стенд"] * 3)
        split = [segment(words[0]), segment(*words[1:])]
        attribution = transcribe.CaptionAttribution.from_captions(split, self.sidecar, Decimal(30))
        self.assertEqual(attribution.authors, {(0, 0): "Стенд", (1, 0): "Стенд", (1, 1): "Стенд"})


    def test_caption_growth_extends_end_window_without_moving_first_show(self):
        from unittest.mock import Mock

        from meetkeeper.google_meet import Captions

        text = "первый второй третий четвёртый пятый"
        intervals = [(1, 1.4), (1.8, 2.2), (2.7, 3.1), (3.8, 4.2), (4.6, 5)]
        words = [word(piece, start, end) for piece, (start, end) in zip(text.split(), intervals)]
        segments = [segment(*words)]
        for grows, expected in ((True, "Стенд"), (False, None)):
            with self.subTest(grows=grows):
                captions = Captions(self.folder, Mock())
                captions.connected(0.0)
                captions.capture([("a", "Стенд", "первый второй" if grows else text)], 1.7)
                captions.capture([("a", "Стенд", text)], 5.2)
                captions.capture([("a", "Стенд", text)], 7.2)
                captions.close_connection(9)
                captions.finish(partial=False)
                attribution = transcribe.CaptionAttribution.from_captions(segments, self.sidecar, Decimal(9))
                self.assertEqual([attribution.author(0, i) for i in range(len(words))], [expected] * 5)

                data = json.loads(self.sidecar.read_text())
                self.assertEqual(data["replies"][0]["last_text_at"], 5.2 if grows else 1.7)
                data["replies"][0].pop("last_text_at")
                self.sidecar.write_text(json.dumps(data))
                archived = transcribe.CaptionAttribution.from_captions(segments, self.sidecar, Decimal(9))
                self.assertFalse(archived.authors)

        # Уникальный якорь может начинаться позже окна полного совпадения.
        data["replies"][0]["last_text_at"] = 8
        self.sidecar.write_text(json.dumps(data))
        late = [segment(*self.phrase(text, 4))]
        self.assertEqual(len(transcribe.CaptionAttribution.from_captions(
            late, self.sidecar, Decimal(9)).authors), 5)

    def test_long_caption_exact_middle_needs_unique_text_and_one_flank(self):
        middle = "крыша ворота ступень лампа винтик гайка бетон провод"
        flank = "четверг пятница суббота апрель сентябрь"
        padding = " и" * 13
        blocks = [(0, 0.4, "Стенд", f"{padding} {flank} {middle} {padding}", 9.8)]
        words = self.phrase(flank, 2.8) + self.phrase(middle, 4)
        self.assertEqual(self.assigned(words, blocks, split=5), [None] * 5 + ["Стенд"] * 8)
        self.assertEqual(self.assigned(words, blocks, split=5, gaps=[[4.4, 4.7]]),
                         [None] * 5 + ["Стенд"] * 8)
        self.assertEqual(self.assigned(words[5:], blocks), [None] * 8)
        self.assertEqual(self.assigned(words, [
            (0, .4, "Стенд", f"{padding} {flank} {middle} {padding} {middle} {padding}", 9.8),
        ], split=5), [None] * 13)
        repeated = self.phrase(middle, 7.5)
        self.assertEqual(self.assigned([*words, *repeated], blocks, split=(5, 13)), [None] * 21)

    def test_long_caption_approximate_middle_requires_uncontested_ordered_flanks(self):
        left = "четверг пятница суббота апрель сентябрь"
        right = "морковь свекла укроп помидор кабачок"
        spoken = "крыша ворота ступень коврик винтик гайка бетон провод"
        shown = spoken.replace("коврик", "лампа")
        padding = " и" * 13
        blocks = [(0, .4, "А", f"{padding} {left} {shown} {right} {padding}", 9.8)]
        words = self.phrase(left, 2.8) + self.phrase(spoken, 4) + self.phrase(right, 5.8)
        self.assertEqual(self.assigned(words, blocks, split=(5, 13)),
                         [None] * 5 + ["А"] * 8 + [None] * 5)
        self.assertEqual(self.assigned(words[:13], blocks, split=5), [None] * 13)
        self.assertEqual(self.assigned(words, blocks, split=(5, 13), gaps=[[3.69, 3.71]]), [None] * 18)
        self.assertEqual(self.assigned(words, [*blocks, (0, 3.4, "Б", left)], split=(5, 13)),
                         ["Б"] * 5 + [None] * 13)
        reversed_flanks = self.phrase(right, 2.8) + words[5:13] + self.phrase(left, 5.8)
        self.assertEqual(self.assigned(reversed_flanks, blocks, split=(5, 13)), [None] * 18)
        prolonged = [*words[:13], *self.phrase(right, 7.5)]
        self.assertEqual(self.assigned(prolonged, blocks, split=(5, 13)), [None] * 18)

    def test_exact_segment_gap_limits_and_word_barriers(self):
        for start, expected in ((1.75, "Стенд"), (1.751, None), (0.99, None), (1, "Стенд")):
            with self.subTest(start=start):
                words = [word("Начало", .6, 1), word("второе", start, start + .1),
                         word("третье", 2, 2.2)]
                self.assertEqual(self.assigned(words, [(0, 2, "Стенд", "начало второе третье")],
                                               split=1), [expected] * 3)
        phrase = "раз два три"
        for separator in (word("…", 2.15, 2.18), word("пусто", 2.16, 2.16)):
            words = self.phrase(phrase, 2)
            self.assertEqual(self.assigned([words[0], separator, *words[1:]], [(0, 3, "А", phrase)]),
                             [None] * 4)

    def test_anchors_survive_mismatch_and_gap_without_filling_holes(self):
        first, last = "красный белый синий зелёный чёрный", "вторник среда четверг пятница суббота"
        words = self.phrase(first + " лишнее замена " + last, 2)
        caption = (0, 3, "Стенд", first + " оригинал " + last)
        self.assertEqual(self.assigned(words, [caption], gaps=[[1, 5]], split=3),
                         ["Стенд"] * 5 + [None] * 2 + ["Стенд"] * 5)
        words[0].text = "очень-красный"
        self.assertEqual(self.assigned(words, [caption], gaps=[[1, 5]]),
                         [None] * 7 + ["Стенд"] * 5)
        self.assertEqual(self.assigned(words, [caption, (0, 9, None, "среда четверг пятница")],
                                       gaps=[[1, 5]]), [None] * 12)

    def test_long_caption_uses_only_edges(self):
        first = "красный белый синий зелёный чёрный"
        middle = "вторник среда четверг пятница суббота"
        last = "яблоко морковь огурец капуста дыня"
        text = f"{first} {' и' * 8} {middle} {' и' * 8} {last}"
        words = self.phrase(first, 1) + self.phrase(middle, 4) + self.phrase(last, 8)
        self.assertEqual(self.assigned(words, [(0, 1, "Стенд", text, 9.2)]),
                         ["Стенд"] * 5 + [None] * 5 + ["Стенд"] * 5)

    def test_duplicate_anchor_in_same_and_different_windows(self):
        phrase = "красный белый синий зелёный чёрный"
        caption = (0, 1, "Стенд", phrase)
        for second, expected in ((2, [None] * 5), (8, ["Стенд"] * 5)):
            words = self.phrase(phrase, .1) + self.phrase(phrase, second)
            self.assertEqual(self.assigned(words, [caption]), expected + [None] * 5)
        self.assertEqual(self.assigned(self.phrase(phrase, .1), [(0, 1, "Стенд", f"{phrase} {phrase}")]),
                         [None] * 5)
        # Неоднозначный якорь другого блока остаётся конкурентом в обоих местах.
        words = self.phrase(phrase, 1) + self.phrase(phrase, 3)
        self.assertEqual(self.assigned(words, [(0, 1, "А", phrase),
                                              (0, 4, "Б", "добавка " + phrase)]), [None] * 10)

    def test_conflict_with_overlapping_audio_and_reversed_anchor_order(self):
        first = "красный белый синий зелёный чёрный"
        second = "вторник среда четверг пятница суббота"
        words = self.phrase(first, 1) + self.phrase(second, 2)
        words[4].end = 2.1
        self.assertEqual(self.assigned(words, [(0, 2, "А", first), (0, 3, "Б", second)]),
                         [None] * 10)
        words[4].end = 1.9
        self.assertEqual(self.assigned(words, [(0, 4, "А", first + " добавка"),
                                              (0, 3, "Б", second + " добавка")]), [None] * 10)
