# scripts/selftest_core.py — Smoke test of the core layer without external services.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Covers schema, crypto, persistence, scoring computation and ranking order.
# Flow: create temp DB, create user/group/feed, upsert two items, score them,
#   check ranking (override item first), check dedup/content hash.
# Usage: python3 -m scripts.selftest_core   (from the project root)

import os
import sys
import tempfile

# Project root onto the path so that `import src...` works without installation.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.fernet import Fernet

from src import db, store
from src.models import Item
from src.scoring import ScoringParams, compute_scores


def main():
    path = tempfile.mktemp(suffix=".db")
    conn = db.connect(path)
    try:
        key = Fernet.generate_key().decode()

        # Crypto roundtrip of the feed configuration.
        cfg = {"base_url": "https://chat.example.com", "token": "geheim"}
        enc = db.encrypt_config(key, cfg)
        assert db.decrypt_config(key, enc) == cfg
        assert "geheim" not in enc  # secret not in plaintext

        # Password hashing.
        h = db.hash_password("hunter2")
        assert db.verify_password("hunter2", h)
        assert not db.verify_password("falsch", h)

        now = 1_000_000.0
        params = ScoringParams()

        user_id = store.create_user(conn, "alice", h, now, profile_text="GF, Ausfaelle zuerst")
        group_id = store.create_group(conn, user_id, "Work", now, priority=5)
        feed_id = store.create_feed(conn, group_id, "chat", "Firmenchat", enc, now, priority=3)

        # Two items: one normal, one critical (override).
        normal = Item(feed_id, user_id, "chat", "1", title="Tom", body="Mittagessen?", ts_source=now)
        urgent = Item(feed_id, user_id, "chat", "2", title="Monitoring", body="Server down", ts_source=now)

        nid, new1, ch1 = store.upsert_item(conn, normal, now)
        uid, new2, ch2 = store.upsert_item(conn, urgent, now)
        assert new1 and new2 and ch1 and ch2

        # Idempotency: re-upsert without change reports no update.
        _, new1b, ch1b = store.upsert_item(conn, normal, now)
        assert (not new1b) and (not ch1b)

        # Content hash: body change is detected.
        normal.body = "Mittagessen um 12?"
        _, new1c, ch1c = store.upsert_item(conn, normal, now)
        assert (not new1c) and ch1c

        # Score and write scores.
        b1, f1 = compute_scores(30, False, 5, 3, now, normal.ts_source, None, params)
        store.set_score(conn, nid, 30, "smalltalk", False, 5, 3, b1, f1, "test", now)
        b2, f2 = compute_scores(98, True, 5, 3, now, urgent.ts_source, None, params)
        store.set_score(conn, uid, 98, "Ausfall", True, 5, 3, b2, f2, "test", now)

        ranking = store.get_ranking(conn, user_id, now)
        assert [r["id"] for r in ranking] == [uid, nid], "override item must come first"
        assert ranking[0]["override"] == 1

        # State: done -> drops out of the ranking.
        store.set_state(conn, uid, now, done=True)
        ranking2 = store.get_ranking(conn, user_id, now)
        assert [r["id"] for r in ranking2] == [nid]

        print("core self-test OK")
    finally:
        conn.close()
        os.remove(path)


if __name__ == "__main__":
    main()
