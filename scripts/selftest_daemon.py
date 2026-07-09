# scripts/selftest_daemon.py — End-to-end smoke test of the daemon without external services.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# A fake connector supplies items, a fake LLM scores them, the daemon polls/scores/decays;
# the result is checked.
# Usage: ./venv/bin/python -m scripts.selftest_daemon  (from the project root)

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.fernet import Fernet

from src import db, store
from src import daemon as daemon_module
from src.daemon import NextUpDaemon
from src.models import Item, ScoreResult


# Controls which items the source currently "contains" (for the reconciliation test).
RECON_MODE = "full"


# Fake connector: returns two messages + present_keys (currently present dedup_keys).
class FakeConnector:
    connector_type = "chat"

    async def poll(self, ctx, config, since, known_keys=None):
        i1 = Item(ctx.feed_id, ctx.user_id, "chat", "1", title="Tom", body="Mittagessen?", ts_source=1000.0)
        i2 = Item(ctx.feed_id, ctx.user_id, "chat", "2", title="Monitoring", body="Server down", ts_source=1000.0)
        if RECON_MODE == "reduced":
            # Source now contains only i1 -> i2 must disappear from NextUp.
            return [i1], 1000.0, {i1.dedup_key}
        return [i1, i2], 1000.0, {i1.dedup_key, i2.dedup_key}


# Fake LLM: critical on "down", otherwise harmless. rerank deliberately ranks "Tom"
# high to exercise the comparative reordering.
class FakeLLM:
    async def score(self, item, user_profile=None, group_profile=None, debug=None):
        if item.body and "down" in item.body.lower():
            return ScoreResult(urgency=96, reason="Ausfall", override=True)
        return ScoreResult(urgency=25, reason="smalltalk", override=False)

    async def rerank(self, items, user_profile=None, timeout=None):
        out = {}
        for i, it in enumerate(items, 1):
            out[i] = 90 if (getattr(it, "title", "") or "").startswith("Tom") else 10
        return out


async def run():
    path = tempfile.mktemp(suffix=".db")
    conn = db.connect(path)
    try:
        key = Fernet.generate_key().decode()
        cfg = {"security": {"fernet_key": key}, "llm": {"model": "fake"}}

        now = 1000.0
        h = db.hash_password("x")
        user_id = store.create_user(conn, "alice", h, now, profile_text="GF")
        group_id = store.create_group(conn, user_id, "Work", now, priority=4)
        enc = db.encrypt_config(key, {"base_url": "https://chat.example.com", "token": "t"})
        feed_id = store.create_feed(conn, group_id, "chat", "Chat", enc, now, priority=3)

        # Redirect the daemon's connector resolution to the fake.
        daemon_module.get_connector = lambda t: FakeConnector()

        d = NextUpDaemon(conn, cfg, FakeLLM())

        await d.poll_once()
        items = conn.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
        assert items == 2, f"expected 2 items, got {items}"
        feed = store.get_feed(conn, feed_id)
        assert feed["status"] == "ok" and feed["poll_cursor"] == 1000.0

        await d.score_once()
        scored = conn.execute("SELECT COUNT(*) AS c FROM item_scores").fetchone()["c"]
        assert scored == 2

        ranking = store.get_ranking(conn, user_id, now=2000.0)
        assert ranking[0]["title"] == "Monitoring", "critical item must be on top"
        assert ranking[0]["override"] == 1

        # Decay run must not drag the override item down.
        top_before = ranking[0]["final_score"]
        await d.decay_once()
        ranking2 = store.get_ranking(conn, user_id, now=2000.0)
        assert ranking2[0]["title"] == "Monitoring"
        assert ranking2[0]["final_score"] >= top_before - 1e-6

        # Comparative re-rank: FakeLLM ranks "Tom" high -> it must rise above "Monitoring",
        # rank_score is written for display.
        await d.rerank_once()
        rr = store.get_ranking(conn, user_id, now=2000.0)
        assert rr[0]["title"] == "Tom", [x["title"] for x in rr]
        assert rr[0]["rank_score"] == 90
        # Switch back to score-based ordering for the checks that follow.
        store.clear_rank_scores(conn, user_id)

        # Idempotency: re-poll creates no duplicates.
        await d.poll_once()
        items2 = conn.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
        assert items2 == 2

        # Manual sync via the command loop: create and process the request.
        store.create_sync_request(conn, feed_id, now)
        await d.commands_once()
        req = conn.execute("SELECT status FROM sync_requests ORDER BY id DESC LIMIT 1").fetchone()
        assert req["status"] == "done"
        # Debug events (poll + LLM input/output) were recorded.
        kinds = set(r[0] for r in conn.execute("SELECT DISTINCT kind FROM debug_events"))
        assert "poll" in kinds and "llm" in kinds, kinds

        # Reconciliation: if an item disappears from the source, the poll removes it from NextUp.
        global RECON_MODE
        RECON_MODE = "reduced"
        await d._poll_feed(dict(store.get_feed(conn, feed_id)))
        remaining = [r["external_id"] for r in conn.execute("SELECT external_id FROM items")]
        assert remaining == ["1"], remaining

        # llm_scoring=0: deterministic scoring without LLM (model '-', fixed note).
        feed2 = store.create_feed(conn, group_id, "chat", "Syslog", enc, now, priority=1, llm_scoring=False)
        sitem = Item(feed2, user_id, "chat", "x1", title="syslog", body="link down eth0", ts_source=1000.0)
        store.upsert_item(conn, sitem, now)
        await d.score_once()
        srow = conn.execute(
            "SELECT s.reason, s.model FROM item_scores s JOIN items i ON i.id = s.item_id "
            "WHERE i.dedup_key = ?", (sitem.dedup_key,)).fetchone()
        assert srow and srow["reason"] == "(no LLM scoring)" and srow["model"] == "-", dict(srow) if srow else None

        print("daemon self-test OK")
    finally:
        conn.close()
        os.remove(path)


if __name__ == "__main__":
    asyncio.run(run())
