# store.py — data access layer over the SQLite schema (users, groups, feeds, items, scores, state, ranking, retention)
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Operations note:
# - upsert_item is idempotent (dedup via dedup_key) and reports content changes so the
#   daemon can trigger a targeted re-scoring.
# - All user-scoped queries strictly filter on user_id (tenant isolation).

import json
import logging

logger = logging.getLogger(__name__)


# --- Users ------------------------------------------------------------------

def create_user(conn, login, pw_hash, now, profile_text=None):
    cur = conn.execute(
        "INSERT INTO users (login, pw_hash, profile_text, is_active, created_ts) VALUES (?, ?, ?, 1, ?)",
        (login, pw_hash, profile_text, now),
    )
    conn.commit()
    return cur.lastrowid


def get_user_by_login(conn, login):
    return conn.execute("SELECT * FROM users WHERE login = ?", (login,)).fetchone()


# --- Feed groups ------------------------------------------------------------

def create_group(conn, user_id, name, now, priority=3, position=0, profile_text=None):
    cur = conn.execute(
        "INSERT INTO feed_groups (user_id, name, priority, position, profile_text, created_ts) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, name, priority, position, profile_text, now),
    )
    conn.commit()
    return cur.lastrowid


def list_groups(conn, user_id):
    return conn.execute(
        "SELECT * FROM feed_groups WHERE user_id = ? ORDER BY position, id", (user_id,)
    ).fetchall()


# --- Feeds ------------------------------------------------------------------

def create_feed(conn, group_id, connector_type, name, config_enc, now, priority=3,
                poll_interval=None, llm_scoring=True):
    cur = conn.execute(
        "INSERT INTO feeds (group_id, connector_type, name, priority, config_enc, enabled, "
        "poll_interval, next_poll_ts, status, error_count, created_ts, llm_scoring) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'new', 0, ?, ?)",
        (group_id, connector_type, name, priority, config_enc, poll_interval, now, now,
         1 if llm_scoring else 0),
    )
    conn.commit()
    return cur.lastrowid


def get_feed(conn, feed_id):
    return conn.execute("SELECT * FROM feeds WHERE id = ?", (feed_id,)).fetchone()


# Returns due, active feeds (next_poll_ts <= now or never polled yet).
def list_due_feeds(conn, now):
    return conn.execute(
        "SELECT * FROM feeds WHERE enabled = 1 AND (next_poll_ts IS NULL OR next_poll_ts <= ?) "
        "ORDER BY next_poll_ts",
        (now,),
    ).fetchall()


# Writes the poll result (status + next poll time) back. Error text carries no secrets.
def update_feed_status(conn, feed_id, status, next_poll_ts, status_detail=None, last_poll_ts=None, error_count=None):
    fields = ["status = ?", "next_poll_ts = ?", "status_detail = ?"]
    args = [status, next_poll_ts, status_detail]
    if last_poll_ts is not None:
        fields.append("last_poll_ts = ?")
        args.append(last_poll_ts)
    if error_count is not None:
        fields.append("error_count = ?")
        args.append(error_count)
    args.append(feed_id)
    conn.execute(f"UPDATE feeds SET {', '.join(fields)} WHERE id = ?", args)
    conn.commit()


# --- Items ------------------------------------------------------------------

# Inserts an item or updates it on a content change.
# Returns: (item_id, is_new, content_changed).
def upsert_item(conn, item, now):
    row = conn.execute(
        "SELECT id, content_hash FROM items WHERE dedup_key = ?", (item.dedup_key,)
    ).fetchone()
    content_hash = item.content_hash
    raw_json = json.dumps(item.raw) if item.raw is not None else None
    if row is None:
        cur = conn.execute(
            "INSERT INTO items (feed_id, user_id, dedup_key, source_type, external_id, title, body, "
            "sender, url, ts_source, ts_due, ts_fetched, content_hash, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item.feed_id, item.user_id, item.dedup_key, item.source_type, item.external_id,
             item.title, item.body, item.sender, item.url, item.ts_source, item.ts_due,
             now, content_hash, raw_json),
        )
        conn.commit()
        return cur.lastrowid, True, True
    item_id = row["id"]
    if row["content_hash"] != content_hash:
        conn.execute(
            "UPDATE items SET title = ?, body = ?, sender = ?, url = ?, ts_source = ?, ts_due = ?, "
            "content_hash = ?, raw_json = ? WHERE id = ?",
            (item.title, item.body, item.sender, item.url, item.ts_source, item.ts_due,
             content_hash, raw_json, item_id),
        )
        conn.commit()
        return item_id, False, True
    return item_id, False, False


# --- Scoring ----------------------------------------------------------------

# Writes/updates the score of an item (1:1, upsert via item_id).
def set_score(conn, item_id, urgency, reason, override, group_prio, feed_prio, base, final, model, now):
    conn.execute(
        "INSERT INTO item_scores (item_id, urgency, reason, override, group_prio, feed_prio, "
        "base_score, final_score, model, scored_ts, decay_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET urgency = excluded.urgency, reason = excluded.reason, "
        "override = excluded.override, group_prio = excluded.group_prio, feed_prio = excluded.feed_prio, "
        "base_score = excluded.base_score, final_score = excluded.final_score, model = excluded.model, "
        "scored_ts = excluded.scored_ts, decay_ts = excluded.decay_ts",
        (item_id, urgency, reason, 1 if override else 0, group_prio, feed_prio, base, final, model, now, now),
    )
    conn.commit()


# Updates only the deterministic decay part (without another LLM call).
def update_final_score(conn, item_id, final, now):
    conn.execute(
        "UPDATE item_scores SET final_score = ?, decay_ts = ? WHERE item_id = ?",
        (final, now, item_id),
    )
    conn.commit()


# Discards the score of an item (e.g. after a content change) -> it gets re-scored.
def clear_score(conn, item_id):
    conn.execute("DELETE FROM item_scores WHERE item_id = ?", (item_id,))
    conn.commit()


# Currently stored dedup_keys of a feed (so connectors only fetch what is new).
def feed_dedup_keys(conn, feed_id):
    return set(r[0] for r in conn.execute("SELECT dedup_key FROM items WHERE feed_id = ?", (feed_id,)))


# Removes items of a feed that no longer exist in the source (reconciliation).
# present_keys = dedup_keys currently present in the source. Returns: number removed.
def reconcile_feed(conn, feed_id, present_keys):
    rows = conn.execute("SELECT id, dedup_key FROM items WHERE feed_id = ?", (feed_id,)).fetchall()
    stale = [r["id"] for r in rows if r["dedup_key"] not in present_keys]
    for item_id in stale:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.commit()
    return len(stale)


# --- State ------------------------------------------------------------------

def set_state(conn, item_id, now, seen=None, snoozed_until=None, done=None):
    existing = conn.execute("SELECT item_id FROM item_state WHERE item_id = ?", (item_id,)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO item_state (item_id, seen, snoozed_until, done, updated_ts) VALUES (?, ?, ?, ?, ?)",
            (item_id, 1 if seen else 0, snoozed_until, 1 if done else 0, now),
        )
    else:
        sets, args = [], []
        if seen is not None:
            sets.append("seen = ?")
            args.append(1 if seen else 0)
        if snoozed_until is not None:
            sets.append("snoozed_until = ?")
            args.append(snoozed_until)
        if done is not None:
            sets.append("done = ?")
            args.append(1 if done else 0)
        sets.append("updated_ts = ?")
        args.append(now)
        args.append(item_id)
        conn.execute(f"UPDATE item_state SET {', '.join(sets)} WHERE item_id = ?", args)
    conn.commit()


# --- Ranking ----------------------------------------------------------------

# Open items of a user by final_score descending. Optionally filtered to one group.
def get_ranking(conn, user_id, now, group_id=None, limit=200):
    query = (
        "SELECT i.*, s.final_score, s.urgency, s.reason, s.override, s.rank_score, "
        "g.id AS group_id, g.name AS group_name, "
        "COALESCE(st.seen, 0) AS seen "
        "FROM items i "
        "JOIN item_scores s ON s.item_id = i.id "
        "JOIN feeds f ON f.id = i.feed_id "
        "JOIN feed_groups g ON g.id = f.group_id "
        "LEFT JOIN item_state st ON st.item_id = i.id "
        "WHERE i.user_id = ? AND COALESCE(st.done, 0) = 0 "
        "AND (st.snoozed_until IS NULL OR st.snoozed_until < ?) "
    )
    args = [user_id, now]
    if group_id is not None:
        query += "AND g.id = ? "
        args.append(group_id)
    # Sort order: the comparative rank_sort takes precedence (top-N order from the re-rank),
    # otherwise final_score. Both on the same scale -> new items not yet re-ranked sort in
    # correctly by final_score. Tie-breaker: newest item first, then ID.
    query += "ORDER BY COALESCE(s.rank_sort, s.final_score) DESC, i.ts_source DESC, i.id DESC LIMIT ?"
    args.append(limit)
    return conn.execute(query, args).fetchall()


# --- Comparative re-rank (the LLM sees the top-N together) ------------------

# Active users (for the periodic re-rank pass).
def list_active_users(conn):
    return conn.execute(
        "SELECT id, profile_text FROM users WHERE is_active = 1 ORDER BY id"
    ).fetchall()


# Resets rank_score/rank_sort of all of a user's items (before rewriting them).
def clear_rank_scores(conn, user_id):
    conn.execute(
        "UPDATE item_scores SET rank_score = NULL, rank_sort = NULL "
        "WHERE item_id IN (SELECT id FROM items WHERE user_id = ?)",
        (user_id,),
    )


# Writes an item's re-rank result: display score (0-100) and sort key.
def set_rank_score(conn, item_id, rank_score, rank_sort):
    conn.execute(
        "UPDATE item_scores SET rank_score = ?, rank_sort = ? WHERE item_id = ?",
        (rank_score, rank_sort, item_id),
    )


# Items that need (re-)scoring, including scoring context (priorities + profiles).
# rescore_age <= 0: ONLY items not yet scored (re-scoring only on content change
# via clear_score or on a profile/priority change). rescore_age > 0: additionally
# already-scored open items whose score is older than rescore_age.
def get_items_to_score(conn, now, rescore_age, limit=200):
    select = (
        "SELECT i.*, f.priority AS feed_prio, g.priority AS group_prio, "
        "f.llm_scoring AS llm_scoring, "
        "g.profile_text AS group_profile, u.profile_text AS user_profile "
        "FROM items i "
        "JOIN feeds f ON f.id = i.feed_id "
        "JOIN feed_groups g ON g.id = f.group_id "
        "JOIN users u ON u.id = i.user_id "
        "LEFT JOIN item_scores s ON s.item_id = i.id "
        "LEFT JOIN item_state st ON st.item_id = i.id "
        "WHERE COALESCE(st.done, 0) = 0 "
        "AND (st.snoozed_until IS NULL OR st.snoozed_until < ?) "
    )
    if rescore_age and rescore_age > 0:
        query = select + "AND (s.item_id IS NULL OR s.scored_ts < ?) ORDER BY s.scored_ts IS NOT NULL, s.scored_ts LIMIT ?"
        args = (now, now - rescore_age, limit)
    else:
        query = select + "AND s.item_id IS NULL ORDER BY i.id LIMIT ?"
        args = (now, limit)
    return conn.execute(query, args).fetchall()


# Discards all scores of a user's open items -> re-score with current profile/context
# (e.g. after changing the importance profile).
def clear_scores_for_user(conn, user_id):
    conn.execute("DELETE FROM item_scores WHERE item_id IN (SELECT id FROM items WHERE user_id = ?)", (user_id,))
    conn.commit()


# Discards a feed's scores -> re-scoring (e.g. after a priority change).
def clear_scores_for_feed(conn, feed_id):
    conn.execute("DELETE FROM item_scores WHERE item_id IN (SELECT id FROM items WHERE feed_id = ?)", (feed_id,))
    conn.commit()


# Scored, open items for the deterministic decay update (without LLM).
def get_decay_batch(conn, now, limit=2000):
    return conn.execute(
        "SELECT s.item_id, s.urgency, s.override, s.base_score, i.ts_source, i.ts_due "
        "FROM item_scores s "
        "JOIN items i ON i.id = s.item_id "
        "LEFT JOIN item_state st ON st.item_id = i.id "
        "WHERE COALESCE(st.done, 0) = 0 "
        "AND (st.snoozed_until IS NULL OR st.snoozed_until < ?) "
        "LIMIT ?",
        (now, limit),
    ).fetchall()


# Sets a feed's poll cursor (highest seen source timestamp).
def set_poll_cursor(conn, feed_id, cursor):
    conn.execute("UPDATE feeds SET poll_cursor = ? WHERE id = ?", (cursor, feed_id))
    conn.commit()


# --- Feed editing -----------------------------------------------------------

# Updates a feed's priority/poll interval/enabled (only the fields provided).
def update_feed_settings(conn, feed_id, priority=None, poll_interval=None, enabled=None, llm_scoring=None):
    sets, args = [], []
    if priority is not None:
        sets.append("priority = ?")
        args.append(priority)
    if poll_interval is not None:
        # poll_interval == 0 -> NULL (default from config.yaml).
        sets.append("poll_interval = ?")
        args.append(poll_interval or None)
    if enabled is not None:
        sets.append("enabled = ?")
        args.append(1 if enabled else 0)
    if llm_scoring is not None:
        sets.append("llm_scoring = ?")
        args.append(1 if llm_scoring else 0)
    if not sets:
        return
    args.append(feed_id)
    conn.execute(f"UPDATE feeds SET {', '.join(sets)} WHERE id = ?", args)
    conn.commit()


def delete_feed(conn, feed_id):
    conn.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))
    conn.commit()


# Sets a feed's next_poll_ts to "due now" (for a manual immediate poll).
def mark_feed_due(conn, feed_id, now):
    conn.execute("UPDATE feeds SET next_poll_ts = ? WHERE id = ?", (now, feed_id))
    conn.commit()


# --- Sync requests (manual trigger from the web UI) -------------------------

def create_sync_request(conn, feed_id, now):
    cur = conn.execute(
        "INSERT INTO sync_requests (feed_id, status, created_ts) VALUES (?, 'pending', ?)",
        (feed_id, now),
    )
    conn.commit()
    return cur.lastrowid


def take_pending_sync_requests(conn):
    return conn.execute(
        "SELECT s.id, s.feed_id FROM sync_requests s WHERE s.status = 'pending' ORDER BY s.id"
    ).fetchall()


def finish_sync_request(conn, req_id, now, status, detail=None):
    conn.execute(
        "UPDATE sync_requests SET status = ?, detail = ?, done_ts = ? WHERE id = ?",
        (status, detail, now, req_id),
    )
    conn.commit()


# --- Debug events -----------------------------------------------------------

# Writes a debug event and trims the table to the most recent `keep` entries.
def add_debug_event(conn, ts, kind, summary, detail=None, feed_id=None, user_id=None, keep=1000):
    conn.execute(
        "INSERT INTO debug_events (ts, feed_id, user_id, kind, summary, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (ts, feed_id, user_id, kind, summary, detail),
    )
    conn.execute(
        "DELETE FROM debug_events WHERE id <= (SELECT MAX(id) FROM debug_events) - ?",
        (keep,),
    )
    conn.commit()


# Live status overview for a user: per-feed item/score counts + totals,
# last scoring time and last daemon activity (heartbeat).
def get_status(conn, user_id):
    feeds = conn.execute(
        "SELECT f.id, f.name, f.connector_type, f.enabled, f.status, f.status_detail, "
        "f.last_poll_ts, f.next_poll_ts, f.poll_interval, f.error_count, "
        "(SELECT COUNT(*) FROM items i WHERE i.feed_id = f.id) AS items, "
        "(SELECT COUNT(*) FROM items i JOIN item_scores s ON s.item_id = i.id WHERE i.feed_id = f.id) AS scored "
        "FROM feeds f JOIN feed_groups g ON g.id = f.group_id "
        "WHERE g.user_id = ? ORDER BY g.position, f.id",
        (user_id,),
    ).fetchall()
    one = lambda q, a=(): conn.execute(q, a).fetchone()[0]
    totals = {
        "items": one("SELECT COUNT(*) FROM items WHERE user_id = ?", (user_id,)),
        "scored": one("SELECT COUNT(*) FROM items i JOIN item_scores s ON s.item_id = i.id WHERE i.user_id = ?", (user_id,)),
        "open_unscored": one(
            "SELECT COUNT(*) FROM items i LEFT JOIN item_scores s ON s.item_id = i.id "
            "LEFT JOIN item_state st ON st.item_id = i.id "
            "WHERE i.user_id = ? AND s.item_id IS NULL AND COALESCE(st.done, 0) = 0", (user_id,)),
        "done": one("SELECT COUNT(*) FROM items i JOIN item_state st ON st.item_id = i.id WHERE i.user_id = ? AND st.done = 1", (user_id,)),
        "pending_sync": one(
            "SELECT COUNT(*) FROM sync_requests sr JOIN feeds f ON f.id = sr.feed_id "
            "JOIN feed_groups g ON g.id = f.group_id WHERE g.user_id = ? AND sr.status = 'pending'", (user_id,)),
    }
    last_score = conn.execute(
        "SELECT s.scored_ts, i.title FROM item_scores s JOIN items i ON i.id = s.item_id "
        "WHERE i.user_id = ? ORDER BY s.scored_ts DESC LIMIT 1", (user_id,)).fetchone()
    last_event = conn.execute(
        "SELECT MAX(ts) FROM debug_events WHERE user_id = ? OR user_id IS NULL", (user_id,)).fetchone()[0]
    return {"feeds": feeds, "totals": totals, "last_score": last_score, "last_event": last_event}


# Debug events for a user (newest first), optionally filtered to one feed.
def get_debug_events(conn, user_id, limit=100, feed_id=None, kind=None):
    query = "SELECT * FROM debug_events WHERE (user_id = ? OR user_id IS NULL) "
    args = [user_id]
    if feed_id is not None:
        query += "AND feed_id = ? "
        args.append(feed_id)
    if kind:
        query += "AND kind = ? "
        args.append(kind)
    query += "ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return conn.execute(query, args).fetchall()


# --- Retention --------------------------------------------------------------

# Deletes expired items per the retention rules. Returns: number of items deleted.
def cleanup_retention(conn, now, done_age, due_grace, news_age, default_age):
    deleted = 0
    # Done items after their retention period.
    cur = conn.execute(
        "DELETE FROM items WHERE id IN (SELECT i.id FROM items i JOIN item_state st ON st.item_id = i.id "
        "WHERE st.done = 1 AND st.updated_ts < ?)",
        (now - done_age,),
    )
    deleted += cur.rowcount
    # Time-related items after due date + grace period.
    cur = conn.execute("DELETE FROM items WHERE ts_due IS NOT NULL AND ts_due < ?", (now - due_grace,))
    deleted += cur.rowcount
    # News/RSS after maximum age.
    cur = conn.execute(
        "DELETE FROM items WHERE source_type = 'rss' AND ts_fetched < ?", (now - news_age,)
    )
    deleted += cur.rowcount
    # Other open items after maximum age.
    cur = conn.execute(
        "DELETE FROM items WHERE ts_due IS NULL AND source_type != 'rss' AND ts_fetched < ?",
        (now - default_age,),
    )
    deleted += cur.rowcount
    conn.commit()
    return deleted
