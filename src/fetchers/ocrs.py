"""OCRS fetcher.

Loads review records in the Open Canonical Review Schema (OCRS) from local
JSON / JSON Lines files (optionally gzipped), validates each record against the
bundled OCRS schema, groups them by reviewed work (``target.work_id``), and
stores each work's records unchanged in raw_venue_data:

    raw_payload = {"format": "ocrs", "ocrs_version": ..., "work_id": ..., "reviews": [<OCRS record>, ...]}

OCRS venues are any venue ID starting with ``ocrs-`` (e.g. ``ocrs-iclr-2024``),
so OCRS imports never overwrite data from the built-in venue fetchers.
"""

from __future__ import annotations

import os

from src.db.queries import get_raw_source_ids, upsert_raw_venue_data
from src.lib.ocrs import OCRS_VENUE_PREFIX, OCRS_VERSION, collect_works

PATH_ENV_VAR = "OCRS_INPUT_PATH"


class OCRSFetcher:
    def __init__(self, venue: str):
        if not venue.startswith(OCRS_VENUE_PREFIX):
            raise ValueError(f"OCRS venue IDs must start with '{OCRS_VENUE_PREFIX}' (got '{venue}')")
        self.venue = venue

    async def fetch(self, limit: int = 50, **kwargs) -> int:
        paths = kwargs.get("paths")
        if not paths:
            env = os.environ.get(PATH_ENV_VAR)
            paths = env.split(os.pathsep) if env else []
        if not paths:
            raise RuntimeError(
                "No OCRS input given. Pass --ocrs-path (repeatable) or set "
                f"{PATH_ENV_VAR} to OCRS .json/.jsonl(.gz) files or directories."
            )

        existing_ids = get_raw_source_ids(self.venue)
        collected = collect_works(paths, limit=limit, skip_work_ids=existing_ids)

        for work_id, records in collected.works.items():
            payload = {
                "format": "ocrs",
                "ocrs_version": OCRS_VERSION,
                "work_id": work_id,
                "reviews": records,
            }
            upsert_raw_venue_data(self.venue, work_id, payload)
            title = next((r["target"].get("title") for r in records if r["target"].get("title")), work_id)
            print(f"[{work_id}] {title[:60]} ({len(records)} OCRS records)")

        print(f"\nRead {collected.records_read} valid OCRS records")
        if collected.unknown_work_records:
            print(f"  skipped {collected.unknown_work_records} records with target.work_id 'unknown'")
        print(f"Fetched {len(collected.works)} works for {self.venue}")
        return len(collected.works)
