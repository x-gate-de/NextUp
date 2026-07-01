# models.py — unified Item model that all connectors normalize into, plus the LLM score result
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Operations note:
# - dedup_key makes ingestion idempotent (unique per feed + source + external ID).
# - content_hash detects content changes and thereby triggers a re-scoring.

import hashlib
from dataclasses import dataclass, field
from typing import Optional


# A normalized entry from a source. ts_due is only set for time-related sources.
@dataclass
class Item:
    feed_id: int
    user_id: int
    source_type: str
    external_id: str
    title: Optional[str] = None
    body: Optional[str] = None
    sender: Optional[str] = None
    url: Optional[str] = None
    ts_source: Optional[float] = None
    ts_due: Optional[float] = None
    raw: Optional[dict] = None

    # Globally unique key per feed + source + external ID -> dedup on upsert.
    @property
    def dedup_key(self):
        return f"{self.feed_id}:{self.source_type}:{self.external_id}"

    # Hash over the content-relevant fields; if it changes, the item is re-scored.
    @property
    def content_hash(self):
        h = hashlib.sha256()
        for value in (self.title, self.body, self.sender, self.url, self.ts_due):
            h.update(b"" if value is None else str(value).encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()


# Result of the LLM scoring of an item (before combining with priorities/decay).
@dataclass
class ScoreResult:
    urgency: int
    reason: str = ""
    override: bool = False
