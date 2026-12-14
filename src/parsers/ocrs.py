"""OCRS parser: raw_venue_data (OCRS records grouped by work) → papers + comments.

See src/lib/ocrs.py for the field mapping.
"""

from __future__ import annotations

import json

from src.db.client import get_conn
from src.lib.ocrs import map_work, validate_record


def _skip_reason(metadata: dict) -> str:
    """Summarize why a work produced no comments, from map_work's metadata."""
    parts = [f"{reason} x{n}" for reason, n in sorted(metadata.get("excluded_records", {}).items())]
    empty = metadata.get("reviews_without_comments", [])
    if empty:
        parts.append(f"reviews without usable text: {', '.join(empty)}")
    return "; ".join(parts) or "no records"


class OCRSParser:
    def __init__(self, venue: str):
        self.venue = venue

    def parse(self, limit: int | None = None) -> int:
        parsed_count = 0
        skipped_no_title = 0
        skipped_no_comments = 0

        with get_conn() as conn:
            sql = "SELECT source_id, raw_payload FROM raw_venue_data WHERE venue_id = %s ORDER BY source_id"
            params: tuple = (self.venue,)
            if limit:
                sql += " LIMIT %s"
                params = (self.venue, limit)

            rows = conn.execute(sql, params).fetchall()
            for source_id, payload in rows:
                if isinstance(payload, str):
                    payload = json.loads(payload)
                if payload.get("format") != "ocrs":
                    raise ValueError(f"{self.venue}/{source_id}: raw payload is not OCRS data")

                records = payload.get("reviews", [])
                for i, record in enumerate(records):
                    validate_record(record, f"raw_venue_data {self.venue}/{source_id}[{i}]")

                paper, comments = map_work(self.venue, payload.get("work_id", source_id), records)
                if paper is None:
                    skipped_no_title += 1
                    print(f"  [skip] {source_id}: no OCRS record gives target.title")
                    continue
                if not comments:
                    # Not written to papers: generate/process run on every paper in the
                    # venue, so a paper with no human comments would get AI reviews and
                    # score as zero human comments. Report why instead.
                    skipped_no_comments += 1
                    print(f"  [skip] {source_id}: no human referee report with review text "
                          f"({_skip_reason(paper['metadata'])})")
                    continue

                conn.execute(
                    """INSERT INTO papers (id, venue_id, source_id, title, abstract, authors, pdf_url,
                                           manuscript_text, decision, year, metadata)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                       ON CONFLICT (venue_id, source_id) DO UPDATE SET
                         title = EXCLUDED.title, abstract = EXCLUDED.abstract,
                         authors = EXCLUDED.authors, pdf_url = EXCLUDED.pdf_url,
                         manuscript_text = EXCLUDED.manuscript_text,
                         decision = EXCLUDED.decision, year = EXCLUDED.year,
                         metadata = EXCLUDED.metadata""",
                    (paper["id"], paper["venue_id"], paper["source_id"], paper["title"],
                     paper["abstract"], paper["authors"], paper["pdf_url"], paper["manuscript_text"],
                     paper["decision"], paper["year"], json.dumps(paper["metadata"])),
                )
                for c in comments:
                    conn.execute(
                        """INSERT INTO comments (id, paper_id, source, reviewer_id, content)
                           VALUES (%s, %s, %s, %s, %s)
                           ON CONFLICT (id) DO NOTHING""",
                        (c["id"], c["paper_id"], c["source"], c["reviewer_id"], c["content"]),
                    )

                parsed_count += 1
                print(f"[{parsed_count}] {paper['id']}: {paper['title'][:60]}... ({len(comments)} comments)", flush=True)

        if skipped_no_title or skipped_no_comments:
            print(f"Skipped {skipped_no_title} works without a title, {skipped_no_comments} without usable reviews")
        print(f"\nParsed {parsed_count} papers for {self.venue}")
        return parsed_count
