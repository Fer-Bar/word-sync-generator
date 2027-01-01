"""Word-timed lyric references from the public Better Lyrics API.

The documented API (https://docs.betterlyrics.org) serves syllable-synced TTML, free of charge,
for songs already in its cache. Its cache key is the song, artist, album and duration that the
Better Lyrics extension reads from YouTube Music, so this module tries the few keys a listener
of the same recording would have produced, within the documented rate limits, and converts the
TTML to LyricsFile lines. It never uses the extension's internal API, which its terms reserve.

This module is uploaded next to the Colab pipeline, so it only imports the standard library.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterable
from typing import Any

API_URL = "https://api.betterlyrics.org/getLyrics"
HOMEPAGE_URL = "https://better-lyrics.boidu.dev/"
USER_AGENT = "word-sync-generator (+https://github.com/Fer-Bar/word-sync-generator)"
MAX_QUERIES = 5
MAX_RESPONSE_BYTES = 2_000_000
QUERY_BUDGET_SECONDS = 30.0

_TT = "{http://www.w3.org/ns/ttml}"
_TTM = "{http://www.w3.org/ns/ttml#metadata}"
_ITUNES = "{http://music.apple.com/lyric-ttml-internal}"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_KNOWN_PREFIXES = {
    "ttm": "http://www.w3.org/ns/ttml#metadata",
    "tts": "http://www.w3.org/ns/ttml#styling",
    "ttp": "http://www.w3.org/ns/ttml#parameter",
    "itunes": "http://music.apple.com/lyric-ttml-internal",
}


class ProviderUnavailable(RuntimeError):
    """Rate limits, outages or network failures that further queries in this run cannot fix."""


def youtube_music_artist(artist: str) -> str:
    """Join credited artists the way YouTube Music bylines do: "A & B", "A, B & C"."""
    names = [name.strip() for name in re.split(r",\s*|\s+&\s+", artist) if name.strip()]
    if len(names) < 2:
        return artist.strip()
    return f"{', '.join(names[:-1])} & {names[-1]}"


def query_variants(
    metadata: dict[str, Any], editions: Iterable[dict[str, Any]] = (), *, limit: int = MAX_QUERIES,
) -> list[dict[str, Any]]:
    """Return likely cache keys, most likely first, without duplicates.

    The album decides between Apple's word-timed and line-timed entries for one song, so after
    the source's own album come the catalog ``editions`` (``albumName``, ``duration``), the
    single named after the song, and finally no album, as YouTube Music sends for videos.
    The audio's duration is used whenever known: the cache only tolerates a second or two.
    """
    song = str(metadata.get("track") or metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not song or not artist:
        return []
    duration = _whole_seconds(metadata.get("duration"))
    pairs = []
    if metadata.get("album"):
        pairs.append((str(metadata["album"]).strip(), duration))
    for edition in editions:
        album = str(edition.get("albumName") or "").strip()
        if album:
            pairs.append((album, duration or _whole_seconds(edition.get("duration"))))
    pairs.append((song, duration))
    if not metadata.get("album"):
        pairs.append(("", duration))
    artists = [artist, youtube_music_artist(artist)]
    queries, seen = [], set()
    for album, seconds in pairs:
        for name in artists:
            query = {"s": song, "a": name, "al": album, "d": seconds}
            key = tuple(str(value).strip().casefold() for value in query.values())
            if seconds and key not in seen:
                seen.add(key)
                queries.append(query)
    return queries[:limit]


def fetch_ttml(
    query: dict[str, Any], *, opener: Callable[..., Any] | None = None, timeout: float = 15,
) -> tuple[str | None, dict[str, Any]]:
    """Return ``(ttml, report)`` for a cached song, ``(None, report)`` for a miss.

    Raises ``ProviderUnavailable`` when the service cannot answer this run any more.
    """
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(
        f"{API_URL}?{urllib.parse.urlencode(query)}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with opener(request, timeout=timeout) as response:
            headers = {key.lower(): value for key, value in response.headers.items()}
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        headers = {key.lower(): value for key, value in (error.headers or {}).items()}
        report = {"status": error.code, "cache": headers.get("x-cache-status"),
                  "rate_limit": headers.get("x-ratelimit-type")}
        if error.code in {401, 404}:
            # 401: not cached (keys are not issued); 404: known to have no lyrics.
            return None, {**report, "reason": "not_cached" if error.code == 401 else "not_found"}
        if error.code == 429 and headers.get("x-ratelimit-type") == "cached":
            # The cached tier still serves hits; a 429 there only means this key is not cached.
            return None, {**report, "reason": "not_cached"}
        raise ProviderUnavailable(f"Better Lyrics HTTP {error.code}") from error
    except (OSError, ValueError) as error:
        raise ProviderUnavailable(f"Better Lyrics {type(error).__name__}: {error}") from error
    report = {"status": 200, "cache": headers.get("x-cache-status"), "rate_limit": headers.get("x-ratelimit-type")}
    if len(body) > MAX_RESPONSE_BYTES:
        return None, {**report, "reason": "oversized_response"}
    try:
        ttml = json.loads(body.decode("utf-8")).get("ttml")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return None, {**report, "reason": "invalid_response"}
    if not isinstance(ttml, str) or not ttml.strip():
        return None, {**report, "reason": "empty_response"}
    return ttml, report


def ttml_document(ttml: str, *, title: str, duration_ms: int | None = None) -> dict[str, Any]:
    """Convert TTML to LyricsFile lines, merging syllables into words.

    Agents and background vocals are kept and no onset is moved; see ``_repair_channel_overlaps``
    for the two repairs LyricsFile's sequential channels require. Raises ``ValueError`` for
    malformed, untimed or internally out-of-order documents.
    """
    root = _parse_ttml(ttml)
    body = root.find(f"{_TT}body")
    if body is None:
        raise ValueError("TTML has no body")
    lines = []
    for paragraph in body.iter(f"{_TT}p"):
        line = _paragraph_line(paragraph)
        if line is not None:
            lines.append(line)
    if not lines:
        raise ValueError("TTML has no timed lyric lines")
    repaired, moved = _repair_channel_overlaps(lines)
    worded = sum(bool(line.get("words")) for line in lines)
    metadata: dict[str, Any] = {"title": title}
    language = root.get(_XML_LANG)
    if isinstance(language, str) and language.strip():
        metadata["language"] = language.strip()
    if duration_ms:
        metadata["duration_ms"] = int(duration_ms)
    return {
        "version": "1.0",
        "metadata": metadata,
        "lines": lines,
        "sync": "word" if worded == len(lines) else "line" if not worded else "mixed",
        "repaired_word_ends": repaired,
        "overlap_lanes": moved,
    }


def reference_record(ttml: str, query: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Describe a TTML response with the catalog fields the reference pipeline compares."""
    document = ttml_document(ttml, title=query["s"], duration_ms=int(query["d"]) * 1000 if query.get("d") else None)
    sync = document.pop("sync")
    repairs = {"shortened_word_ends": document.pop("repaired_word_ends"),
               "overlap_lanes": document.pop("overlap_lanes")}
    return {
        "provider": "betterlyrics",
        "id": None,
        # The API returns lyrics only; identity and duration are the cache key that matched.
        "trackName": query["s"],
        "artistName": query["a"],
        "albumName": query["al"] or None,
        "duration": query["d"],
        "instrumental": False,
        "plainLyrics": "\n".join(line["text"] for line in document["lines"]),
        "document": document,
        "sync": sync,
        "repairs": repairs,
        "api": {"url": API_URL, "query": query, "cache_status": report.get("cache"),
                "attribution": HOMEPAGE_URL},
        "ttml": ttml,
    }


def fetch_reference(
    metadata: dict[str, Any],
    editions: Iterable[dict[str, Any]] = (),
    *,
    accept: Callable[[dict[str, Any]], str | None] = lambda record: None,
    opener: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return the first accepted word-timed record, else the first accepted line-timed one.

    ``accept`` returns a rejection reason, or ``None`` to accept a record for this audio.
    """
    queries = query_variants(metadata, editions)
    attempts: list[dict[str, Any]] = []
    fallback = None
    began = clock()
    for index, query in enumerate(queries):
        if index and clock() - began > QUERY_BUDGET_SECONDS:
            attempts.append({"query": query, "reason": "time_budget_exhausted"})
            break
        if index:
            sleep(0.25)  # Keep well under the documented per-IP burst.
        try:
            ttml, report = fetch_ttml(query, opener=opener)
        except ProviderUnavailable as error:
            attempts.append({"query": query, "reason": "unavailable", "error": str(error)})
            return fallback, {"status": "unavailable" if fallback is None else "matched", "attempts": attempts}
        attempt = {"query": query, **report}
        attempts.append(attempt)
        if ttml is None:
            continue
        try:
            record = reference_record(ttml, query, report)
        except ValueError as error:
            attempt["rejected"] = f"invalid_ttml: {error}"
            continue
        try:
            rejection = accept(record)
        except (KeyError, TypeError, ValueError) as error:
            rejection = f"unusable: {error}"
        attempt.update(sync=record["sync"], lines=len(record["document"]["lines"]))
        if rejection:
            attempt["rejected"] = rejection
            continue
        if record["sync"] == "word":
            return record, {"status": "matched", "attempts": attempts}
        fallback = fallback or record
    return fallback, {"status": "matched" if fallback else "no_match", "attempts": attempts}


def _whole_seconds(value: Any) -> int | None:
    try:
        seconds = round(float(value))
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _parse_ttml(ttml: str) -> ElementTree.Element:
    if len(ttml) > MAX_RESPONSE_BYTES:
        raise ValueError("TTML is too large")
    # Lyrics never need a DTD; refusing one also rules out entity expansion attacks.
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", ttml, flags=re.IGNORECASE):
        raise ValueError("TTML must not declare a document type or entities")
    problem = None
    # Some cached responses keep the quotes escaped from a double JSON encoding.
    for candidate in (ttml, ttml.replace('\\"', '"')):
        try:
            return ElementTree.fromstring(_bind_prefixes(candidate))
        except ElementTree.ParseError as error:
            problem = error
    raise ValueError(f"Malformed TTML: {problem}")


def _bind_prefixes(ttml: str) -> str:
    """Declare namespace prefixes that some TTML files use without binding them."""
    root = re.search(r"<tt\b[^>]*>", ttml)
    if root is None:
        return ttml
    declared = set(re.findall(r"xmlns:([A-Za-z][\w.-]*)\s*=", root.group(0))) | {"xml", "xmlns"}
    used = set(re.findall(r"</?([A-Za-z][\w.-]*):", ttml)) | set(re.findall(r"\s([A-Za-z][\w.-]*):[\w.-]+\s*=", ttml))
    missing = sorted(used - declared)
    if not missing:
        return ttml
    bindings = "".join(f' xmlns:{prefix}="{_KNOWN_PREFIXES.get(prefix, f"urn:unbound:{prefix}")}"'
                       for prefix in missing)
    return ttml.replace(root.group(0), root.group(0)[:-1] + bindings + ">", 1)


def _milliseconds(value: str | None) -> int:
    """Parse TTML clock (HH:MM:SS.mmm, M:SS.mmm, SS.mmm) and offset (1.5s, 300ms) times."""
    if value is None:
        raise ValueError("Timed element without begin/end")
    text = value.strip()
    offset = re.fullmatch(r"(\d+(?:\.\d+)?)(h|m|s|ms)", text)
    if offset:
        factor = {"h": 3_600_000, "m": 60_000, "s": 1000, "ms": 1}[offset[2]]
        return round(float(offset[1]) * factor)
    parts = text.split(":")
    if not 1 <= len(parts) <= 3 or not all(re.fullmatch(r"\d+(?:\.\d+)?", part) for part in parts):
        raise ValueError(f"Unsupported TTML time: {value!r}")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return round(seconds * 1000)


def _collect(element: ElementTree.Element, background: bool, tokens: list[tuple]) -> None:
    """Flatten a line into untimed text and timed syllables, in document order."""
    if element.text:
        tokens.append(("text", element.text, background))
    for child in element:
        if child.tag == f"{_TT}span":
            in_background = background or child.get(f"{_TTM}role") == "x-bg"
            timed_inside = any(node.get("begin") for node in child.iter(f"{_TT}span") if node is not child)
            if child.get("begin") is not None and not timed_inside:
                text = "".join(child.itertext())
                tokens.append(("syllable", text, _milliseconds(child.get("begin")),
                               _milliseconds(child.get("end")), in_background))
            else:
                _collect(child, in_background, tokens)
        elif child.tag == f"{_TT}br":
            tokens.append(("text", " ", background))
        if child.tail:
            tokens.append(("text", child.tail, background))


def _paragraph_line(paragraph: ElementTree.Element) -> dict[str, Any] | None:
    tokens: list[tuple] = []
    background = paragraph.get(f"{_TTM}role") == "x-bg"
    _collect(paragraph, background, tokens)
    words: list[dict[str, Any]] = []
    # Whitespace, inside a syllable or between spans, is the only word boundary: "Lo"+"ca" is one word.
    boundary, prefix, untimed_words = True, "", False
    for kind, text, *timing in tokens:
        core = text.strip()
        boundary = boundary or text[:1].isspace()
        if kind == "text":
            # Untimed punctuation joins the word it touches: "word," or "(word". Untimed words
            # cannot be placed, so the line keeps only its own timing instead of guessed words.
            untimed_words = untimed_words or any(character.isalnum() for character in core)
            if core and words and not boundary:
                words[-1]["text"] += core
            else:
                prefix += core
            boundary = boundary or not core or text[-1:].isspace()
            continue
        start, end, in_background = timing
        if not core:
            boundary = True
            continue
        if end <= start:
            raise ValueError(f"Syllable {core!r} has no duration")
        if boundary or not words or words[-1]["background"] != in_background:
            words.append({"text": prefix + core, "start_ms": start, "end_ms": end, "background": in_background})
        else:
            words[-1]["text"] += prefix + core
            words[-1]["end_ms"] = max(words[-1]["end_ms"], end)
        prefix, boundary = "", text[-1:].isspace()
    if prefix and words:
        words[-1]["text"] += prefix
    agent = paragraph.get(f"{_TTM}agent")
    line: dict[str, Any] = {}
    if words and untimed_words:
        text = " ".join("".join(paragraph.itertext()).split())
        begin, end = paragraph.get("begin"), paragraph.get("end")
        line.update(text=text, start_ms=_milliseconds(begin) if begin else min(w["start_ms"] for w in words),
                    end_ms=_milliseconds(end) if end else max(w["end_ms"] for w in words))
    elif words:
        _parenthesize_backgrounds(words)
        for index, word in enumerate(words):
            word["text"] += " " if index + 1 < len(words) else ""
            if word.pop("background"):
                word["isBackground"] = True
        line["text"] = "".join(word["text"] for word in words)
        line["start_ms"] = min(word["start_ms"] for word in words)
        line["end_ms"] = max(word["end_ms"] for word in words)
        line["words"] = words
    else:
        text = " ".join("".join(paragraph.itertext()).split())
        if not text or paragraph.get("begin") is None:
            return None
        line.update(text=text, start_ms=_milliseconds(paragraph.get("begin")),
                    end_ms=_milliseconds(paragraph.get("end")))
    if line["end_ms"] <= line["start_ms"]:
        raise ValueError(f"Line {line['text']!r} has no duration")
    if isinstance(agent, str) and agent.strip():
        line["agent"] = agent.strip()
    return line


def _parenthesize_backgrounds(words: list[dict[str, Any]]) -> None:
    """Mark each background run with parentheses, the convention the aligner reads from text."""
    index = 0
    while index < len(words):
        if not words[index]["background"]:
            index += 1
            continue
        stop = index
        while stop + 1 < len(words) and words[stop + 1]["background"]:
            stop += 1
        if not words[index]["text"].startswith("("):
            words[index]["text"] = "(" + words[index]["text"]
        if not words[stop]["text"].endswith(")"):
            words[stop]["text"] += ")"
        index = stop + 1


def _repair_channel_overlaps(lines: list[dict[str, Any]]) -> tuple[int, int]:
    """Make each vocal channel sequential, as LyricsFile requires, without moving any onset.

    An end that runs past the next onset of its channel is shortened to it. A line that starts
    before the previous line of its channel has even begun is a simultaneous voice sharing one
    agent (ad-libs credited to a group, for example); it moves to a numbered lane of that agent,
    such as ``v2000.2``. Returns the number of shortened ends and of lines moved to a lane.
    """
    last: dict[tuple[str, bool], tuple[dict[str, Any], dict[str, Any]]] = {}
    repaired = moved = 0
    for line in lines:
        items = line.get("words") or [{"start_ms": line["start_ms"], "end_ms": line["end_ms"], "whole_line": True}]
        base = line.get("agent") or ""
        agent, lane = base, 1
        while any(
            (agent, bool(item.get("isBackground"))) in last
            and item["start_ms"] <= last[(agent, bool(item.get("isBackground")))][1]["start_ms"]
            for item in _first_items_by_channel(items)
        ):
            lane += 1
            agent = f"{base or 'v1'}.{lane}"
        if agent != base:
            line["agent"] = agent
            moved += 1
        for item in items:
            channel = (agent, bool(item.get("isBackground")))
            if channel in last:
                earlier_line, earlier = last[channel]
                if item["start_ms"] < earlier["end_ms"]:
                    if item["start_ms"] <= earlier["start_ms"]:
                        raise ValueError("TTML words are out of order within one line")
                    earlier["end_ms"] = item["start_ms"]
                    repaired += 1
                    earlier_line["end_ms"] = (earlier["end_ms"] if earlier.get("whole_line")
                                              else max(word["end_ms"] for word in earlier_line["words"]))
            last[channel] = (line, item)
    return repaired, moved


def _first_items_by_channel(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    first: dict[bool, dict[str, Any]] = {}
    for item in items:
        first.setdefault(bool(item.get("isBackground")), item)
    return list(first.values())
