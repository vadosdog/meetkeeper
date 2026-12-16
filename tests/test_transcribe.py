from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import json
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
        self.assertEqual((code, stderr), (0, ""))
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


class MeetAttributionTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sidecar = self.folder / "captions.json"

    def assigned(self, words, replies, *, gaps=()):
        segments = [segment(*words)]
        self.sidecar.write_text(json.dumps({
            "platform": "google_meet",
            "connections": [{"start": 0, "end": 10, "gaps": gaps},
                            {"start": 12, "end": 30, "gaps": []}],
            "replies": [dict(connection=connection, start=start, name=name, text=text)
                        for connection, start, name, text in replies],
        }))
        result = transcribe.CaptionAttribution.from_captions(segments, self.sidecar, Decimal(30))
        return [result.author(0, index) for index in range(len(words))]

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
            ([(0, 3, "Первый", phrase)], words, [[2.3, 2.4]]),
            ([(0, 9.8, "Первый", phrase)], self.phrase(phrase, 9.7), []),
            ([(0, 3, "Первый", phrase)], [*words[:2], word("три", 2.4, 2.4)], []),
        ):
            with self.subTest(replies=replies, timeline=timeline, gaps=gaps):
                self.assertEqual(self.assigned(timeline, replies, gaps=gaps), [None] * len(timeline))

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
        self.assertEqual(attribution.authors, {})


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

        # Поздние изменения не разрешают речь, которая началась слишком поздно.
        data["replies"][0]["last_text_at"] = 8
        self.sidecar.write_text(json.dumps(data))
        late = [segment(*self.phrase(text, 4))]
        self.assertFalse(transcribe.CaptionAttribution.from_captions(late, self.sidecar, Decimal(9)).authors)
