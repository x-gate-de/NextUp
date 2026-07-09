# daemon.py — background service: polls feeds, normalizes/dedups items, scores via LLM, runs decay and retention
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Flow:
# - Four periodic loops: poll, scoring, decay, retention. Intervals come from config.yaml.
# - Network work (connector poll, LLM) runs outside the DB lock; DB access is serialized
#   by an asyncio.Lock (one SQLite connection, WAL).
# Operations note:
# - Errors stay isolated per feed/item; a feed error increments error_count and
#   pushes back the next poll with exponential backoff.
# - Secrets/item plaintext never appear in logs.

import asyncio
import logging
import time
from types import SimpleNamespace

from . import store
from .config import cfg_get
from .db import decrypt_config
from .connectors.registry import get_connector
from .scoring import ScoringParams, compute_scores, decay_factor

logger = logging.getLogger(__name__)


class NextUpDaemon:
    def __init__(self, conn, cfg, llm_client):
        self.conn = conn
        self.cfg = cfg
        self.llm = llm_client
        self.fernet_key = cfg_get(cfg, "security.fernet_key")
        self.db_lock = asyncio.Lock()

        # Intervals/parameters with defaults from SPEC.
        self.poll_default = int(cfg_get(cfg, "polling.default_interval", 300))
        self.backoff_start = int(cfg_get(cfg, "polling.error_backoff_start", 60))
        self.backoff_max = int(cfg_get(cfg, "polling.error_backoff_max", 3600))
        self.rescore_interval = int(cfg_get(cfg, "scoring.rescore_interval", 1800))
        # Cadence of the score loop: how often we look for unscored/due items.
        # Deliberately short (score new items quickly); rescore_interval only controls
        # when already-scored items get re-scored.
        self.score_tick = int(cfg_get(cfg, "scoring.score_tick", 60))
        self.decay_interval = int(cfg_get(cfg, "scoring.decay_tick", 300))
        self.retention_interval = 24 * 3600
        self.decay_enabled = bool(cfg_get(cfg, "scoring.time_decay_enabled", True))
        # Cadence of the command loop (manual sync triggers from the web UI).
        self.commands_tick = int(cfg_get(cfg, "polling.commands_tick", 5))
        # Debug log for the web UI: capture LLM input/output? (development)
        self.debug_capture = bool(cfg_get(cfg, "debug.capture_llm", True))
        self.debug_keep = int(cfg_get(cfg, "debug.max_events", 1000))

        self.params = ScoringParams(
            override_threshold=int(cfg_get(cfg, "scoring.override_threshold", 90)),
            override_floor=float(cfg_get(cfg, "scoring.override_floor", 1000.0)),
        )
        self.model_name = cfg_get(cfg, "llm.model", "")

        # Comparative re-rank pass: the LLM sees the top-N open items together and orders
        # them relatively (resolves the clustering of equal scores at the top).
        self.rerank_enabled = bool(cfg_get(cfg, "scoring.rerank_enabled", True))
        self.rerank_top_n = int(cfg_get(cfg, "scoring.rerank_top_n", 10))
        self.rerank_interval = int(cfg_get(cfg, "scoring.rerank_interval", 600))
        self.rerank_timeout = int(cfg_get(cfg, "scoring.rerank_timeout", 240))

    # --- Poll -----------------------------------------------------------------

    async def poll_once(self):
        now = time.time()
        async with self.db_lock:
            feeds = [dict(r) for r in store.list_due_feeds(self.conn, now)]
        for feed in feeds:
            await self._poll_feed(feed)

    async def _poll_feed(self, feed):
        feed_id = feed["id"]
        interval = feed["poll_interval"] or self.poll_default
        try:
            config = decrypt_config(self.fernet_key, feed["config_enc"])
            connector = get_connector(feed["connector_type"])
            ctx = SimpleNamespace(feed_id=feed_id, user_id=None)
            # Determine the feed's user_id and already-known dedup_keys.
            async with self.db_lock:
                ctx.user_id = self._feed_user_id(feed_id)
                known_keys = store.feed_dedup_keys(self.conn, feed_id)
            # Network poll outside the lock.
            items, next_since, present_keys = await connector.poll(
                ctx, config, feed.get("poll_cursor"), known_keys)
        except Exception as exc:
            await self._mark_feed_error(feed, exc)
            return

        now = time.time()
        async with self.db_lock:
            for item in items:
                _, _, changed = store.upsert_item(self.conn, item, now)
                # A content change discards the old score -> re-scoring.
                if changed:
                    existing = self.conn.execute(
                        "SELECT id FROM items WHERE dedup_key = ?", (item.dedup_key,)
                    ).fetchone()
                    if existing is not None:
                        store.clear_score(self.conn, existing["id"])
            # Reconciliation: remove items that no longer exist in the source.
            removed = store.reconcile_feed(self.conn, feed_id, present_keys) if present_keys is not None else 0
            if next_since is not None:
                store.set_poll_cursor(self.conn, feed_id, next_since)
            store.update_feed_status(
                self.conn, feed_id, "ok", now + interval,
                status_detail=None, last_poll_ts=now, error_count=0,
            )
            summary = f"{len(items)} new" + (f", {removed} removed" if removed else "")
            store.add_debug_event(
                self.conn, now, "poll", summary,
                feed_id=feed_id, user_id=ctx.user_id, keep=self.debug_keep,
            )
        logger.info("Feed %s polled: %d new, %d removed", feed_id, len(items), removed)

    def _feed_user_id(self, feed_id):
        row = self.conn.execute(
            "SELECT g.user_id AS uid FROM feeds f JOIN feed_groups g ON g.id = f.group_id "
            "WHERE f.id = ?",
            (feed_id,),
        ).fetchone()
        return row["uid"] if row else None

    async def _mark_feed_error(self, feed, exc):
        now = time.time()
        error_count = (feed["error_count"] or 0) + 1
        backoff = min(self.backoff_start * (2 ** (error_count - 1)), self.backoff_max)
        # Store/log only the error type, no secrets or response content.
        detail = type(exc).__name__
        async with self.db_lock:
            store.update_feed_status(
                self.conn, feed["id"], "error", now + backoff,
                status_detail=detail, last_poll_ts=now, error_count=error_count,
            )
            store.add_debug_event(
                self.conn, now, "error", f"Poll error: {detail}",
                feed_id=feed["id"], user_id=self._feed_user_id(feed["id"]), keep=self.debug_keep,
            )
        logger.warning("Feed %s error (%s), next retry in %ds", feed["id"], detail, backoff)

    # --- Scoring --------------------------------------------------------------

    async def score_once(self):
        now = time.time()
        async with self.db_lock:
            rows = [dict(r) for r in store.get_items_to_score(self.conn, now, self.rescore_interval)]
        for row in rows:
            await self._score_item(row)

    async def _score_item(self, row):
        # Feeds without LLM scoring (e.g. a syslog room): deterministic, no Ollama load.
        # Neutral urgency -> order comes from priority + recency (decay).
        if not row.get("llm_scoring", 1):
            now = time.time()
            base, final = compute_scores(50, False, row["group_prio"], row["feed_prio"],
                                         now, row.get("ts_source"), row.get("ts_due"), self.params)
            async with self.db_lock:
                store.set_score(self.conn, row["id"], 50, "(no LLM scoring)", False,
                                row["group_prio"], row["feed_prio"], base, final, "-", now)
            return

        item_obj = SimpleNamespace(**row)
        # Optionally capture LLM input/output for the debug log.
        debug = {} if self.debug_capture else None
        try:
            result = await self.llm.score(item_obj, row.get("user_profile"), row.get("group_profile"), debug=debug)
        except Exception as exc:
            logger.warning("Scoring item %s failed: %s", row["id"], type(exc).__name__)
            return
        now = time.time()
        base, final = compute_scores(
            result.urgency, result.override, row["group_prio"], row["feed_prio"],
            now, row.get("ts_source"), row.get("ts_due"), self.params,
        )
        async with self.db_lock:
            store.set_score(
                self.conn, row["id"], result.urgency, result.reason, result.override,
                row["group_prio"], row["feed_prio"], base, final, self.model_name, now,
            )
            if debug is not None:
                detail = "SYSTEM:\n{}\n\nUSER:\n{}\n\nRESPONSE:\n{}".format(
                    debug.get("system", ""), debug.get("user", ""),
                    debug.get("raw") or debug.get("error") or "",
                )
                store.add_debug_event(
                    self.conn, now, "llm",
                    f"u={result.urgency} override={result.override} | {row.get('title') or ''}"[:200],
                    detail=detail, feed_id=row.get("feed_id"), user_id=row.get("user_id"),
                    keep=self.debug_keep,
                )

    # --- Decay ----------------------------------------------------------------

    async def decay_once(self):
        if not self.decay_enabled:
            return
        now = time.time()
        async with self.db_lock:
            rows = [dict(r) for r in store.get_decay_batch(self.conn, now)]
            for row in rows:
                final = self._decayed_final(row, now)
                store.update_final_score(self.conn, row["item_id"], final, now)

    def _decayed_final(self, row, now):
        # Same formula as scoring.final_score: decay on the base score, override as an
        # additive bonus (no plateau).
        score = row["base_score"] * decay_factor(now, row["ts_source"], row["ts_due"], self.params)
        if row["override"] and row["urgency"] >= self.params.override_threshold:
            score += self.params.override_floor
        return score

    # --- Comparative re-rank --------------------------------------------------

    async def rerank_once(self):
        if not self.rerank_enabled:
            return
        now = time.time()
        async with self.db_lock:
            users = [dict(r) for r in store.list_active_users(self.conn)]
        for u in users:
            async with self.db_lock:
                rows = [dict(r) for r in store.get_ranking(self.conn, u["id"], now, None, self.rerank_top_n)]
            # With fewer than two items there is nothing to compare.
            if len(rows) < 2:
                continue
            objs = [SimpleNamespace(**r) for r in rows]
            try:
                mapping = await self.llm.rerank(objs, u.get("profile_text"), timeout=self.rerank_timeout)
            except Exception as exc:
                logger.warning("Re-rank for user %s failed: %s", u["id"], type(exc).__name__)
                continue
            # Only items with a valid comparison score, sorted by it descending.
            order = sorted((i for i in range(1, len(rows) + 1) if i in mapping),
                           key=lambda i: mapping[i], reverse=True)
            if not order:
                continue
            # rank_sort: permute the existing final_scores of the top-N according to the
            # comparison (highest comparison score -> highest existing final_score). This keeps
            # the block within its score range, and new items that were not re-ranked still
            # sort in correctly by final_score.
            finals_desc = sorted((r["final_score"] or 0.0) for r in rows)[::-1]
            async with self.db_lock:
                store.clear_rank_scores(self.conn, u["id"])
                for pos, idx in enumerate(order):
                    item = rows[idx - 1]
                    store.set_rank_score(self.conn, item["id"], mapping[idx], finals_desc[pos])
            logger.info("Re-rank for user %s: %d items reordered", u["id"], len(order))

    # --- Commands (manual syncs from the web UI) ------------------------------

    async def commands_once(self):
        async with self.db_lock:
            reqs = [dict(r) for r in store.take_pending_sync_requests(self.conn)]
        for req in reqs:
            await self._handle_sync(req)

    async def _handle_sync(self, req):
        async with self.db_lock:
            feed = self.conn.execute("SELECT * FROM feeds WHERE id = ?", (req["feed_id"],)).fetchone()
            feed = dict(feed) if feed else None
        if not feed:
            async with self.db_lock:
                store.finish_sync_request(self.conn, req["id"], time.time(), "error", "Feed not found")
            return
        # Poll immediately (regardless of the interval) and score right away.
        await self._poll_feed(feed)
        await self.score_once()
        async with self.db_lock:
            row = self.conn.execute("SELECT status, status_detail FROM feeds WHERE id = ?", (req["feed_id"],)).fetchone()
            status = row["status"] if row else "unknown"
            detail = row["status_detail"] if row and row["status_detail"] else "ok"
            store.finish_sync_request(self.conn, req["id"], time.time(), "done", f"{status}: {detail}")

    # --- Retention ------------------------------------------------------------

    async def retention_once(self):
        now = time.time()
        async with self.db_lock:
            deleted = store.cleanup_retention(
                self.conn, now,
                done_age=int(cfg_get(self.cfg, "retention.done_age", 7 * 24 * 3600)),
                due_grace=int(cfg_get(self.cfg, "retention.due_grace", 24 * 3600)),
                news_age=int(cfg_get(self.cfg, "retention.news_age", 14 * 24 * 3600)),
                default_age=int(cfg_get(self.cfg, "retention.default_age", 30 * 24 * 3600)),
            )
        if deleted:
            logger.info("Retention: removed %d items", deleted)

    # --- Loops ----------------------------------------------------------------

    async def _loop(self, coro_factory, interval, name):
        while True:
            try:
                await coro_factory()
            except Exception as exc:
                logger.error("Loop %s error: %s", name, type(exc).__name__)
            await asyncio.sleep(interval)

    async def run(self):
        logger.info("NextUp daemon starting")
        loops = [
            self._loop(self.poll_once, self.poll_default, "poll"),
            self._loop(self.score_once, self.score_tick, "score"),
            self._loop(self.commands_once, self.commands_tick, "commands"),
            self._loop(self.decay_once, self.decay_interval, "decay"),
            self._loop(self.retention_once, self.retention_interval, "retention"),
        ]
        if self.rerank_enabled:
            loops.append(self._loop(self.rerank_once, self.rerank_interval, "rerank"))
        await asyncio.gather(*loops)
