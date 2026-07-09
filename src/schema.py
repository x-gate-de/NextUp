# schema.py — central SQLite schema for NextUp (users, groups, feeds, items, scores, state)
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Shared by the daemon (writer) and the web UI (reader).
# Flow:
# - ensure_schema(conn) creates all tables/indexes idempotently and enables WAL.
# - Column migrations are idempotent (ADD COLUMN only when missing).
# Operations note:
# - WAL allows concurrent reading (web UI) and writing (daemon).
# - Each item belongs to exactly one user (feeds are user-bound); item_scores and
#   item_state are therefore unique by item_id alone (1:1 with the item).
# - Feed credentials live only Fernet-encrypted in feeds.config_enc.

import logging

logger = logging.getLogger(__name__)


# Adds a column if it does not yet exist in the table.
def _add_column_if_missing(conn, table, column, ddl):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


# Creates all tables/indexes idempotently and enables WAL + busy_timeout.
def ensure_schema(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    # Keep foreign keys enforced so orphaned items/scores do not linger.
    conn.execute("PRAGMA foreign_keys=ON")

    # User accounts. profile_text is the global importance profile text (scoring context).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  login TEXT UNIQUE NOT NULL,"
        "  pw_hash TEXT NOT NULL,"
        "  profile_text TEXT,"
        "  is_active INTEGER NOT NULL DEFAULT 1,"
        "  created_ts REAL NOT NULL"
        ")"
    )

    # Feed groups per user. priority is a level 1..5 (default 3 = neutral).
    # profile_text augments the user profile text for scoring this group.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feed_groups ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
        "  name TEXT NOT NULL,"
        "  priority INTEGER NOT NULL DEFAULT 3,"
        "  position INTEGER NOT NULL DEFAULT 0,"
        "  profile_text TEXT,"
        "  created_ts REAL NOT NULL,"
        "  UNIQUE (user_id, name)"
        ")"
    )

    # Feeds = a configured instance of a connector type. config_enc holds the
    # complete feed configuration including secrets as Fernet text (JSON -> Fernet).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feeds ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  group_id INTEGER NOT NULL REFERENCES feed_groups(id) ON DELETE CASCADE,"
        "  connector_type TEXT NOT NULL,"       # 'chat','imap','caldav','odoo_helpdesk','odoo_project','rss'
        "  name TEXT NOT NULL,"
        "  priority INTEGER NOT NULL DEFAULT 3,"
        "  config_enc TEXT NOT NULL,"           # Fernet-encrypted configuration (secrets)
        "  enabled INTEGER NOT NULL DEFAULT 1,"
        "  poll_interval INTEGER,"              # NULL = default from config.yaml
        "  last_poll_ts REAL,"
        "  next_poll_ts REAL,"
        "  status TEXT NOT NULL DEFAULT 'new'," # new / ok / error
        "  status_detail TEXT,"                 # error text (without secrets) for display
        "  error_count INTEGER NOT NULL DEFAULT 0,"
        "  created_ts REAL NOT NULL"
        ")"
    )
    # poll_cursor holds the highest seen source timestamp (the `since` for the next
    # fetch); kept separate from last_poll_ts (wall-clock of the last poll attempt).
    _add_column_if_missing(conn, "feeds", "poll_cursor", "poll_cursor REAL")
    # llm_scoring=0: do NOT score items of this feed with the LLM (deterministic from
    # priority + recency). For high-volume sources such as syslog rooms.
    _add_column_if_missing(conn, "feeds", "llm_scoring", "llm_scoring INTEGER NOT NULL DEFAULT 1")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feeds_group ON feeds (group_id)")
    # Next-poll due date: the scheduler picks enabled feeds by next_poll_ts.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_feeds_due ON feeds (enabled, next_poll_ts)"
    )

    # Normalized entries from all sources. dedup_key (source + external ID) makes
    # ingestion idempotent. ts_due drives the decay for time-related sources.
    # content_hash detects content changes and triggers re-scoring.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS items ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,"
        "  user_id INTEGER NOT NULL,"           # denormalized for fast tenant filtering
        "  dedup_key TEXT UNIQUE NOT NULL,"
        "  source_type TEXT NOT NULL,"
        "  external_id TEXT,"
        "  title TEXT,"
        "  body TEXT,"
        "  sender TEXT,"
        "  url TEXT,"
        "  ts_source REAL,"                     # timestamp from the source (mail date etc.)
        "  ts_due REAL,"                        # optional: appointment/deadline -> decay boost
        "  ts_fetched REAL NOT NULL,"
        "  content_hash TEXT,"
        "  raw_json TEXT"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_feed ON items (feed_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_user ON items (user_id)")

    # Score per item (1:1). base_score = urgency * priority weights; final_score after
    # decay/override. override is only valid when urgency >= threshold (see SPEC F4).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS item_scores ("
        "  item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,"
        "  urgency INTEGER,"
        "  reason TEXT,"
        "  override INTEGER NOT NULL DEFAULT 0,"
        "  group_prio INTEGER,"
        "  feed_prio INTEGER,"
        "  base_score REAL,"
        "  final_score REAL,"
        "  model TEXT,"
        "  scored_ts REAL,"                     # last LLM scoring
        "  decay_ts REAL"                       # last deterministic decay update
        ")"
    )
    # The ranking query sorts open items by final_score descending.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scores_final ON item_scores (final_score)"
    )
    # Comparative re-rank pass (the LLM sees the top-N together):
    # - rank_score: 0..100 display figure (spread out, for a gauge/list).
    # - rank_sort: sort key on the final_score scale (a permutation of the top-N scores
    #   per the comparison), so new items still sort in by final_score.
    # Both NULL while an item is not (or no longer) inside the re-rank window.
    _add_column_if_missing(conn, "item_scores", "rank_score", "rank_score REAL")
    _add_column_if_missing(conn, "item_scores", "rank_sort", "rank_sort REAL")

    # User state per item (NextUp-only, never written back to source systems).
    # snoozed_until in the future hides the item until then; done permanently.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS item_state ("
        "  item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,"
        "  seen INTEGER NOT NULL DEFAULT 0,"
        "  snoozed_until REAL,"
        "  done INTEGER NOT NULL DEFAULT 0,"
        "  updated_ts REAL"
        ")"
    )

    # Manual sync triggers from the web UI ("sync now"); the daemon processes them
    # promptly (immediate poll of the feed, regardless of the poll interval).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sync_requests ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,"
        "  status TEXT NOT NULL DEFAULT 'pending',"   # pending / done / error
        "  detail TEXT,"
        "  created_ts REAL NOT NULL,"
        "  done_ts REAL"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_status ON sync_requests (status, id)")

    # Debug events for the web UI (development): poll results and the exact LLM
    # input/output per item. Trimmed to the most recent N entries.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS debug_events ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  ts REAL NOT NULL,"
        "  feed_id INTEGER,"
        "  user_id INTEGER,"
        "  kind TEXT NOT NULL,"          # poll / llm / sync / error
        "  summary TEXT,"
        "  detail TEXT"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_debug_user ON debug_events (user_id, id)")

    conn.commit()
