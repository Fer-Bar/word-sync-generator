"""Better Lyrics TTML references: conversion, cache-key queries, HTTP handling and selection."""

import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from colab import karaoke_job as job
from karaoke_app import better_lyrics as bl
from karaoke_app.lyric_references import timing_quality
from karaoke_app.lyrics_file import validate_lyrics_file

NS = ('xmlns="http://www.w3.org/ns/ttml" xmlns:ttm="http://www.w3.org/ns/ttml#metadata" '
      'xmlns:itunes="http://music.apple.com/lyric-ttml-internal"')


def ttml(body, *, timing="Word", lang="en", namespaces=NS):
    return (f'<tt {namespaces} itunes:timing="{timing}" xml:lang="{lang}"><head><metadata/></head>'
            f'<body><div>{body}</div></body></tt>')


SONG = ttml(
    '<p begin="1.0" end="2.3" ttm:agent="v1"><span begin="1.000" end="1.300">switch</span> '
    '<span begin="1.500" end="1.800">it</span> <span begin="2.000" end="2.300">on</span></p>'
    '<p begin="2.5" end="3.8" ttm:agent="v2"><span begin="2.500" end="2.800">please</span> '
    '<span begin="3.000" end="3.300">stay</span> <span begin="3.500" end="3.800">near</span></p>'
)


# The suite replaces the client with an offline stub; these tests drive it through fake openers.
REAL_FETCH_TTML = bl.fetch_ttml


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(bl, "fetch_ttml", REAL_FETCH_TTML)


class Response:
    def __init__(self, body, headers=None):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {"X-Cache-Status": "HIT", "X-RateLimit-Type": "normal"}

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://api.betterlyrics.org/getLyrics", code, "error", headers or {},
                                  io.BytesIO(b"{}"))


def test_syllables_join_into_words_and_whitespace_separates_them():
    document = bl.ttml_document(ttml(
        '<p begin="1" end="3"><span begin="1.0" end="1.2">Lo</span><span begin="1.2" end="1.5">ca</span> '
        '<span begin="1.6" end="2.0">The </span><span begin="2.0" end="2.4">club,</span></p>'), title="Song")
    line, = document["lines"]
    assert [(w["text"], w["start_ms"], w["end_ms"]) for w in line["words"]] == [
        ("Loca ", 1000, 1500), ("The ", 1600, 2000), ("club,", 2000, 2400)]
    assert line["text"] == "Loca The club,"
    assert document["sync"] == "word" and document["metadata"]["language"] == "en"


def test_background_vocals_and_agents_survive_as_lyricsfile_channels():
    document = bl.ttml_document(ttml(
        '<p begin="5.088" end="7.029" ttm:agent="v2000"><span begin="5.088" end="5.419">No</span> '
        '<span begin="5.419" end="7.029">bruto</span> <span ttm:role="x-bg"><span begin="6.051" end="6.6">oh</span>'
        ' <span begin="6.6" end="6.9">yeah</span></span></p>'), title="Song", duration_ms=60_000)
    line, = document["lines"]
    assert line["agent"] == "v2000"
    assert line["text"] == "No bruto (oh yeah)"
    assert [w.get("isBackground", False) for w in line["words"]] == [False, False, True, True]
    validated = validate_lyrics_file(document, require_words=True)
    assert validated["lines"][0]["words"][2]["start_ms"] == 6051  # overlaps the lead, in its own channel


@pytest.mark.parametrize("value,expected", [
    ("00:01:02.500", 62_500), ("1:02.5", 62_500), ("62.5", 62_500), ("62.5s", 62_500), ("500ms", 500),
])
def test_ttml_time_formats(value, expected):
    document = bl.ttml_document(ttml(f'<p><span begin="{value}" end="99:00.0">word</span></p>'), title="Song")
    assert document["lines"][0]["words"][0]["start_ms"] == expected


def test_overlaps_keep_onsets_and_simultaneous_lines_get_their_own_lane():
    document = bl.ttml_document(ttml(
        '<p ttm:agent="v1"><span begin="1.0" end="2.2">held</span></p>'
        '<p ttm:agent="v1"><span begin="2.0" end="2.5">next</span></p>'
        '<p ttm:agent="v2000"><span begin="10.0" end="10.5">Ey,</span> <span begin="10.6" end="11.8">yeah</span></p>'
        '<p ttm:agent="v2000"><span begin="10.4" end="11.0">Ti-ri,</span> '
        '<span begin="11.0" end="12.0">Daddy</span></p>'
    ), title="Song", duration_ms=60_000)
    first, second, ad_lib, intro = document["lines"]
    assert (first["words"][0]["end_ms"], first["end_ms"], second["start_ms"]) == (2000, 2000, 2000)
    assert ad_lib["agent"] == "v2000" and intro["agent"] == "v2000.2"
    assert [w["start_ms"] for w in intro["words"]] == [10_400, 11_000]
    assert (document["repaired_word_ends"], document["overlap_lanes"]) == (1, 1)
    validate_lyrics_file(document, require_words=True)
    assert timing_quality(document)["status"] == "checked"


def test_untimed_words_keep_only_the_line_timing():
    document = bl.ttml_document(ttml(
        '<p begin="1.0" end="3.0"><span begin="1.0" end="1.5">timed</span> oh <span begin="2.0" end="2.5">too</span>'
        '</p><p begin="4" end="5"><span begin="4" end="5">next</span></p>'), title="Song")
    assert document["lines"][0] == {"text": "timed oh too", "start_ms": 1000, "end_ms": 3000}
    assert document["sync"] == "mixed"


def test_line_timed_ttml_keeps_lines_without_inventing_words():
    document = bl.ttml_document(ttml('<p begin="00:01.000" end="00:03.000">First line</p>'
                                     '<p begin="00:03.500" end="00:05.000">Second line</p>', timing="Line"),
                                title="Song")
    assert document["sync"] == "line"
    assert document["lines"] == [{"text": "First line", "start_ms": 1000, "end_ms": 3000},
                                 {"text": "Second line", "start_ms": 3500, "end_ms": 5000}]


def test_unbound_prefixes_and_escaped_quotes_still_parse():
    unbound = ttml('<p ttm:agent="v1"><span begin="1" end="2">word</span></p>',
                   namespaces='xmlns="http://www.w3.org/ns/ttml"')
    assert bl.ttml_document(unbound, title="Song")["lines"][0]["agent"] == "v1"
    escaped = SONG.replace('"', '\\"')
    assert len(bl.ttml_document(escaped, title="Song")["lines"]) == 2


@pytest.mark.parametrize("document", [
    '<!DOCTYPE tt [<!ENTITY lol "lol">]><tt xmlns="http://www.w3.org/ns/ttml"><body/></tt>',
    "<tt><body><p>unterminated",
    ttml('<p><span begin="2.0" end="1.0">backwards</span></p>'),
    ttml("<p>no timing at all</p>", timing="None"),
])
def test_unsafe_malformed_or_untimed_ttml_is_rejected(document):
    with pytest.raises(ValueError):
        bl.ttml_document(document, title="Song")


def test_queries_follow_the_likely_youtube_music_cache_keys():
    metadata = {"track": "Despacito", "artist": "Luis Fonsi, Daddy Yankee", "duration": 229.4}
    editions = [{"albumName": "VIDA", "duration": 229}, {"albumName": "vida", "duration": 228}]
    queries = bl.query_variants(metadata, editions)
    assert [(q["a"], q["al"], q["d"]) for q in queries] == [
        ("Luis Fonsi, Daddy Yankee", "VIDA", 229), ("Luis Fonsi & Daddy Yankee", "VIDA", 229),
        ("Luis Fonsi, Daddy Yankee", "Despacito", 229), ("Luis Fonsi & Daddy Yankee", "Despacito", 229),
        ("Luis Fonsi, Daddy Yankee", "", 229),
    ]
    with_album = bl.query_variants({**metadata, "album": "VIDA", "artist": "Luis Fonsi"}, editions)
    assert [q["al"] for q in with_album] == ["VIDA", "Despacito"]
    assert bl.youtube_music_artist("A, B, C") == "A, B & C"
    assert bl.query_variants({"title": "Song", "duration": 100}) == []
    assert bl.query_variants({"title": "Song", "artist": "Artist"}) == []


def test_cached_ttml_is_returned_with_its_cache_status(http):
    requests = []

    def opener(request, timeout):
        requests.append(request)
        return Response({"ttml": SONG}, {"X-Cache-Status": "HIT", "X-RateLimit-Type": "normal"})

    document, report = bl.fetch_ttml({"s": "Song", "a": "Artist", "al": "", "d": 60}, opener=opener)
    assert document == SONG and report == {"status": 200, "cache": "HIT", "rate_limit": "normal"}
    assert requests[0].full_url == "https://api.betterlyrics.org/getLyrics?s=Song&a=Artist&al=&d=60"
    assert "word-sync-generator" in requests[0].get_header("User-agent")


@pytest.mark.parametrize("error,reason", [
    (http_error(401), "not_cached"), (http_error(404), "not_found"),
    (http_error(429, {"X-RateLimit-Type": "cached", "Retry-After": "60"}), "not_cached"),
])
def test_misses_continue_the_search(http, error, reason):
    def opener(request, timeout):
        raise error

    assert bl.fetch_ttml({"s": "Song", "a": "Artist", "al": "", "d": 60}, opener=opener)[1]["reason"] == reason


@pytest.mark.parametrize("error", [
    http_error(429, {"X-RateLimit-Type": "exceeded", "Retry-After": "1"}), http_error(500),
    urllib.error.URLError("offline"), TimeoutError("slow"),
])
def test_outages_stop_the_search(http, error):
    def opener(request, timeout):
        raise error

    with pytest.raises(bl.ProviderUnavailable):
        bl.fetch_ttml({"s": "Song", "a": "Artist", "al": "", "d": 60}, opener=opener)


def test_oversized_or_invalid_responses_are_misses(http):
    huge = Response(b"x" * (bl.MAX_RESPONSE_BYTES + 10))
    assert bl.fetch_ttml({"s": "S", "a": "A", "al": "", "d": 1}, opener=lambda *a, **k: huge)[1]["reason"] == \
        "oversized_response"
    broken = Response(b"not json")
    assert bl.fetch_ttml({"s": "S", "a": "A", "al": "", "d": 1}, opener=lambda *a, **k: broken)[0] is None


def test_search_prefers_word_timing_skips_rejections_and_paces_requests(http):
    line_timed = ttml('<p begin="1" end="2">switch it on</p>', timing="Line")
    answers = iter([http_error(401), Response({"ttml": line_timed}), Response({"ttml": SONG}),
                    Response({"ttml": SONG})])
    pauses = []

    def opener(request, timeout):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    rejected = []

    def accept(record):
        if record["sync"] == "word" and not rejected:
            rejected.append(record["api"]["query"])
            return "timeline_exceeds_audio"
        return None

    metadata = {"track": "Song", "artist": "Artist", "duration": 60}
    editions = [{"albumName": "A"}, {"albumName": "B"}, {"albumName": "C"}]
    record, report = bl.fetch_reference(metadata, editions, accept=accept, opener=opener, sleep=pauses.append)
    # Albums A, B and C come from the catalog; the fourth key is the single named after the song.
    assert record["sync"] == "word" and record["api"]["query"]["al"] == "Song"
    assert rejected[0]["al"] == "C"
    assert [a.get("reason") or a.get("rejected") or a["sync"] for a in report["attempts"]] == [
        "not_cached", "line", "timeline_exceeds_audio", "word"]
    assert pauses == [0.25] * 3


def test_search_keeps_a_line_timed_fallback_and_stops_on_outage(http):
    line_timed = ttml('<p begin="1" end="2">switch it on</p>', timing="Line")
    answers = iter([Response({"ttml": line_timed}), http_error(503)])

    def opener(request, timeout):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    record, report = bl.fetch_reference({"track": "Song", "artist": "Artist", "duration": 60},
                                        [{"albumName": "A"}], opener=opener, sleep=lambda _: None)
    assert record["sync"] == "line" and report["status"] == "matched"
    assert report["attempts"][-1]["reason"] == "unavailable"


def test_catalog_editions_rank_the_streaming_album_first():
    candidates = [
        {"albumName": "Billie Eilish Videos", "duration": 200}, {"albumName": "dont smile at me", "duration": 200},
        {"albumName": "NOW That's What I Call Music! Vol. 64", "duration": 196},
        {"albumName": "Don't smile at me", "duration": 196}, {"albumName": "dont smile at me", "duration": 200},
        {"albumName": "Ocean Eyes - Single", "duration": 196}, {"albumName": "Billie Eilish", "duration": 200},
        {"albumName": "null", "duration": 200},
    ]
    editions = job._catalog_editions(candidates, artist="Billie Eilish", duration=199.5)
    assert [edition["albumName"] for edition in editions] == ["dont smile at me", "Ocean Eyes",
                                                              "Billie Eilish Videos"]


@pytest.mark.parametrize("album,collection", [
    ("HIT ME HARD AND SOFT", False), ("Mixtape Vol", False), ("A Star Is Born Soundtrack", False),
    ("Greatest Hits", True), ("Pop Hits 2023", True), ("Top 50 Spotify Argentina - 2023", True),
    ("MileyCyrusVEVO", False), ("The Weeknd VEVO", True), ("NOW 100 Hits Summer", True),
])
def test_collection_names_are_recognized_without_catching_real_albums(album, collection):
    assert bool(job.COLLECTION_ALBUM.search(album)) is collection


# Pipeline selection ----------------------------------------------------------------------------

METADATA = {"title": "Song", "track": "Song", "artist": "Artist", "duration": 60, "uploader": "Artist"}


def lrclib_records(text="switch it on\nplease stay near"):
    lines = text.split("\n")
    synced = "\n".join(f"[00:0{1 + 2 * i}.00] {line}" for i, line in enumerate(lines))
    return [{"id": 7, "trackName": "Song", "artistName": "Artist", "albumName": "Album", "duration": 60,
             "syncedLyrics": synced, "plainLyrics": text}]


def serve(document=SONG, calls=None):
    def fetch(query, **kwargs):
        if calls is not None:
            calls.append(query)
        return document, {"status": 200, "cache": "HIT", "rate_limit": "normal"}

    return fetch


def test_word_timed_ttml_replaces_line_timed_lrclib_and_keeps_it_as_alternative(monkeypatch):
    calls = []
    monkeypatch.setattr(bl, "fetch_ttml", serve(calls=calls))
    with patch.object(job, "_lrclib_request", side_effect=lambda url: lrclib_records() if "/search?" in url
                      else lrclib_records()[0]):
        record, (document, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["provider"] == "betterlyrics" and evidence["source"] == "betterlyrics"
    assert calls[0] == {"s": "Song", "a": "Artist", "al": "Album", "d": 60}
    assert [line["agent"] for line in document["lines"]] == ["v1", "v2"]
    alternative, = record["alignment_alternatives"]
    assert alternative["id"] == 7 and "alignment_alternatives" not in alternative and "editions" not in alternative
    lrclib_attempt, timed_attempt = evidence["attempts"][:2]
    assert (lrclib_attempt["source"], lrclib_attempt["status"]) == ("lrclib", "matched")
    assert timed_attempt["source"] == "betterlyrics" and timed_attempt["decision"] == "selected"
    assert timed_attempt["text_agreement"] == 1.0


@pytest.mark.parametrize("forced", [False, True])
def test_lrclib_cannot_choose_the_evidence_path(tmp_path, forced):
    response = {**lrclib_records()[0], "provider": "../outside"}
    config = {"lyrics": {"lrclib_id": 7} if forced else {}, "language": "en"}
    directory = tmp_path / "artifacts"
    directory.mkdir()
    with patch.object(job, "_lrclib_request", side_effect=lambda url: [response] if "/search?" in url else response):
        selected = job._fetch_lrclib(METADATA, config) if forced else None
        _, (_, evidence) = job._prepare_reference(dict(METADATA), config, selected)
    job._save_lyrics_evidence(directory, "lyrics_reference.json", evidence)
    assert not (tmp_path / "outside_record.json").exists()
    assert evidence["source"] == "lrclib"
    assert json.loads((directory / "lrclib_record.json").read_text())["id"] == 7
    saved = json.loads((directory / "lyrics_reference.json").read_text())
    assert saved["reference_record_file"] == "lrclib_record.json"


def test_evidence_filename_does_not_depend_on_source(tmp_path):
    directory = tmp_path / "artifacts"
    directory.mkdir()
    sentinel = tmp_path / "untouched_record.json"
    sentinel.write_text("untouched")
    evidence = {"source": str(tmp_path / "untouched"), "provider_record": {"id": "x"}}
    job._save_lyrics_evidence(directory, "lyrics_reference.json", evidence)
    assert sentinel.read_text() == "untouched"
    saved = json.loads((directory / "lyrics_reference.json").read_text())
    assert saved["reference_record_file"] == "betterlyrics_record.json"
    assert json.loads((directory / "betterlyrics_record.json").read_text()) == {"id": "x"}


@pytest.mark.parametrize("plain_split", [True, False])
def test_partial_ttml_respects_both_lrclib_line_groupings(monkeypatch, plain_split):
    separate = "switch it on\ngreen\nplease stay near"
    grouped = "switch it on green\nplease stay near"
    record = lrclib_records(grouped if plain_split else separate)[0]
    record["plainLyrics"] = separate if plain_split else grouped
    monkeypatch.setattr(bl, "fetch_ttml", serve())
    selected, trace = job._prefer_word_timed_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, record)
    assert trace["decision"] == "lrclib_kept_partial_ttml"
    assert selected["id"] == 7


def test_partial_ttml_cannot_replace_complete_lrclib(monkeypatch):
    text = "switch it on\nplease stay near\nthese lights fade\nanother dawn arrives"
    records = lrclib_records(text)
    monkeypatch.setattr(bl, "fetch_ttml", serve())
    with patch.object(job, "_lrclib_request", side_effect=lambda url: records if "/search?" in url else records[0]):
        record, (document, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["id"] == 7 and evidence["source"] == "lrclib"
    assert [line["text"] for line in document["lines"]] == text.splitlines()
    assert evidence["attempts"][1]["decision"] == "lrclib_kept_partial_ttml"


def test_conflicting_ttml_text_keeps_lrclib(monkeypatch):
    other_song = SONG.replace("switch", "broken").replace("please", "hearts").replace("stay", "never")
    other_song = other_song.replace(">it<", ">fall<").replace(">on<", ">apart<").replace(">near<", ">mend<")
    monkeypatch.setattr(bl, "fetch_ttml", serve(other_song))
    with patch.object(job, "_lrclib_request", side_effect=lambda url: lrclib_records() if "/search?" in url
                      else lrclib_records()[0]):
        record, (_, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["id"] == 7 and evidence["source"] == "lrclib"
    assert evidence["attempts"][1]["decision"] == "lrclib_kept_text_conflict"
    assert evidence["attempts"][1]["text_agreement"] < 0.5


def test_line_timed_ttml_does_not_displace_lrclib(monkeypatch):
    monkeypatch.setattr(bl, "fetch_ttml", serve(ttml('<p begin="1" end="2">switch it on</p>'
                                                     '<p begin="3" end="4">please stay near</p>', timing="Line")))
    with patch.object(job, "_lrclib_request", side_effect=lambda url: lrclib_records() if "/search?" in url
                      else lrclib_records()[0]):
        record, (_, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["id"] == 7
    assert evidence["attempts"][1]["decision"] == "lrclib_kept_equivalent_line_timing"


def test_ttml_covers_an_lrclib_outage(monkeypatch):
    monkeypatch.setattr(bl, "fetch_ttml", serve())
    with patch.object(job, "_lrclib_request", side_effect=job.LyricsProviderUnavailable("LRCLIB HTTP 503")):
        record, (document, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["provider"] == "betterlyrics" and len(document["lines"]) == 2
    assert [attempt["status"] for attempt in evidence["attempts"][:2]] == ["unavailable", "matched"]


def test_timeline_beyond_the_audio_is_rejected(monkeypatch):
    monkeypatch.setattr(bl, "fetch_ttml", serve(SONG.replace('begin="3.500" end="3.800"',
                                                             'begin="3.500" end="75.000"')))
    with patch.object(job, "_lrclib_request", side_effect=lambda url: lrclib_records() if "/search?" in url
                      else lrclib_records()[0]):
        record, (_, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["id"] == 7
    assert {attempt.get("rejected") for attempt in evidence["attempts"][1]["attempts"]} == {"timeline_exceeds_audio"}


def test_provider_crash_never_stops_preparation(monkeypatch):
    def crash(*args, **kwargs):
        raise KeyError("unexpected")

    monkeypatch.setattr(bl, "fetch_reference", crash)
    with patch.object(job, "_lrclib_request", side_effect=lambda url: lrclib_records() if "/search?" in url
                      else lrclib_records()[0]):
        record, (_, evidence) = job._prepare_reference(dict(METADATA), {"lyrics": {}, "language": "en"}, None)
    assert record["id"] == 7 and evidence["attempts"][1]["status"] == "failed"


@pytest.mark.parametrize("options", [{"disable_lrclib": True}, {"lrclib_id": 7}, {"text_path": "lyrics.txt"}])
def test_explicit_choices_skip_the_lookup(monkeypatch, tmp_path, options):
    def fail(*args, **kwargs):
        raise AssertionError("Better Lyrics must not be queried")

    monkeypatch.setattr(bl, "fetch_ttml", fail)
    if "text_path" in options:
        (tmp_path / "lyrics.txt").write_text("switch it on\n")
        options = {"text_path": str(tmp_path / "lyrics.txt")}
    with patch.object(job, "_lrclib_request", return_value=lrclib_records()[0]):
        job._prepare_reference(dict(METADATA), {"lyrics": options, "language": "en"}, lrclib_records()[0])


def speech(text="switch it on please stay near"):
    words = [{"text": word, "start": 1 + i * 0.5, "end": 1.3 + i * 0.5, "probability": 0.95}
             for i, word in enumerate(text.split())]
    return {"song": {"title": "Song", "artist": "Artist", "duration": 60}, "transcription": {"language": "en"},
            "segments": [{"words": words}]}


def test_incomplete_ttml_cannot_truncate_a_longer_transcription(tmp_path):
    text = "switch it on please stay near these lights fade another dawn arrives"
    record = bl.reference_record(SONG, {"s": "Song", "a": "Artist", "al": "Album", "d": 60}, {})
    with (
        patch.object(job, "_transcribe", return_value=speech(text)),
        patch.object(job, "_align_known_lyrics") as align,
        patch.object(job, "_check_vocal_boundaries", return_value={"status": "checked"}),
    ):
        lyrics, alignment = job._prepare_lyrics(
            Path("vocals.wav"), dict(METADATA), {"language": "en", "lyrics": {}, "whisper_model": "large-v3"},
            selected_record=record, artifacts_dir=tmp_path,
        )
    align.assert_not_called()
    assert " ".join(line["text"] for line in lyrics["lines"]) == text
    assert alignment["strategy"] == "transcription" and alignment["needs_review"]
    assert alignment["fallback_reason"] == "incomplete_betterlyrics"
    assert alignment["text_source"] == "whisper" and alignment["reference_source"] == "betterlyrics"
    assert json.loads((tmp_path / "lyrics_reference.json").read_text())["possibly_incomplete"]


def test_confirmed_ttml_timings_become_the_final_lyrics(tmp_path):
    record = bl.reference_record(SONG, {"s": "Song", "a": "Artist", "al": "Album", "d": 60}, {"cache": "HIT"})
    with patch.object(job, "_transcribe", return_value=speech()), patch.object(job, "_align_known_lyrics") as align:
        lyrics, alignment = job._prepare_lyrics(Path("vocals.wav"), dict(METADATA), {"language": "en", "lyrics": {},
                                                "whisper_model": "large-v3"}, selected_record=record,
                                                artifacts_dir=tmp_path)
    align.assert_not_called()
    assert (alignment["engine"], alignment["word_timing"], alignment["strategy"]) == (
        "betterlyrics", "provided", "native_word_sync")
    assert alignment["reference_source"] == "betterlyrics" and alignment["lrclib_id"] is None
    assert [w["start_ms"] for line in lyrics["lines"] for w in line["words"]] == [1000, 1500, 2000, 2500, 3000, 3500]
    assert [line["agent"] for line in lyrics["lines"]] == ["v1", "v2"]
    saved = json.loads((tmp_path / "betterlyrics_record.json").read_text())
    assert saved["ttml"] == SONG
    assert json.loads((tmp_path / "lyrics_reference.json").read_text())["reference_record_file"] == \
        "betterlyrics_record.json"


def test_ttml_contradicted_by_the_recording_is_realigned_not_trusted(tmp_path):
    record = bl.reference_record(SONG.replace('"1.', '"41.').replace('"2.', '"42.').replace('"3.', '"43.'),
                                 {"s": "Song", "a": "Artist", "al": "Album", "d": 60}, {})
    aligned = job._transcript_to_lyrics(speech())
    with patch.object(job, "_transcribe", return_value=speech()), \
         patch.object(job, "_align_known_lyrics", return_value=(aligned, [])) as align, \
         patch.object(job, "_check_vocal_boundaries", return_value={"status": "checked"}):
        lyrics, alignment = job._prepare_lyrics(Path("vocals.wav"), dict(METADATA), {"language": "en", "lyrics": {},
                                                "whisper_model": "large-v3"}, selected_record=record,
                                                artifacts_dir=tmp_path)
    align.assert_called()
    assert alignment["word_timing"] == "generated" and alignment["reference_source"] == "betterlyrics"
    assert [line["text"] for line in align.call_args.args[1]["lines"]] == ["switch it on", "please stay near"]
