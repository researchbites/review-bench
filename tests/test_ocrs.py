"""Tests for OCRS input: validation, grouping, mapping, fetcher/parser wiring and CLI.

Fixtures in tests/fixtures/ocrs are unmodified OCRS 0.9.3 records of public
OpenReview reviews (ICLR 2024, ICML 2025, TMLR, an ACL 2022 workshop).
"""

from __future__ import annotations

import copy
import gzip
import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from src.lib import ocrs
from src.lib.ocrs import (
    OCRSValidationError,
    collect_works,
    iter_ocrs_records,
    map_work,
    validate_record,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ocrs"
ICLR_FILE = FIXTURES / "iclr_2024_sample.jsonl"
MIXED_FILE = FIXTURES / "mixed_sample.jsonl"
ICLR_WORK = "internal_id:openreview_forum:zzqn5G9fjn"
ICML_WORK = "internal_id:openreview_forum:U8GUmxnzXn"


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _norm(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Validation and reading
# ---------------------------------------------------------------------------


def test_fixture_records_are_valid_ocrs():
    records = list(iter_ocrs_records([FIXTURES]))
    assert len(records) == 8
    assert all(r["$schema"].endswith("/v0.9.3/canonical-review.schema.json") for r in records)


def test_invalid_record_reports_location_and_review_id(tmp_path):
    record = _records(MIXED_FILE)[0]
    del record["opinion"]
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps(_records(MIXED_FILE)[1]) + "\n" + json.dumps(record) + "\n")

    with pytest.raises(OCRSValidationError) as exc:
        list(iter_ocrs_records([bad]))
    msg = str(exc.value)
    assert f"{bad}:2" in msg
    assert record["review_id"] in msg
    assert "opinion" in msg


def test_invalid_enum_value_is_rejected():
    record = _records(MIXED_FILE)[0]
    record["referees"][0]["referee_type"] = "robot"
    with pytest.raises(OCRSValidationError):
        validate_record(record)


def test_reads_gzipped_jsonl_and_json_arrays(tmp_path):
    records = _records(MIXED_FILE)
    gz = tmp_path / "reviews.jsonl.gz"
    with gzip.open(gz, "wt", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    arr = tmp_path / "reviews.json"
    arr.write_text(json.dumps(records))
    single = tmp_path / "one.json"
    single.write_text(json.dumps(records[0]))

    assert [r["review_id"] for r in iter_ocrs_records([gz])] == [r["review_id"] for r in records]
    assert [r["review_id"] for r in iter_ocrs_records([arr])] == [r["review_id"] for r in records]
    assert [r["review_id"] for r in iter_ocrs_records([single])] == [records[0]["review_id"]]


def test_missing_path_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        list(iter_ocrs_records([tmp_path / "nope.jsonl"]))


# ---------------------------------------------------------------------------
# Grouping
# ---------------------------------------------------------------------------


def test_collect_groups_records_by_work():
    collected = collect_works([ICLR_FILE, MIXED_FILE])
    assert collected.records_read == 8
    assert len(collected.works) == 4
    assert len(collected.works[ICLR_WORK]) == 5  # 3 reviews + meta-review + recommendation


def test_collect_limit_and_skip():
    collected = collect_works([ICLR_FILE, MIXED_FILE], limit=2, skip_work_ids={ICLR_WORK})
    assert ICLR_WORK not in collected.works
    assert len(collected.works) == 2


def test_collect_limit_keeps_all_reviews_of_kept_works(tmp_path):
    # Reviews of the first work appear after another work's review in the input.
    iclr = _records(ICLR_FILE)
    mixed = _records(MIXED_FILE)
    path = tmp_path / "interleaved.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [iclr[0], mixed[0], iclr[1], iclr[2]]))
    collected = collect_works([path], limit=1)
    assert list(collected.works) == [ICLR_WORK]
    assert len(collected.works[ICLR_WORK]) == 3


def test_unknown_work_id_is_counted_not_grouped(tmp_path):
    record = _records(MIXED_FILE)[0]
    record["target"]["work_id"] = "unknown"
    path = tmp_path / "unknown.jsonl"
    path.write_text(json.dumps(record))
    collected = collect_works([path])
    assert collected.works == {}
    assert collected.unknown_work_records == 1


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def test_map_work_paper_fields_are_not_derived():
    records = _records(ICLR_FILE)
    paper, comments = map_work("ocrs-iclr-2024", ICLR_WORK, records)

    assert paper["id"] == f"ocrs-iclr-2024-{ICLR_WORK}"
    assert paper["source_id"] == ICLR_WORK
    assert paper["title"] == records[0]["target"]["title"]
    # OCRS carries reviewer recommendations, not the venue decision; nothing is inferred.
    assert paper["decision"] == "unknown"
    for key in ("abstract", "authors", "pdf_url", "manuscript_text", "year"):
        assert paper[key] is None
    meta = paper["metadata"]
    assert meta["venue"] == "ICLR 2024"
    assert meta["review_count"] == 3
    assert meta["excluded_records"] == {"review_type:meta_review": 1, "review_type:recommendation": 1}
    # No rating, metric or recommendation value is copied onto the paper.
    serialized = json.dumps({k: v for k, v in meta.items() if k != "excluded_records"})
    for leaked in ("recommendation", "rating", "metric", "accept", "reject"):
        assert leaked not in serialized


def test_map_work_comments_come_from_reports_only():
    records = _records(ICLR_FILE)
    _, comments = map_work("ocrs-iclr-2024", ICLR_WORK, records)

    assert [c["id"] for c in comments] == [
        f"ocrs-iclr-2024-{ICLR_WORK}:human-{i}" for i in range(1, len(comments) + 1)
    ]
    assert {c["source"] for c in comments} == {"human"}
    assert {c["reviewer_id"] for c in comments} == {"Reviewer_xDut", "Reviewer_E7Lk", "Reviewer_AG4r"}

    meta_text = _norm(records[3]["narrative"][0]["content"])
    assert all(_norm(c["content"]) not in meta_text for c in comments)


def test_comment_text_is_taken_verbatim_from_narrative():
    for path in (ICLR_FILE, MIXED_FILE):
        records = _records(path)
        by_id = {r["review_id"]: r for r in records}
        for work_id, recs in collect_works([path]).works.items():
            paper, comments = map_work("ocrs-t", work_id, recs)
            assert comments, work_id
            for review_id in paper["metadata"]["ocrs_review_ids"]:
                record = by_id[review_id]
                narrative = _norm("\n".join(s["content"] for s in record["narrative"]))
                summaries = [
                    _norm(s["content"]) for s in record["narrative"] if s.get("role") == "summary"
                ]
                own = [c for c in comments if c["reviewer_id"] == ocrs.reviewer_id(record)]
                assert own
                for c in own:
                    assert _norm(c["content"]) in narrative
                    assert not any(_norm(c["content"]) in s for s in summaries)


def test_review_sections_not_covered_by_findings_are_kept():
    # This ICML review's findings cover only some form fields; critique in the
    # other fields (e.g. experimental designs) must still become comments.
    record = next(r for r in _records(MIXED_FILE) if r["target"]["work_id"] == ICML_WORK)
    _, comments = map_work("ocrs-t", ICML_WORK, [record])
    joined = "\n".join(c["content"] for c in comments)
    assert "The experimental setup feels somewhat limited." in joined
    assert "Most claims in the paper are clear and well-supported." in joined


def test_findings_are_fallback_when_no_narrative():
    record = next(r for r in _records(MIXED_FILE) if r["target"]["work_id"] == ICML_WORK)
    record = copy.deepcopy(record)
    record["narrative"] = []
    validate_record(record)
    _, comments = map_work("ocrs-t", ICML_WORK, [record])
    f = record["findings"]
    expected = [x["text"].strip() for kind in ("strengths", "weaknesses", "questions") for x in f.get(kind, [])]
    assert [c["content"] for c in comments] == expected


def test_ai_and_hybrid_referees_are_excluded():
    records = _records(MIXED_FILE)
    record = copy.deepcopy(records[0])
    record["referees"][0]["referee_type"] = "ai"
    paper, comments = map_work("ocrs-t", ICML_WORK, [record])
    assert comments == []
    assert paper["metadata"]["excluded_records"] == {"referee_type:ai": 1}


def test_missing_title_yields_no_paper():
    record = copy.deepcopy(_records(MIXED_FILE)[0])
    del record["target"]["title"]
    assert map_work("ocrs-t", ICML_WORK, [record]) == (None, [])


def test_referee_id_fallback_uses_review_id():
    record = copy.deepcopy(_records(MIXED_FILE)[0])
    del record["referees"][0]["referee_id"]
    assert ocrs.reviewer_id(record) == f"ocrs-review:{record['review_id']}"


# ---------------------------------------------------------------------------
# Registry, fetcher, parser and CLI wiring (database calls are stubbed)
# ---------------------------------------------------------------------------


def test_registries_route_ocrs_venues():
    from src.fetchers.ocrs import OCRSFetcher
    from src.fetchers.registry import get_fetcher
    from src.parsers.ocrs import OCRSParser
    from src.parsers.registry import get_parser

    assert isinstance(get_fetcher("ocrs-iclr-2024"), OCRSFetcher)
    assert isinstance(get_parser("ocrs-iclr-2024"), OCRSParser)
    assert get_fetcher("ocrs-iclr-2024").venue == "ocrs-iclr-2024"
    with pytest.raises(ValueError, match="ocrs-<name>"):
        get_parser("nope")


@pytest.fixture
def raw_store(monkeypatch):
    import src.fetchers.ocrs as fetcher_mod

    store: dict[tuple[str, str], dict] = {}
    monkeypatch.setattr(fetcher_mod, "get_raw_source_ids", lambda venue: {s for v, s in store if v == venue})
    monkeypatch.setattr(
        fetcher_mod, "upsert_raw_venue_data",
        lambda venue, source_id, payload: store.__setitem__((venue, source_id), json.loads(json.dumps(payload))),
    )
    return store


def test_cli_fetch_with_ocrs_path(raw_store):
    from cli import cli

    result = CliRunner().invoke(
        cli, ["fetch", "--venue", "ocrs-sample", "--ocrs-path", str(ICLR_FILE), "--ocrs-path", str(MIXED_FILE)]
    )
    assert result.exit_code == 0, result.output
    assert "Fetched 4 papers." in result.output
    payload = raw_store[("ocrs-sample", ICLR_WORK)]
    assert payload["format"] == "ocrs"
    # Records are stored exactly as read.
    assert payload["reviews"] == _records(ICLR_FILE)

    # Re-running skips works already fetched.
    again = CliRunner().invoke(cli, ["fetch", "--venue", "ocrs-sample", "--ocrs-path", str(FIXTURES)])
    assert "Fetched 0 papers." in again.output


def test_cli_fetch_ocrs_path_requires_ocrs_venue(raw_store):
    from cli import cli

    result = CliRunner().invoke(cli, ["fetch", "--venue", "iclr-2025", "--ocrs-path", str(ICLR_FILE)])
    assert result.exit_code != 0
    assert "ocrs-" in result.output
    assert raw_store == {}


def test_fetch_uses_env_var(raw_store, monkeypatch):
    import asyncio

    from src.fetchers.ocrs import OCRSFetcher

    monkeypatch.setenv("OCRS_INPUT_PATH", str(MIXED_FILE))
    assert asyncio.run(OCRSFetcher("ocrs-env").fetch(limit=10)) == 3


def test_parser_writes_papers_and_comments(raw_store, monkeypatch):
    import asyncio

    import src.parsers.ocrs as parser_mod
    from src.fetchers.ocrs import OCRSFetcher

    asyncio.run(OCRSFetcher("ocrs-p").fetch(limit=10, paths=[FIXTURES]))

    executed: list[tuple[str, tuple]] = []

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class FakeConn:
        def execute(self, sql, params=None):
            executed.append((sql, params))
            if sql.lstrip().startswith("SELECT"):
                rows = sorted((s, json.dumps(p)) for (v, s), p in raw_store.items() if v == params[0])
                return FakeCursor(rows)
            return FakeCursor([])

    @contextmanager
    def fake_conn():
        yield FakeConn()

    monkeypatch.setattr(parser_mod, "get_conn", fake_conn)
    assert parser_mod.OCRSParser("ocrs-p").parse() == 4

    papers = [p for s, p in executed if "INSERT INTO papers" in s]
    comments = [p for s, p in executed if "INSERT INTO comments" in s]
    assert len(papers) == 4
    assert {p[8] for p in papers} == {"unknown"}  # decision
    assert all(p[9] is None for p in papers)  # year
    expected = sum(len(map_work("ocrs-p", w, r)[1]) for w, r in collect_works([FIXTURES]).works.items())
    assert len(comments) == expected


def test_parser_reports_why_works_without_comments_are_skipped(raw_store, monkeypatch, capsys):
    import src.parsers.ocrs as parser_mod

    iclr = _records(ICLR_FILE)
    no_text = copy.deepcopy(iclr[0])
    no_text["narrative"] = [s for s in no_text["narrative"] if s.get("role") == "summary"]
    no_text.pop("findings")
    validate_record(no_text)
    # Only a meta-review, a recommendation and a review whose text is all summary.
    raw_store[("ocrs-skip", ICLR_WORK)] = {
        "format": "ocrs", "work_id": ICLR_WORK, "reviews": [iclr[3], iclr[4], no_text],
    }

    executed: list[str] = []

    class FakeConn:
        def execute(self, sql, params=None):
            executed.append(sql)
            rows = [(s, p) for (v, s), p in raw_store.items() if v == "ocrs-skip"]
            return type("Cur", (), {"fetchall": lambda self: rows})()

    @contextmanager
    def fake_conn():
        yield FakeConn()

    monkeypatch.setattr(parser_mod, "get_conn", fake_conn)
    assert parser_mod.OCRSParser("ocrs-skip").parse() == 0

    assert not any("INSERT" in sql for sql in executed)
    out = capsys.readouterr().out
    assert "review_type:meta_review x1" in out
    assert "review_type:recommendation x1" in out
    assert f"reviews without usable text: {no_text['review_id']}" in out
