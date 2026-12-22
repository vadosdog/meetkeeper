"""Локальная сборка транскрипта из записи MeetKeeper."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import os
import re
from pathlib import Path
import signal
import stat
import sys
import tempfile
import time
import wave

from . import meet_speakers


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
                        label.encode("utf-8")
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
    if sidecar.is_symlink() or sidecar.exists():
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


class CaptionRepliesError(ValueError):
    def __init__(self, connections):
        super().__init__("формат реплики субтитров")
        self.connections = connections


def read_captions(sidecar, duration):
    def stamp(value, low, high):
        value = meet_speakers.stamp(value, high)
        if value < low:
            raise ValueError("границы субтитров")
        return value

    fd = os.open(sidecar, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("ожидался файл субтитров")
        with os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
            data = json.load(stream, parse_float=Decimal, parse_constant=reject_constant)
    finally:
        os.close(fd)
    if data["platform"] != "google_meet" or not isinstance(data["connections"], list):
        raise ValueError("формат субтитров")
    connections = []
    captions = defaultdict(list)
    previous_end = ZERO
    for connection in data["connections"]:
        first = stamp(connection["start"], previous_end, duration)
        last = stamp(connection["end"], first, duration)
        previous_end = last
        gaps = []
        previous_gap_end = first
        if not isinstance(connection["gaps"], list):
            raise ValueError("формат пропусков субтитров")
        for low, high in connection["gaps"]:
            low = stamp(low, previous_gap_end, last)
            high = stamp(high, low, last)
            if low < high:
                gaps.append((low, high))
            previous_gap_end = high
        connections.append((first, last, gaps))
    try:
        if not isinstance(data["replies"], list):
            raise ValueError("формат списка реплик субтитров")
        for reply in data["replies"]:
            index = reply["connection"]
            name = reply["name"]
            text = reply["text"]
            if (type(index) is not int or not 0 <= index < len(connections) or not isinstance(text, str)
                    or name is not None and not isinstance(name, str)):
                raise ValueError("формат реплики субтитров")
            # JSON допускает одиночный суррогат, UTF-8 его не записывает.
            text.encode("utf-8")
            if name is not None:
                name.encode("utf-8")
            first, last, _ = connections[index]
            start = stamp(reply["start"], first, last)
            last_text_at = stamp(reply.get("last_text_at", start), start, last)
            captions[index].append(Caption(start, last_text_at, " ".join((name or "").split()) or None,
                                           tuple(tokens(text))))
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise CaptionRepliesError(connections) from error
    return connections, captions


@dataclass(frozen=True)
class Caption:
    start: Decimal
    last_text_at: Decimal
    name: str | None
    sequence: tuple[str, ...]


@dataclass(frozen=True)
class Match:
    first_token: int
    past_token: int
    start: Decimal
    end: Decimal
    words: tuple


class AudioWords:
    def __init__(self, words, first, last):
        self.tokens = []
        self.positions = defaultdict(list)
        self.starts = {}
        self.ends = set()
        previous = None
        for key, start, end, pieces in words:
            if not (first <= start < last or start < first < end):
                continue
            if not pieces or not first <= start < end <= last:
                self.tokens.append(None)
                previous = None
                continue
            if previous is not None:
                previous_key, previous_end = previous
                gap = start - previous_end
                if gap >= PAUSE or (key[0] != previous_key[0]
                                    and not (abs(key[0] - previous_key[0]) == 1
                                             and ZERO <= gap <= Decimal("0.75"))):
                    self.tokens.append(None)
            offset = len(self.tokens)
            self.starts[offset] = (key, start, end)
            self.positions[pieces[0]].append(offset)
            self.tokens.extend(pieces)
            self.ends.add(len(self.tokens))
            previous = key, end

    def matches(self, sequence):
        for offset in self.positions[sequence[0]]:
            limit = offset + len(sequence)
            if limit not in self.ends or self.tokens[offset:limit] != list(sequence):
                continue
            words = [self.starts[index] for index in range(offset, limit) if index in self.starts]
            yield Match(offset, limit, words[0][1], max(end for _, _, end in words),
                        tuple(key for key, _, _ in words))


@dataclass(frozen=True)
class Evidence:
    block: int
    caption: Caption
    match: Match
    accepted: bool
    full: bool

    def conflicts_with(self, other):
        if self.block == other.block or self.caption.name == other.caption.name:
            return False
        first, second = self.match, other.match
        if (first.first_token < second.past_token and second.first_token < first.past_token
                or first.start < second.end and second.start < first.end):
            return True
        if not other.accepted or not other.caption.name:
            return False
        disjoint_observations = (self.caption.last_text_at < other.caption.start
                                 or other.caption.last_text_at < self.caption.start)
        return ((self.full and other.full or disjoint_observations)
                and (self.caption.start - other.caption.start) * (first.start - second.start) < ZERO)


def caption_evidence(index, caption, audio, gaps):
    sequence = caption.sequence
    short = caption.last_text_at - caption.start <= 8
    if short and len(sequence) >= 3:
        full_matches = list(audio.matches(sequence))
        if len(full_matches) == 1:
            match, = full_matches
            accepted = (caption_full_time(caption, match)
                        and not overlaps(match.start, match.end, gaps))
            yield Evidence(index, caption, match, accepted, full=True)

    for offset, anchor in caption_anchors(sequence):
        matches = anchor_matches(caption, audio, offset, anchor)
        for match in matches:
            yield Evidence(index, caption, match, len(matches) == 1, full=False)


def caption_full_time(caption, match):
    return (caption.start - 5 <= match.start <= caption.start + 2
            and match.end <= caption.last_text_at + 2)


def caption_windows(caption):
    size = len(caption.sequence)
    if caption.last_text_at - caption.start <= 8:
        yield 0, size, caption.start - 5, caption.last_text_at + 2
    else:
        yield 0, min(12, size), caption.start - 5, caption.start + 2
        yield max(0, size - 12), size, caption.last_text_at - 5, caption.last_text_at + 2


def informative_anchor(anchor):
    return len(set(anchor)) >= 4 and sum(len(token) >= 4 for token in anchor) >= 3


def caption_anchors(sequence):
    windows = [sequence[i:i + 5] for i in range(len(sequence) - 4)]
    counts = Counter(windows)
    return ((i, anchor) for i, anchor in enumerate(windows)
            if counts[anchor] == 1 and informative_anchor(anchor))


def anchor_matches(caption, audio, offset, anchor, *, middle=False):
    limits = [(caption.start - 5, caption.last_text_at + 2)] if middle else [
        (low, high) for first, last, low, high in caption_windows(caption)
        if first <= offset and offset + 5 <= last
    ]
    return [match for match in audio.matches(anchor)
            if match.end - match.start <= 7
            and any(low <= match.start and match.end <= high for low, high in limits)]


def unique_anchors(caption, audio, *, middle=False):
    anchors = {}
    for offset, anchor in caption_anchors(caption.sequence):
        matches = anchor_matches(caption, audio, offset, anchor, middle=middle)
        if len(matches) == 1:
            anchors[offset] = matches[0].words
    return anchors


def overlaps(start, end, intervals):
    return any(low < end and start < high for low, high in intervals)


@dataclass(frozen=True)
class ReplyCandidate:
    evidence: Evidence
    cc_range: tuple[int, int]
    confirmed: tuple
    whole: bool
    exact: bool


def optimal_alignments(spoken, shown, budget):
    """Перебирает оптимальные выравнивания в полосе допустимой правки."""
    unreachable = budget + 1
    distance = {(0, 0): 0}
    for i in range(len(spoken) + 1):
        for j in range(max(0, i - budget), min(len(shown), i + budget) + 1):
            if i or j:
                distance[i, j] = min(
                    distance.get((i - 1, j), unreachable) + 1,
                    distance.get((i, j - 1), unreachable) + 1,
                    distance.get((i - 1, j - 1), unreachable)
                    + (not i or not j or spoken[i - 1] != shown[j - 1]),
                )
    end = len(spoken), len(shown)
    if distance.get(end, unreachable) > budget:
        return

    stack = [(end, ())]
    while stack:
        (i, j), steps = stack.pop()
        if not (i or j):
            yield steps[::-1]
            continue
        if i and j:
            equal = spoken[i - 1] == shown[j - 1]
            if distance.get((i - 1, j - 1), unreachable) + (not equal) == distance[i, j]:
                stack.append(((i - 1, j - 1), steps + (((i - 1, j - 1) if equal else None),)))
        for previous in ((i - 1, j), (i, j - 1)):
            if distance.get(previous, unreachable) + 1 == distance[i, j]:
                stack.append((previous, steps + (None,)))


def informative_edge(edge):
    return len({token for token in edge if len(token) >= 4}) >= 2


def two_informative_edges(sequence):
    return (len(sequence) >= 6 and informative_edge(sequence[:3])
            and informative_edge(sequence[-3:]))


def matches_anchor(anchors, offset, word_starts, first, last):
    return anchors.get(offset) == tuple(key for i, key in word_starts.items() if first <= i < last)


def alignment_words(words, spoken, shown, offset, anchors, in_gap):
    size = max(len(spoken), len(shown))
    budget = min(size // 5, size * 15 // 100) if in_gap else size // 5
    max_run = 1 if in_gap else 2
    word_ranges = []
    position = 0
    for key, start, end, pieces in words:
        word_ranges.append((range(position, position + len(pieces)), key, start, end))
        position += len(pieces)

    confirmed = None
    ambiguous = False
    for index, steps in enumerate(optimal_alignments(spoken, shown, budget)):
        # При множестве оптимальных путей безопасно отказаться от расширения.
        if index == 128:
            return ()

        matched = dict(step for step in steps if step is not None)
        direct = [item for item in word_ranges if all(i in matched for i in item[0])]
        left = next((i for i, step in enumerate(steps) if step is None), len(steps))
        right = next((i for i, step in enumerate(reversed(steps)) if step is None), len(steps))
        left = max((part.stop for part, *_ in direct if part.stop <= left), default=0)
        right = max((len(spoken) - part.start for part, *_ in direct
                     if part.start >= len(spoken) - right), default=0)
        weak_edges = (min(left, right) < 2 or not any(len(token) >= 4 for token in spoken[:left])
                      or not any(len(token) >= 4 for token in spoken[len(spoken) - right:]))
        long_run = any(all(step is None for step in steps[i:i + max_run + 1])
                       for i in range(len(steps) - max_run))

        # Якорь начинается и оканчивается на границе целого слова.
        starts = {part.start: key for part, key, *_ in direct}
        ends = {part.stop for part, *_ in direct}
        has_anchor = any(
            start + 5 in ends
            and all(matched.get(start + j) == matched[start] + j for j in range(5))
            and matches_anchor(anchors, matched[start] + offset, starts, start, start + 5)
            for start in starts
        )
        strong_edges = min(left, right) >= 3 and two_informative_edges(spoken)
        if in_gap:
            supported = (len(spoken) >= 8 and strong_edges and len(matched) * 100 >= size * 85
                         and all(start - end <= Decimal("1.5")
                                 for (_, _, _, end), (_, _, start, _) in zip(direct, direct[1:])))
        else:
            supported = has_anchor or strong_edges
        if weak_edges or long_run or not supported:
            ambiguous = True
            continue

        keys = tuple(key for _, key, _, _ in direct)
        if confirmed is not None and keys != confirmed:
            return ()
        confirmed = keys
    # Неоднозначное положение участвует в проверке повторов и конфликтов.
    if confirmed is not None and ambiguous:
        return ()
    return confirmed


def candidate_spans(replies, first, last):
    """Индексирует начала слов, сохраняя границы исходных реплик."""
    positions = defaultdict(list)
    for reply in replies:
        for index, (_, start, end, pieces) in enumerate(reply):
            if pieces and first <= start < end <= last:
                positions[pieces[0]].append((reply, index))
    return positions


def reply_candidates(block, caption, positions, audio, first, last, gaps, *, middle=False):
    sequence = caption.sequence
    short = caption.last_text_at - caption.start <= 8
    anchors = unique_anchors(caption, audio, middle=middle)
    weak_unique = len(sequence) >= 3 and short and sum(1 for _ in audio.matches(sequence)) == 1
    limits = ([(0, len(sequence), caption.start - 5, caption.last_text_at + 2)]
              if middle else caption_windows(caption))
    for left, right, low, high in limits:
        for cc_start in range(left, right - 2):
            for reply, start_index in positions.get(sequence[cc_start], ()):
                start = reply[start_index][1]
                if not low <= start < high:
                    continue
                spoken = []
                end = start
                for index in range(start_index, len(reply)):
                    _, word_start, word_end, pieces = reply[index]
                    if not pieces or not first <= word_start < word_end <= min(last, high):
                        break
                    end = max(end, word_end)
                    spoken.extend(pieces)
                    if len(spoken) >= 2 and spoken[1] != sequence[cc_start + 1]:
                        break
                    size = len(spoken)
                    if size * 4 > (right - cc_start) * 5:
                        break
                    if size < 3:
                        continue
                    words = reply[start_index:index + 1]
                    keys = tuple(key for key, *_ in words)
                    whole = not start_index and index == len(reply) - 1
                    in_gap = overlaps(start, end, gaps)
                    shortest = max(3, (size * 4 + 4) // 5)
                    longest = min(right - cc_start, size * 5 // 4)
                    for cc_end in range(cc_start + shortest, cc_start + longest + 1):
                        shown = sequence[cc_start:cc_end]
                        if spoken[:2] != list(shown[:2]) or spoken[-2:] != list(shown[-2:]):
                            continue
                        full = cc_start == 0 and cc_end == len(sequence)
                        if short and full and start > caption.start + 2:
                            continue
                        exact = spoken == list(shown)
                        short_witness = exact and full and short
                        if exact:
                            starts = {}
                            position = 0
                            for key, _, _, pieces in words:
                                starts[position] = key
                                position += len(pieces)
                            boundaries = starts.keys() | {position}
                            has_anchor = any(
                                i + 5 in boundaries
                                and matches_anchor(anchors, cc_start + i, starts, i, i + 5)
                                for i in starts
                            )
                            informative = has_anchor or two_informative_edges(spoken)
                            if (in_gap and not (full or middle)
                                    or not (short_witness or informative)):
                                continue
                            accepted = informative or weak_unique
                            confirmed = keys
                        else:
                            confirmed = alignment_words(words, spoken, shown, cc_start, anchors, in_gap)
                            if confirmed is None:
                                continue
                            accepted = bool(confirmed)
                        match = Match(0, 0, start, end, keys)
                        item = Evidence(block, caption, match, accepted, full)
                        yield ReplyCandidate(item, (cc_start, cc_end), confirmed, whole, exact)


def unique_candidate(candidate, placements):
    keys = candidate.evidence.match.words
    first, last = candidate.cc_range
    for other in placements:
        if other == candidate:
            continue
        low, high = other.cc_range
        if (other.evidence.match.words == keys or (first, last) == (low, high)
                or other.whole and first < high and low < last):
            return False
    return True


def nearby_anchors(caption, audio):
    return {
        offset: tuple(match for match in audio.matches(anchor)
                      if caption.start - 5 <= match.start and match.end <= caption.last_text_at + 2
                      and match.end - match.start <= 7)
        for offset, anchor in caption_anchors(caption.sequence)
    }


def context_area(candidate, anchors, audio, gaps):
    first, last = candidate.cc_range
    start, end = candidate.evidence.match.start, candidate.evidence.match.end
    left = []
    right = []
    for offset, matches in anchors.items():
        if first - 12 <= offset <= first - 5:
            nearby = [match for match in matches if start - 7 <= match.start and match.end <= start]
            if len(nearby) == 1:
                left.append((offset, nearby[0].start, nearby[0].end))
        if last <= offset <= last + 7:
            nearby = [match for match in matches if end <= match.start and match.end <= end + 7]
            if len(nearby) == 1:
                right.append((offset, nearby[0].start, nearby[0].end))

    # Якоря одной стороны могут перекрывать друг друга. Их порядок должен сохраняться.
    if any((start, end) > (next_start, next_end)
           for side in (left, right)
           for (_, start, end), (_, next_start, next_end) in zip(side, side[1:])):
        return
    if candidate.exact:
        areas = [(left[-1][1], end)] if left else []
        if right:
            areas.append((start, right[0][2]))
    elif left and right:
        areas = [(left[-1][1], right[0][2])]
    else:
        return
    for low, high in areas:
        if not candidate.exact and overlaps(low, high, gaps):
            continue
        previous_end = low
        for _, word_start, word_end in audio.starts.values():
            if low <= word_start < high:
                if word_start - previous_end >= PAUSE:
                    break
                previous_end = max(previous_end, word_end)
        else:
            yield low, high


def middle_candidates(index, caption, positions, audio, first, last, gaps, edge_placements):
    if caption.last_text_at - caption.start <= 8:
        return
    placements = set(reply_candidates(index, caption, positions, audio, first, last, gaps, middle=True))
    anchors = nearby_anchors(caption, audio)
    for candidate in placements - edge_placements:
        if (not candidate.whole or not candidate.evidence.accepted
                or not unique_candidate(candidate, placements)):
            continue
        if candidate.exact:
            low, high = candidate.cc_range
            sequence = caption.sequence[low:high]
            if (len(sequence) < 8 or len({token for token in sequence if len(token) >= 4}) < 5
                    or sum(caption.sequence[i:i + len(sequence)] == sequence
                           for i in range(len(caption.sequence) - len(sequence) + 1)) != 1
                    or sum(1 for _ in audio.matches(sequence)) != 1):
                continue
        for area in context_area(candidate, anchors, audio, gaps):
            yield candidate, area


def short_caption_competitors(index, caption, audio):
    if caption.last_text_at - caption.start <= 8 and len(caption.sequence) >= 3:
        for match in audio.matches(caption.sequence):
            if caption_full_time(caption, match):
                yield Evidence(index, caption, match, accepted=False, full=True)


def extend_authors(authors, replies, audio, blocks, evidence, first, last, gaps, supports):
    positions = candidate_spans(replies, first, last)
    competitors = [*evidence]
    eligible = []
    for index, caption in enumerate(blocks):
        competitors.extend(short_caption_competitors(index, caption, audio))
        placements = set(reply_candidates(index, caption, positions, audio, first, last, gaps))
        for candidate in placements:
            item = candidate.evidence
            if candidate.whole:
                competitors.append(item)
            if candidate.whole and item.accepted and unique_candidate(candidate, placements):
                eligible.append((candidate, (item.match.start, item.match.end)))
        for candidate, area in middle_candidates(index, caption, positions, audio, first, last, gaps,
                                                 placements):
            competitors.append(candidate.evidence)
            eligible.append((candidate, area))

    # Сначала сверяем с прежней картой. Приблизительно совпавшая часть имени не снимает.
    def opposed_in_context(candidate, area, other):
        item = candidate.evidence
        if item.block == other.block or item.caption.name == other.caption.name:
            return False
        start, end = area
        return (start < item.match.start and other.match.start < item.match.start
                and start < other.match.end
                or item.match.end < end and item.match.end < other.match.end
                and other.match.start < end)

    eligible = [(candidate, area) for candidate, area in eligible
                if area == (candidate.evidence.match.start, candidate.evidence.match.end)
                or not any(opposed_in_context(candidate, area, other) for other in competitors)]
    disputed = {
        key for candidate, _ in eligible for key in candidate.confirmed
        if key in authors and authors[key] != candidate.evidence.caption.name
    }
    extensions = {}
    for candidate, _ in eligible:
        item = candidate.evidence
        keys = item.match.words
        name = item.caption.name
        if (name and not any(key in disputed or (key in authors and authors[key] != name) for key in keys)
                and not any(item.conflicts_with(other) for other in competitors)):
            extensions.update(dict.fromkeys(keys, name))
            confirmed = tuple(key for key in keys if key in candidate.confirmed)
            if confirmed:
                supports.append((name, confirmed))
    for key in disputed:
        del authors[key]
    authors.update(extensions)


@dataclass
class WordAttribution:
    duration: Decimal
    authors: dict
    groups: dict = field(default_factory=dict, kw_only=True)

    def author(self, segment, word):
        return self.authors.get((segment, word))


@dataclass
class CaptionAttribution(WordAttribution):
    supports: tuple = ()
    connections: list | None = None

    @classmethod
    def from_captions(cls, segments, sidecar, duration):
        authors = {}
        supports = []
        try:
            connections, captions = read_captions(sidecar, duration)
        except CaptionRepliesError as error:
            print("Субтитры Meet недоступны", file=sys.stderr)
            return cls(duration, authors, connections=error.connections)
        except FileNotFoundError:
            if sidecar.is_symlink():
                print("Субтитры Meet недоступны", file=sys.stderr)
            return cls(duration, authors)
        except (OSError, ValueError, TypeError, KeyError, InvalidOperation, RecursionError):
            print("Субтитры Meet недоступны", file=sys.stderr)
            return cls(duration, authors)

        replies = [tuple((item.key, item.start, item.end, tokens(item.text)) for item in reply)
                   for reply in original_replies(segments)]
        words = sorted((word for reply in replies for word in reply), key=lambda word: word[1:3])
        for connection_index, (first, last, gaps) in enumerate(connections):
            audio = AudioWords(words, first, last)
            blocks = captions[connection_index]
            evidence = [item for index, caption in enumerate(blocks)
                        for item in caption_evidence(index, caption, audio, gaps)]
            for item in evidence:
                if (item.accepted and item.caption.name
                        and not any(item.conflicts_with(other) for other in evidence)):
                    for key in item.match.words:
                        authors[key] = item.caption.name
                    supports.append((item.caption.name, item.match.words))
            extend_authors(authors, replies, audio, blocks, evidence, first, last, gaps, supports)
        return cls(duration, authors, tuple(supports), connections)


@dataclass
class Reply:
    start: Decimal
    author: str | None
    words: list[str]


@dataclass(frozen=True)
class TimedWord:
    key: tuple[int, int]
    start: Decimal
    end: Decimal
    text: str


def original_replies(segments):
    for segment_index, segment in enumerate(segments):
        reply = []
        previous_end = ZERO
        if segment.words is None:
            raise ValueError("GigaAM не вернул таймкоды слов")
        for word_index, word in enumerate(sorted(segment.words, key=lambda word: word.start)):
            start, end = stamps(word)
            if not start.is_finite() or not end.is_finite() or not ZERO <= start <= end:
                raise ValueError("GigaAM вернул некорректный таймкод слова")
            if reply and start - previous_end >= PAUSE:
                yield reply
                reply = []
            reply.append(TimedWord((segment_index, word_index), start, end, word.text))
            previous_end = max(previous_end, end)
        if reply:
            yield reply


def make_replies(segments, timeline):
    replies = []
    for original in original_replies(segments):
        reply = None
        previous_group = None
        previous_end = ZERO
        for word in original:
            if word.start > timeline.duration:
                raise ValueError("таймкод слова GigaAM выходит за пределы WAV")
            if isinstance(timeline, WordAttribution):
                author = timeline.author(*word.key)
                group = timeline.groups.get(word.key)
            else:
                author = timeline.author(word.start, word.end)
                group = None
            if (reply is None or author != reply.author or group != previous_group
                    or word.start - previous_end >= PAUSE):
                reply = Reply(word.start, author, [])
                replies.append(reply)
                previous_end = word.end
            reply.words.append(word.text)
            previous_group = group
            previous_end = max(previous_end, word.end)
    return sorted(replies, key=lambda reply: reply.start)


def markdown(replies):
    paragraphs = []
    for reply in replies:
        minutes, seconds = divmod(int(reply.start), 60)
        paragraphs.append(
            f"[{minutes:02d}:{seconds:02d}] {reply.author or UNKNOWN} — {' '.join(reply.words)}"
        )
    return "\n\n".join(paragraphs or ["Речь не распознана"]) + "\n"


def check_output(path, inputs, *, optional_inputs=()):
    for source in optional_inputs:
        if path.parent.resolve() / path.name == source.parent.resolve() / source.name:
            raise ValueError("вывод совпадает с входным файлом")

    target = path.resolve()
    for source in (*inputs, *optional_inputs):
        try:
            alias = target == source.resolve() or (path.exists() and source.exists() and path.samefile(source))
        except (OSError, RuntimeError):
            # Нечитаемый источник может не иметь разрешимого пути или inode.
            if source in optional_inputs:
                continue
            raise
        if alias:
            raise ValueError("вывод совпадает с входным файлом")
    if not path.parent.is_dir():
        raise ValueError("каталог вывода отсутствует")
    if path.is_dir():
        raise ValueError("для вывода указан каталог")


def save_markdown(path, text, inputs, *, optional_inputs=()):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(text)
        check_output(path, inputs, optional_inputs=optional_inputs)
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
                        help="явно использовать обработку Google Meet")
    parser.add_argument("--community1-dir", type=Path, default=meet_speakers.default_runtime(),
                        help="каталог runtime и локальных весов Community-1")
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
        meet = args.platform == "google_meet" or is_meet(journal, sidecar)
        transcript = args.folder / "transcript.md"
        output = args.output or (args.folder / "transcript-gigaam.md" if meet else transcript)
        if meet:
            inputs = (audio, *weights)
        optional_inputs = meet_speakers.runtime_files(args.community1_dir)
        if meet:
            optional_inputs = (sidecar, journal, transcript, *optional_inputs)
        stage = "проверка локальных весов"
        missing = []
        for path in weights:
            if not path.is_file() or path.stat().st_size == 0:
                missing.append(path.name)
        if missing:
            raise ValueError(f"отсутствуют или пусты файлы {', '.join(missing)}")
        stage = "проверка пути вывода"
        check_output(output, inputs, optional_inputs=optional_inputs)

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
        notices = []
        del model
        originals = list(original_replies(segments))
        caption_connections = None
        caption_supports = ()
        platform = "Google Meet" if meet else "Телемоста"
        diagnostics_platform = "Google Meet" if meet else "Telemost"
        if meet:
            captions = CaptionAttribution.from_captions(segments, sidecar, duration)
            direct = captions.authors
            caption_connections = captions.connections
            caption_supports = captions.supports
        else:
            direct = {}
            try:
                events = SpeakerTimeline.from_journal(journal, duration)
            except (OSError, ValueError):
                print("Telemost: direct_names_unavailable", file=sys.stderr)
            else:
                for original in originals:
                    for word in original:
                        if name := events.author(word.start, word.end):
                            direct[word.key] = name
        timeline = WordAttribution(duration, direct)
        connections, windows, journal_error, disagreed = meet_speakers.inspect_journal(
            journal, duration, caption_connections,
        )
        if journal_error:
            notices.append(f"Именные события {platform} недоступны.")
            print(f"{diagnostics_platform}: journal_unavailable", file=sys.stderr)
        if disagreed and connections:
            notices.append("Голосовые группы определены на участках с согласованными границами.")
        if connections:
            try:
                maps = meet_speakers.run_model(audio, connections, duration, args.community1_dir)
            except meet_speakers.DiarizationError as error:
                notices.append("Голосовые группы недоступны.")
                print(f"Community-1: {error}", file=sys.stderr)
            else:
                authors, groups, counts = meet_speakers.group_authors(
                    originals, direct, connections, maps, windows, caption_supports=caption_supports,
                )
                timeline = WordAttribution(duration, authors, groups=groups)
                print("Community-1: " + ", ".join(f"{key}={counts[key]}" for key in (
                    "groups", "direct", "journal", "captions", "numbered", "acoustic_unknown",
                )), file=sys.stderr)
        else:
            notices.append("Голосовые группы недоступны: нет подтверждённых границ подключения.")
            print("Community-1: connections_unavailable", file=sys.stderr)
        replies = make_replies(segments, timeline)
        stage = "сохранение Markdown"
        text = markdown(replies)
        if notices:
            text = "\n\n".join(f"> {notice}" for notice in notices) + "\n\n" + text
        save_markdown(output, text, inputs, optional_inputs=optional_inputs)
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


def terminate(_signum, _frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(143)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
