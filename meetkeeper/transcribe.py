"""Локальная сборка транскрипта из записи MeetKeeper."""

import argparse
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
from pathlib import Path
import sys
import tempfile
import time
import wave


MODEL = "v4_rnnt"
MODEL_FILES = (
    "v4_rnnt.ckpt",
    "v4_rnnt_raw_tokenizer.model",
    "v4_rnnt_e2e_tokenizer.model",
    "vad.ckpt",
)
UNKNOWN = "Неизвестный автор"
ZERO = Decimal(0)
PAUSE = Decimal(2)


def wave_duration(path):
    with wave.open(str(path), "rb") as audio:
        frames = audio.getnframes()
        if not frames:
            raise ValueError("нулевая длительность WAV")
        audio.setpos(frames - 1)
        if len(audio.readframes(1)) != audio.getnchannels() * audio.getsampwidth():
            raise ValueError("WAV обрывается до заявленной длительности")
        return Decimal(frames) / audio.getframerate()


def reject_constant(_):
    raise ValueError("ожидалось конечное число JSON")


@dataclass(frozen=True)
class SpeakerTimeline:
    starts: list[Decimal]
    names: list[str | None]
    duration: Decimal
    gaps: tuple = ()

    @classmethod
    def from_journal(cls, path, duration):
        changes = {ZERO: None}
        gaps = []
        lost = None
        with path.open("rb") as stream:
            for number, line in enumerate(stream, start=1):
                try:
                    event = json.loads(line.decode("utf-8"), parse_float=Decimal,
                                       parse_constant=reject_constant)
                    if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                        raise ValueError("ожидался объект события с полем event")
                    if event["event"] not in {"speakers", "connection_lost", "connection_restored"}:
                        continue
                    stamp = event["audio_s"]
                    if stamp is None:
                        continue
                    if type(stamp) not in (int, Decimal) or stamp < ZERO:
                        raise ValueError("audio_s должен быть неотрицательным числом или null")
                    if event["event"] == "connection_lost":
                        lost = Decimal(stamp)
                    elif event["event"] == "connection_restored" and lost is not None:
                        gaps.append((lost, Decimal(stamp)))
                        lost = None
                    names = event["names"] if event["event"] == "speakers" else None
                    if names is not None and (
                        not isinstance(names, list)
                        or any(name is not None and not isinstance(name, str) for name in names)
                    ):
                        raise ValueError("names должен быть списком подписей или null")
                    if stamp < duration:
                        name = names[0] if names and len(names) == 1 else None
                        label = " ".join(name.splitlines()).strip() if name else ""
                        changes[Decimal(stamp)] = label or None
                except (KeyError, ValueError, InvalidOperation, RecursionError) as error:
                    raise ValueError(f"строка {number}: {error}") from error
        if lost is not None:
            gaps.append((lost, duration))
        starts = sorted(changes)
        return cls(starts, [changes[stamp] for stamp in starts], duration, tuple(gaps))

    def author(self, start, end):
        if any(start < last and end > first or first <= start == end < last
               for first, last in self.gaps):
            return None
        index = bisect_right(self.starts, start) - 1
        if start == end:
            return self.names[index] if start < self.duration else None

        coverage = defaultdict(Decimal)
        while index < len(self.starts) and self.starts[index] < end:
            interval_end = (
                self.starts[index + 1] if index + 1 < len(self.starts) else self.duration
            )
            name = self.names[index]
            if name is not None:
                coverage[name] += max(ZERO, min(end, interval_end) - max(start, self.starts[index]))
            index += 1
        return next((name for name, elapsed in coverage.items() if elapsed * 2 > end - start), None)


def tokens(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def stamps(word):
    return Decimal(str(word.start)), Decimal(str(word.end))


def is_meet(journal, sidecar):
    if sidecar.exists():
        return True
    with journal.open(encoding="utf-8") as file:
        for number, line in enumerate(file, start=1):
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    raise ValueError("ожидался объект события с полем event")
            except ValueError as error:
                raise ValueError(f"строка {number}: {error}") from error
            if event.get("platform") == "google_meet" or event.get("source") == "captions":
                return True
            if (str(event.get("event")).startswith("captions_") or event.get("event") == "transcript"):
                return True
    return False


@dataclass
class CaptionAttribution:
    duration: Decimal
    authors: dict

    @classmethod
    def from_captions(cls, segments, sidecar, duration):
        authors = {}
        if not sidecar.exists():
            return cls(duration, authors)
        data = json.loads(sidecar.read_text(encoding="utf-8"), parse_float=Decimal,
                          parse_constant=reject_constant)
        if data.get("platform") != "google_meet":
            raise ValueError("неизвестный формат подписей Meet")
        # Индекс слов устойчив при разбиении распознавания на сегменты.
        words = [(segment_index, word_index, word) for segment_index, segment in enumerate(segments)
                 for word_index, word in enumerate(sorted(segment.words or [], key=lambda word: word.start))]
        words.sort(key=lambda entry: stamps(entry[2]))
        for index, connection in enumerate(data["connections"]):
            first, last = connection["start"], connection["end"]
            if not ZERO <= first <= last <= duration:
                raise ValueError("границы подключения выходят за пределы WAV")
            stream = []
            positions = defaultdict(list)
            for segment_index, word_index, word in words:
                start, end = stamps(word)
                if end <= first or start >= last:
                    continue
                if not first <= start < end <= last:
                    stream.append((None, None, start, end, False, False))
                    continue
                pieces = tokens(word.text)
                for token_index, piece in enumerate(pieces):
                    positions[piece].append(len(stream))
                    stream.append((piece, (segment_index, word_index), start, end,
                                   token_index == 0, token_index == len(pieces) - 1))
            candidates = []
            for reply in data["replies"]:
                if reply["connection"] != index:
                    continue
                sequence = tokens(reply["text"])
                shown = reply["start"]
                last_text_at = reply.get("last_text_at", shown)
                if len(sequence) < 3 or not first <= shown <= last_text_at <= last:
                    continue
                matches = []
                for offset in positions[sequence[0]]:
                    block = stream[offset:offset + len(sequence)]
                    if [item[0] for item in block] == sequence and block[0][4] and block[-1][5]:
                        matches.append((offset, block))
                if len(matches) != 1:
                    continue
                offset, block = matches[0]
                start, end = block[0][2], max(item[3] for item in block)
                # Перекрывающиеся кандидаты проверяются со всеми совпавшими блоками,
                # даже если у другого блока нет подписи или он сдвинут по времени.
                one_fragment = (
                    all(item[1][0] == block[0][1][0] for item in block)
                    and all(next_item[2] - item[3] < PAUSE
                            for item, next_item in zip(block, block[1:]))
                )
                eligible = (shown - 5 <= start <= shown + 2 and end <= last_text_at + 2 and one_fragment
                            and not any(start < gap_end and end > gap_start
                                        for gap_start, gap_end in connection["gaps"]))
                candidates.append((offset, offset + len(block), shown, start, end, block,
                                   reply["name"] if eligible else None))
            for candidate in candidates:
                offset, limit, shown, start, end, block, author = candidate
                if author and not any(
                    other is not candidate and (
                        offset < other[1] and limit > other[0] or start < other[4] and end > other[3]
                        or other[6] and (shown - other[2]) * (offset - other[0]) < ZERO
                    ) for other in candidates
                ):
                    for item in block:
                        authors[item[1]] = " ".join(author.split()) or None
        return cls(duration, authors)

    def author(self, segment, word):
        return self.authors.get((segment, word))


@dataclass
class Reply:
    start: Decimal
    author: str | None
    words: list[str]


def make_replies(segments, timeline):
    replies = []
    for segment_index, segment in enumerate(segments):
        reply = None
        previous_end = ZERO
        if segment.words is None:
            raise ValueError("GigaAM не вернул таймкоды слов")
        for word_index, word in enumerate(sorted(segment.words, key=lambda word: word.start)):
            start, end = stamps(word)
            if not start.is_finite() or not end.is_finite() or not ZERO <= start <= end:
                raise ValueError("GigaAM вернул некорректный таймкод слова")
            if start > timeline.duration:
                raise ValueError("таймкод слова GigaAM выходит за пределы WAV")
            author = (timeline.author(segment_index, word_index) if isinstance(timeline, CaptionAttribution)
                      else timeline.author(start, end))
            if reply is None or author != reply.author or start - previous_end >= PAUSE:
                reply = Reply(start, author, [])
                replies.append(reply)
                previous_end = end
            reply.words.append(word.text)
            previous_end = max(previous_end, end)
    return sorted(replies, key=lambda reply: reply.start)


def markdown(replies):
    paragraphs = []
    for reply in replies:
        minutes, seconds = divmod(int(reply.start), 60)
        paragraphs.append(
            f"[{minutes:02d}:{seconds:02d}] {reply.author or UNKNOWN} — {' '.join(reply.words)}"
        )
    return "\n\n".join(paragraphs or ["Речь не распознана"]) + "\n"


def check_output(path, inputs):
    target = path.resolve()
    for source in inputs:
        if target == source.resolve() or (path.exists() and source.exists() and path.samefile(source)):
            raise ValueError("вывод совпадает с входным файлом")
    if not path.parent.is_dir():
        raise ValueError("каталог вывода отсутствует")
    if path.is_dir():
        raise ValueError("для вывода указан каталог")


def save_markdown(path, text, inputs):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(text)
        check_output(path, inputs)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def load_model(models):
    import gigaam
    import torch

    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    return gigaam.load_model(MODEL, device="cpu", fp16_encoder=False, download_root=str(models))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Собрать локальный транскрипт записи MeetKeeper")
    parser.add_argument("folder", type=Path, metavar="КАТАЛОГ")
    parser.add_argument("--models", required=True, type=Path, metavar="КАТАЛОГ_ВЕСОВ")
    parser.add_argument("--output", type=Path, metavar="ФАЙЛ.md")
    parser.add_argument("--platform", choices=("google_meet",),
                        help="площадка старой записи без метаданных или событий субтитров")
    args = parser.parse_args(argv)
    audio = args.folder / "audio.wav"
    journal = args.folder / "events.jsonl"
    sidecar = args.folder / "captions.json"
    weights = tuple(args.models / name for name in MODEL_FILES)
    inputs = (audio, journal, *weights)

    started = time.monotonic()
    stage = "проверка audio.wav"
    try:
        duration = wave_duration(audio)
        stage = "проверка events.jsonl"
        meet = is_meet(journal, sidecar) or args.platform == "google_meet"
        timeline = None if meet else SpeakerTimeline.from_journal(journal, duration)
        transcript = args.folder / "transcript.md"
        output = args.output or (args.folder / "transcript-gigaam.md" if meet else transcript)
        if meet:
            inputs = (*inputs, sidecar, transcript)
        stage = "проверка локальных весов"
        missing = []
        for path in weights:
            if not path.is_file() or path.stat().st_size == 0:
                missing.append(path.name)
        if missing:
            raise ValueError(f"отсутствуют или пусты файлы {', '.join(missing)}")
        stage = "проверка пути вывода"
        check_output(output, inputs)

        stage = "загрузка модели"
        loading_started = time.monotonic()
        model = load_model(args.models)
        transcription_started = time.monotonic()
        stage = "распознавание"
        results = model.transcribe_longform(
            str(audio), word_timestamps=True, fr_batch_size=4, vad_batch_size=8,
            vad_model_path=str(args.models / "vad.ckpt"),
        )
        transcribed = time.monotonic()
        stage = "формирование реплик"
        segments = list(results["e2e"].segments)
        if meet:
            timeline = CaptionAttribution.from_captions(segments, sidecar, duration)
        replies = make_replies(segments, timeline)
        stage = "сохранение Markdown"
        save_markdown(output, markdown(replies), inputs)
    except KeyboardInterrupt:
        print(f"Прервано: {stage}", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"Ошибка ({stage}): {error or type(error).__name__}", file=sys.stderr)
        return 1

    total = time.monotonic() - started
    recognition = transcribed - transcription_started
    unknown = [reply for reply in replies if reply.author is None]
    print(f"Markdown: {output.resolve()}")
    print(f"WAV: {duration:.3f} с")
    print(f"Загрузка модели: {transcription_started - loading_started:.3f} с")
    print(f"Распознавание с VAD: {recognition:.3f} с")
    print(f"Полное время: {total:.3f} с")
    print(f"Отношение времени распознавания к WAV: {recognition / float(duration):.3f}")
    print(f"Слов: {sum(len(reply.words) for reply in replies)}, реплик: {len(replies)}")
    print(f"Неизвестный автор — слов: {sum(len(reply.words) for reply in unknown)}, "
          f"реплик: {len(unknown)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
