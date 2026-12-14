"""Open Canonical Review Schema (OCRS) input support.

Reads OCRS review records (https://valency-oss.github.io/open-canonical-review-schema/),
validates them against the bundled OCRS JSON Schema, and maps them onto
ReviewBench's canonical ``papers`` + ``comments`` rows.

The mapping only uses what OCRS records carry. In particular:

- ``papers.decision`` is always ``'unknown'``: OCRS records hold reviewers'
  recommendations, not the venue's decision, and no decision is inferred from
  recommendations or ratings.
- ``papers.year``, ``abstract``, ``authors``, ``pdf_url`` and ``manuscript_text``
  are left empty; OCRS does not describe the manuscript itself.
- Comment text comes from the review's own text (``narrative``), split with the
  same splitter ReviewBench uses for other human reviews. Only when a review has
  no usable narrative are its ``findings`` used, one comment per finding, verbatim.

This module has no database dependencies so it can be tested in isolation.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator

from src.lib.comment_parser import MIN_COMMENT_LENGTH, split_section_into_comments

OCRS_VERSION = "0.9.3"
# Venue IDs with this prefix are read from OCRS input (see src/fetchers/ocrs.py).
OCRS_VENUE_PREFIX = "ocrs-"
SCHEMA_PATH = Path(__file__).parent / "schemas" / f"ocrs-{OCRS_VERSION}.schema.json"

# review_context.review_type values that are not a referee's report on the work.
# Records of these types are kept in raw_venue_data but produce no comments.
NON_REPORT_REVIEW_TYPES = frozenset({
    "meta_review",
    "recommendation",
    "aggregate",
    "author_comment",
    "community_comment",
})

# Narrative roles that hold review content. "summary" is the reviewer's
# synopsis of the work and "other" is non-review material (e.g. code-of-conduct
# affirmations), mirroring how the other parsers drop summaries.
COMMENT_NARRATIVE_ROLES = (None, "review", "questions")

# Finding groups used when a review has no usable narrative, in output order.
FINDING_KINDS = ("strengths", "weaknesses", "questions", "comments", "changes")

# Supported file suffixes for OCRS input.
JSONL_SUFFIXES = (".jsonl", ".jsonl.gz", ".ndjson", ".ndjson.gz")
JSON_SUFFIXES = (".json", ".json.gz")


class OCRSValidationError(ValueError):
    """An input record is not a valid OCRS review."""


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _validator():
    from jsonschema import Draft202012Validator

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def validate_record(record: Any, where: str = "record") -> None:
    """Raise OCRSValidationError if ``record`` does not conform to the OCRS schema."""
    validator = _validator()
    errors = sorted(validator.iter_errors(record), key=lambda e: list(e.absolute_path))
    if not errors:
        return
    review_id = record.get("review_id", "?") if isinstance(record, dict) else "?"
    declared = record.get("$schema") if isinstance(record, dict) else None
    details = "; ".join(
        f"/{'/'.join(str(p) for p in e.absolute_path)}: {e.message}" for e in errors[:5]
    )
    if len(errors) > 5:
        details += f"; ... ({len(errors) - 5} more)"
    hint = f" (record declares $schema {declared})" if declared else ""
    raise OCRSValidationError(
        f"{where}: review_id={review_id} is not valid OCRS {OCRS_VERSION}{hint}: {details}"
    )


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _is_supported_file(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(JSONL_SUFFIXES) or name.endswith(JSON_SUFFIXES)


def _expand_paths(paths: Iterable[str | Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            files.extend(sorted(f for f in path.rglob("*") if f.is_file() and _is_supported_file(f)))
        elif path.is_file():
            files.append(path)
        else:
            raise FileNotFoundError(f"OCRS input not found: {path}")
    return files


def _open_text(path: Path):
    if path.name.lower().endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def iter_ocrs_records(paths: Iterable[str | Path], validate: bool = True) -> Iterator[dict]:
    """Yield OCRS records from files or directories.

    Accepts JSON Lines (``.jsonl``/``.ndjson``, optionally gzipped) with one record
    per line, and JSON (``.json``, optionally gzipped) holding one record or a
    list of records. Directories are searched recursively for those files.
    Each record is validated against the OCRS schema unless ``validate`` is False.
    """
    for path in _expand_paths(paths):
        is_jsonl = path.name.lower().endswith(JSONL_SUFFIXES)
        with _open_text(path) as fh:
            if is_jsonl:
                for lineno, line in enumerate(fh, 1):
                    if not line.strip():
                        continue
                    where = f"{path}:{lineno}"
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as e:
                        raise OCRSValidationError(f"{where}: invalid JSON: {e}") from e
                    if validate:
                        validate_record(record, where)
                    yield record
            else:
                try:
                    data = json.load(fh)
                except json.JSONDecodeError as e:
                    raise OCRSValidationError(f"{path}: invalid JSON: {e}") from e
                records = data if isinstance(data, list) else [data]
                for i, record in enumerate(records):
                    if validate:
                        validate_record(record, f"{path}[{i}]")
                    yield record


@dataclass
class CollectedWorks:
    """OCRS records grouped by the reviewed work (target.work_id)."""

    works: dict[str, list[dict]] = field(default_factory=dict)
    records_read: int = 0
    unknown_work_records: int = 0


def collect_works(
    paths: Iterable[str | Path],
    limit: int | None = None,
    skip_work_ids: Iterable[str] = (),
) -> CollectedWorks:
    """Group validated OCRS records by work, keeping at most ``limit`` works.

    All files are read in full so every review of a kept work is collected, even
    when a work's reviews are spread across files. Records whose
    ``target.work_id`` is ``'unknown'`` cannot be grouped and are counted, not kept.
    """
    skip = set(skip_work_ids)
    result = CollectedWorks()
    for record in iter_ocrs_records(paths):
        result.records_read += 1
        work_id = record["target"]["work_id"]
        if work_id == "unknown":
            result.unknown_work_records += 1
            continue
        if work_id in skip:
            continue
        if work_id not in result.works:
            if limit is not None and len(result.works) >= limit:
                continue
            result.works[work_id] = []
        result.works[work_id].append(record)
    return result


# ---------------------------------------------------------------------------
# Mapping to ReviewBench rows
# ---------------------------------------------------------------------------


def review_type(record: dict) -> str | None:
    return (record.get("review_context") or {}).get("review_type")


def exclusion_reason(record: dict) -> str | None:
    """Why a record produces no ReviewBench comments, or None if it is used.

    ReviewBench's comments table only holds human comments for venue reviews
    (AI sources are generated by ReviewBench itself), so AI and hybrid
    referees are excluded, as are records that are not referee reports.
    """
    rtype = review_type(record)
    if rtype in NON_REPORT_REVIEW_TYPES:
        return f"review_type:{rtype}"
    referee_types = {r.get("referee_type") for r in record.get("referees", [])}
    if referee_types != {"human"}:
        return "referee_type:" + "+".join(sorted(t for t in referee_types if t))
    return None


def reviewer_id(record: dict) -> str:
    """Reviewer label: the source's referee id(s), else the OCRS review id."""
    ids = [r.get("referee_id") for r in record.get("referees", [])]
    if ids and all(ids):
        return ", ".join(ids)
    return f"ocrs-review:{record['review_id']}"


def _sort_key(record: dict) -> tuple[str, str]:
    return (record.get("created_at", ""), record.get("review_id", ""))


def narrative_comments(record: dict) -> list[str]:
    """Split the review's narrative sections into comments."""
    comments: list[str] = []
    for section in record.get("narrative") or []:
        if section.get("role") not in COMMENT_NARRATIVE_ROLES:
            continue
        content = section.get("content") or ""
        if not content.strip():
            continue
        comments.extend(
            c for c in split_section_into_comments(content) if len(c) >= MIN_COMMENT_LENGTH
        )
    return comments


def finding_comments(record: dict) -> list[str]:
    """One comment per finding, text verbatim (outer whitespace trimmed)."""
    findings = record.get("findings") or {}
    comments: list[str] = []
    for kind in FINDING_KINDS:
        for item in findings.get(kind) or []:
            text = (item.get("text") or "").strip()
            if text:
                comments.append(text)
    return comments


def record_comments(record: dict) -> list[str]:
    """Comment texts for one OCRS review: narrative first, findings as fallback."""
    return narrative_comments(record) or finding_comments(record)


def _first(records: list[dict], key: str) -> Any:
    for r in records:
        value = r["target"].get(key)
        if value:
            return value
    return None


def paper_id_for(venue: str, work_id: str) -> str:
    return f"{venue}-{work_id}"


def map_work(venue: str, work_id: str, records: list[dict]) -> tuple[dict | None, list[dict]]:
    """Map all OCRS records for one work to a ``papers`` row and ``comments`` rows.

    Returns ``(None, [])`` when no record names the work's title, since
    ``papers.title`` is required and is not derived from anything else.
    """
    records = sorted(records, key=_sort_key)
    title = _first(records, "title")
    if not title:
        return None, []

    paper_id = paper_id_for(venue, work_id)
    comments: list[dict] = []
    used_reviews: list[str] = []
    excluded: dict[str, int] = {}
    empty_reviews: list[str] = []

    for record in records:
        reason = exclusion_reason(record)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        texts = record_comments(record)
        if not texts:
            empty_reviews.append(record["review_id"])
            continue
        used_reviews.append(record["review_id"])
        rid = reviewer_id(record)
        for text in texts:
            comments.append({
                "id": f"{paper_id}:human-{len(comments) + 1}",
                "paper_id": paper_id,
                "source": "human",
                "reviewer_id": rid,
                "content": text,
            })

    metadata = {
        "input_format": "ocrs",
        "ocrs_version": OCRS_VERSION,
        "work_id": work_id,
        "work_type": _first(records, "work_type"),
        "work_version": _first(records, "version"),
        "venue": _first(records, "venue"),
        "track": _first(records, "track"),
        "identifiers": _first(records, "identifiers"),
        "review_count": len(used_reviews),
        "ocrs_review_ids": used_reviews,
        "excluded_records": excluded,
        "reviews_without_comments": empty_reviews,
    }
    metadata = {k: v for k, v in metadata.items() if v not in (None, [], {})}

    paper = {
        "id": paper_id,
        "venue_id": venue,
        "source_id": work_id,
        "title": title,
        "abstract": None,
        "authors": None,
        "pdf_url": None,
        "manuscript_text": None,
        "decision": "unknown",
        "year": None,
        "metadata": metadata,
    }
    return paper, comments
