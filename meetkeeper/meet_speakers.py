"""Границы подключений, голосовые группы и именные опоры для MeetKeeper."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

from .community1_worker import MODES, WEIGHTS, digest_file


ZERO = Decimal(0)
FRESH = Decimal(2)
MARGIN = Decimal("0.25")
WORD_COVERAGE = Decimal("0.8")
SUPPORT_COVERAGE = Decimal("0.9")
SUPPORT_SEPARATION = Decimal(10)
BOUNDARIES = {"entered", "connection_lost", "connection_restored", "stopped"}
SIGNALS = {"speakers", "speaker_signal", "room_read_failed"}


def reject_constant(_):
    raise ValueError("ожидалось конечное число JSON")


def stamp(value, duration):
    if type(value) in (int, Decimal) and value == Decimal(str(float(duration))):
        return duration
    if type(value) not in (int, Decimal) or not ZERO <= value <= duration:
        raise ValueError("недопустимая отметка шкалы WAV")
    return Decimal(value)


def read_events(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("ожидался регулярный журнал")
        for line in stream:
            event = json.loads(line, parse_float=Decimal, parse_constant=reject_constant)
            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                raise ValueError("ожидалось объектное событие")
            if event["event"] in BOUNDARIES | SIGNALS:
                yield event


def journal_connections(events, duration):
    spans = []
    opened = None
    entered = stopped = False
    previous = ZERO
    for event in events:
        kind = event["event"]
        if kind not in BOUNDARIES:
            continue
        at = stamp(event["audio_s"], duration)
        if at < previous or stopped:
            raise ValueError("нарушен порядок событий подключения")
        previous = at
        if kind == "entered" and not entered:
            entered, opened = True, ZERO
        elif kind == "connection_lost" and opened is not None:
            spans.append((opened, at))
            opened = None
        elif kind == "connection_restored" and entered and opened is None:
            opened = at
        elif kind == "stopped" and entered:
            stopped = True
            if opened is not None:
                spans.append((opened, at))
                opened = None
        else:
            raise ValueError("непарные события подключения")
    if not entered:
        raise ValueError("отсутствует событие входа")
    if opened is not None:
        spans.append((opened, duration))
    return spans


def normalize_name(name):
    return " ".join(name.split())


def observed_name(event):
    names = event["names"]
    if names is not None and (not isinstance(names, list) or any(
        name is not None and not isinstance(name, str) for name in names
    )):
        raise ValueError("повреждён список имён")
    if names and len(names) == 1 and names[0] is not None:
        name = normalize_name(names[0])
        name.encode("utf-8")
        return name or None
    return None


def signal_windows(events, duration):
    heartbeat = any(event["event"] == "speaker_signal" for event in events)
    source = "speaker_signal" if heartbeat else "speakers"
    connected = False
    previous = ZERO
    previous_elapsed = last_elapsed = None
    first = last = name = None
    windows = []
    for event in events:
        kind = event["event"]
        if kind not in BOUNDARIES and kind not in {source, "room_read_failed"}:
            continue
        at = stamp(event["audio_s"], duration)
        if at < previous:
            raise ValueError("нарушен порядок наблюдений")
        previous = at
        elapsed = event.get("elapsed_s")
        if elapsed is not None:
            if (type(elapsed) not in (int, Decimal) or elapsed < ZERO
                    or previous_elapsed is not None and elapsed < previous_elapsed):
                raise ValueError("нарушен порядок времени наблюдений")
            previous_elapsed = elapsed
        candidate = observed_name(event) if kind == source else None
        if heartbeat and elapsed is None:
            candidate = None
        elapsed_fresh = (elapsed is not None and last_elapsed is not None
                         and elapsed - last_elapsed <= FRESH)
        if heartbeat and connected and name and candidate == name and at - last <= FRESH and elapsed_fresh:
            last = at
            last_elapsed = elapsed
            continue
        if name:
            end = last if heartbeat else min(last + FRESH, at)
            if first < end:
                windows.append((first, end, name))
        if kind in BOUNDARIES:
            connected = kind in {"entered", "connection_restored"}
        first = last = at
        last_elapsed = elapsed
        name = candidate if connected else None
    if name:
        end = last if heartbeat else min(last + FRESH, duration)
        if first < end:
            windows.append((first, end, name))
    return windows


def inspect_journal(path, duration, caption_connections):
    journal_error = False
    try:
        events = list(read_events(path))
        observed = journal_connections(events, duration)
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        observed = None
        journal_error = True

    captions = [
        (first, last) for first, last, _ in caption_connections
    ] if caption_connections else None
    if observed is None:
        return [(a, b) for a, b in captions or () if a < b], [], journal_error, False

    windows = []
    try:
        windows = signal_windows(events, duration)
    except (ValueError, KeyError, ArithmeticError):
        journal_error = True

    if captions is None or captions == observed:
        return [(a, b) for a, b in observed if a < b], windows, journal_error, False

    # Оба источника должны подтверждать принадлежность фрагмента подключению.
    agreed = [(max(a, c), min(b, d)) for a, b in observed for c, d in captions
              if max(a, c) < min(b, d)]
    return agreed, windows, journal_error, True


class DiarizationError(Exception):
    pass


def default_runtime():
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(base) / "meetkeeper/community1"


def runtime_files(runtime):
    return runtime / "runtime/bin/python", *(runtime / "models" / name for name in WEIGHTS)


def validate_maps(data, request, connections):
    if (type(data["version"]) is not int or data["version"] != request["version"]
            or data["wav_sha256"] != request["wav_sha256"]
            or not isinstance(data["connections"], list)
            or len(data["connections"]) != len(connections)):
        raise ValueError("несовместимые данные Community-1")
    for claimed, bounds in zip(data["connections"], request["connections"]):
        if (not isinstance(claimed, list) or len(claimed) != 2 or any(
                type(value) not in (int, Decimal) or value != Decimal(str(bound))
                for value, bound in zip(claimed, bounds))):
            raise ValueError("изменились подключения")
    maps = {}
    for mode in MODES:
        items = data[mode]
        if not isinstance(items, list) or len(items) != len(connections):
            raise ValueError("неверное число карт")
        tracks = []
        for rows, (first, last) in zip(items, connections):
            if not isinstance(rows, list):
                raise ValueError("ожидался массив интервалов")
            parsed = []
            for start, end, label in rows:
                a = stamp(start, last)
                if type(start) in (int, Decimal) and start == Decimal(str(float(first))):
                    a = first
                b = stamp(end, last)
                if (not first <= a < b or type(label) is not int or label < 0
                        or parsed and (a, b, label) < parsed[-1]
                        or mode == "exclusive" and parsed and a < parsed[-1][1]):
                    raise ValueError("недопустимый интервал Community-1")
                parsed.append((a, b, label))
            tracks.append(parsed)
        maps[mode] = tracks
    for regular, exclusive in zip(maps["regular"], maps["exclusive"]):
        labels = {row[2] for row in regular + exclusive}
        if labels != set(range(len(labels))):
            raise ValueError("неканонические ярлыки")
    return maps


def run_model(audio, connections, duration, runtime):
    executable = runtime / "runtime/bin/python"
    if not executable.is_file():
        raise DiarizationError("runtime_unavailable")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="meetkeeper-community1-") as directory:
        folder = Path(directory)
        request_path, result_path = folder / "request.json", folder / "result.json"
        try:
            request = {
                "version": 1, "wav_sha256": digest_file(audio),
                "connections": [[float(first), float(last)] for first, last in connections],
            }
            request_path.write_text(json.dumps(request), encoding="utf-8")
            # Наследуем группу Telegram, но все дескрипторы производителя закрываются в ребёнке.
            with subprocess.Popen(
                [str(executable), str(Path(__file__).with_name("community1_worker.py")),
                 str(runtime / "models"), str(audio), str(request_path), str(result_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as child:
                try:
                    code = child.wait(timeout=max(120, 2 * float(duration)))
                finally:
                    if child.poll() is None:
                        with suppress(ProcessLookupError):
                            child.terminate()
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                child.kill()
                            child.wait()
            if code:
                raise DiarizationError("worker_failed")
            with result_path.open(encoding="utf-8") as stream:
                data = json.load(stream, parse_float=Decimal, parse_constant=reject_constant)
            if digest_file(audio) != request["wav_sha256"]:
                raise DiarizationError("wav_changed")
            maps = validate_maps(data, request, connections)
        except subprocess.TimeoutExpired:
            raise DiarizationError("worker_timeout") from None
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
            raise DiarizationError("invalid_worker_result") from None
    print(f"Community-1: {time.monotonic() - started:.3f} с, "
          f"участков: {len(connections)}", file=sys.stderr)
    return maps


class Track:
    def __init__(self, rows):
        self.rows = rows
        self.starts = [a for a, _, _ in rows]
        self.ends = []
        last = ZERO
        for _, b, _ in rows:
            last = max(last, b)
            self.ends.append(last)

    def between(self, start, end):
        first = bisect_right(self.ends, start)
        last = bisect_left(self.starts, end)
        return self.rows[first:last]

    def coverage(self, start, end):
        right = start
        occupied = ZERO
        labels = set()
        for a, b, label in self.between(start, end):
            a, b = max(a, start), min(b, end)
            if a < b:
                labels.add(label)
                occupied += max(ZERO, b - max(a, right))
                right = max(right, b)
        return labels, occupied


class WordCenters:
    def __init__(self, words):
        self.centers = [at for at, _ in words]
        self.words = words

    def between(self, start, end):
        first = bisect_left(self.centers, start)
        last = bisect_left(self.centers, end)
        return self.words[first:last]


@dataclass(frozen=True)
class Support:
    start: Decimal
    end: Decimal
    utterances: frozenset
    runs: frozenset
    source: str


def clean_turns(regular, exclusive):
    events = sorted((at, mode, label, delta)
                    for mode, rows in enumerate((regular, exclusive))
                    for start, end, label in rows
                    for at, delta in ((start, 1), (end, -1)))
    active = (Counter(), Counter())
    clean = []
    previous = ZERO
    for at, changes in groupby(events, key=lambda event: event[0]):
        if previous < at and len(active[0]) == 1 and active[0].keys() == active[1].keys():
            label = next(iter(active[0]))
            if clean and clean[-1][1:] == (previous, label):
                clean[-1] = (clean[-1][0], at, label)
            else:
                clean.append((previous, at, label))
        for _, mode, label, delta in changes:
            active[mode][label] += delta
            if not active[mode][label]:
                del active[mode][label]
        previous = at
    return clean


class Groups:
    def __init__(self, connections, maps):
        self.connections = connections
        self.starts = [a for a, _ in connections]
        self.regular = [Track(rows) for rows in maps["regular"]]
        self.exclusive = [Track(rows) for rows in maps["exclusive"]]
        runs = [clean_turns(regular, exclusive)
                for regular, exclusive in zip(maps["regular"], maps["exclusive"])]
        self.runs = [Track([(a, b, (label, i)) for i, (a, b, label) in enumerate(track)])
                     for track in runs]

    def locate(self, start, end):
        index = bisect_right(self.starts, start) - 1
        if index >= 0 and start < end <= self.connections[index][1]:
            return index
        return None

    def group(self, start, end, threshold):
        index = self.locate(start, end)
        if index is None:
            return None
        labels, exclusive = self.exclusive[index].coverage(start, end)
        other, regular = self.regular[index].coverage(start, end)
        if (len(labels) == 1 and other == labels
                and min(exclusive, regular) >= threshold * (end - start)):
            return index, next(iter(labels))
        return None

    def journal_support(self, first, last):
        for index, track in enumerate(self.runs):
            for a, b, (label, _) in track.between(first, last):
                left, right = max(a, first) + MARGIN, min(b, last) - MARGIN
                if right - left >= 1:
                    yield (index, label), left, right


def infer_names(groups, windows, caption_spans, direct_words, spoken):
    support = defaultdict(lambda: defaultdict(list))

    def point(group, start, end, source):
        connection, label = group
        utterances = frozenset(index for _, index in spoken[group].between(start, end))
        runs = frozenset(i for _, _, (speaker, i) in groups.runs[connection].between(start, end)
                         if speaker == label)
        return Support(start, end, utterances, runs, source)

    for first, last, name in windows:
        # Большое окно даёт одну опору и только если наблюдение однозначно по группам.
        options = list(groups.journal_support(first, last))
        if options and len({key for key, _, _ in options}) == 1:
            candidates = []
            for key, left, right in options:
                width = min(right - left, 5)
                centers = spoken[key].between(left, right)
                if centers:
                    first_word, _ = centers[0]
                    start = max(left, min(first_word - MARGIN, right - width))
                    candidates.append(point(key, start, start + width, "journal"))
            if candidates:
                support[key][name].append(max(candidates, key=lambda item: item.end - item.start))
    for name, first, last in caption_spans:
        group = groups.group(first, last, SUPPORT_COVERAGE)
        if group is None:
            continue
        end = min(last, first + 5)
        guarded = groups.group(first - MARGIN, end + MARGIN, SUPPORT_COVERAGE)
        points = support[group][name]
        if end - first >= 1 and guarded == group:
            points.append(point(group, first, end, "captions"))
    for name, group in direct_words:
        if group is not None:
            # Подтверждённое слово способно запретить перенос, даже если само
            # слишком короткое для положительной опоры.
            support[group].setdefault(normalize_name(name), [])

    names = {}
    for key, by_name in support.items():
        if len(by_name) != 1:
            continue
        (name, points), = by_name.items()
        sorted_points = sorted((p for p in points if p.utterances and p.runs), key=lambda p: p.start)
        chosen = next(((a, b) for i, a in enumerate(sorted_points) for b in sorted_points[i + 1:]
                       if b.start - a.end >= SUPPORT_SEPARATION
                       and not a.utterances & b.utterances and not a.runs & b.runs),
                      None)
        if chosen:
            names[key] = (name, "journal" if any(p.source == "journal" for p in chosen) else "captions")
    return names


def group_authors(originals, direct, connections, maps, windows, *, caption_supports=()):
    groups = Groups(connections, maps)
    words = sorted((word for batch in originals for word in batch),
                   key=lambda word: (word.start, word.key))
    assignments = {word.key: groups.group(word.start, word.end, WORD_COVERAGE) for word in words}
    numbers = {}
    for group in assignments.values():
        if group is not None and group not in numbers:
            numbers[group] = len(numbers) + 1

    # Соседние слова одного непрерывного участка речи описывают одну опору,
    # в том числе если GigaAM оформил их разными исходными репликами.
    spoken = defaultdict(list)
    previous_group, previous_end, utterance = None, ZERO, -1
    for word in words:
        group = assignments[word.key]
        if group is None:
            continue
        if group != previous_group or word.start - previous_end >= FRESH:
            utterance += 1
            previous_end = word.end
        previous_group, previous_end = group, max(previous_end, word.end)
        spoken[group].append(((word.start + word.end) / 2, utterance))
    spoken = defaultdict(lambda: WordCenters([]), {
        group: WordCenters(sorted(centers))
        for group, centers in spoken.items()
    })
    by_key = {word.key: word for word in words}
    caption_spans = []
    for name, keys in caption_supports:
        if all(direct.get(key) == name and key in by_key for key in keys):
            caption_spans.append((name, min(by_key[key].start for key in keys),
                                  max(by_key[key].end for key in keys)))
    direct_words = [(direct[word.key], assignments[word.key])
                     for word in words if word.key in direct]
    names = infer_names(groups, windows, caption_spans, direct_words, spoken)

    authors = {}
    counts = Counter(groups=len(numbers))
    for word in words:
        key = word.key
        group = assignments[key]
        direct_name = direct.get(key)
        if direct_name:
            counts["direct"] += 1
        if group is None:
            authors[key] = direct_name
            counts["acoustic_unknown"] += 1
        else:
            counts["numbered"] += 1
            inherited, source = names.get(group, (None, None))
            if inherited and not direct_name:
                counts[source] += 1
            name = direct_name or inherited
            label = f"Спикер {numbers[group]}"
            authors[key] = f"{label} ({name})" if name else label
    return authors, assignments, counts
