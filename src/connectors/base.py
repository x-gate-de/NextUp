# base.py — Common interface shared by all connectors.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Common interface for all connectors (reusable import modules).
# Flow:
# - validate_config(): connection test when a feed is created.
# - discover():        selectable sub-objects (e.g. IMAP folders, calendars) for the UI.
# - poll():            return normalized items from time `since` onward.
# Operations and maintenance notes:
# - Connectors know nothing about scoring or the web UI; they only return items.
# - A connector's errors stay scoped to its feed (the daemon catches them).

from dataclasses import dataclass


# Minimal context the daemon passes per feed to the connector (for dedup_key etc.).
@dataclass
class FeedContext:
    feed_id: int
    user_id: int


class Connector:
    connector_type = ""

    # Checks the configuration/connection. Returns: (ok: bool, detail: str without secrets).
    async def validate_config(self, config):
        raise NotImplementedError

    # Returns selectable sub-objects as a list of dicts ({"id":..., "label":...}).
    async def discover(self, config):
        raise NotImplementedError

    # Returns (items, next_since, present_keys) from `since` (Unix seconds, None=all).
    # - items: new/changed normalized items.
    # - next_since: cursor for the next call (or None).
    # - present_keys: set of dedup_keys currently present in the source ->
    #   the daemon removes items of this feed that are no longer included
    #   (automatic disappearance, no manual confirmation). None = append-only
    #   (no reconciliation; cleanup only via retention/status).
    # known_keys: dedup_keys already stored for this feed (so e.g. IMAP only loads
    #   new messages in full text). May be ignored.
    async def poll(self, ctx, config, since, known_keys=None):
        raise NotImplementedError
