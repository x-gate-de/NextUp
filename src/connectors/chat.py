# chat.py — Connector for the company chat via its read-only API.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Connector for the company chat (the chat archive service) via its read-only API.
#   Contract: the chat service's read API.
# Flow:
# - discover(): GET /api/v1/chats -> rooms/people to select in the UI.
# - poll(): per room/person (config.partner) GET /api/v1/messages?partner=&hours=<max_age>
#   -> messages from the last N hours; older ones drop out automatically via reconciliation.
#   Without partner: legacy via /api/feed (all rooms, append-only).
# Operations and maintenance notes:
# - Configuration (config dict): base_url, token, partner(JID), is_room(bool),
#   max_age_hours(int), include_outgoing(bool).
# - The token determines the account server-side; it must never appear in logs.
# - TLS verification is the default (https endpoint).

import hashlib
import logging
from urllib.parse import quote

import httpx

from ..models import Item
from .base import Connector

logger = logging.getLogger(__name__)

# Upper limit per request per the chat service's read API.
_MAX_LIMIT = 1000
_DEFAULT_MAX_AGE_HOURS = 24


class ChatConnector(Connector):
    connector_type = "chat"

    def _client(self, config):
        token = config.get("token", "")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        verify = config.get("tls_verify", True)
        timeout = config.get("timeout", 30)
        return httpx.AsyncClient(base_url=config["base_url"].rstrip("/"), headers=headers,
                                 verify=verify, timeout=timeout)

    # Lightweight connection test: fetch one item and check for HTTP 200.
    async def validate_config(self, config):
        if not config.get("base_url") or not config.get("token"):
            return False, "base_url and token are required"
        try:
            async with self._client(config) as client:
                resp = await client.get("/api/feed", params={"limit": 1})
            if resp.status_code == 401:
                return False, "Token invalid (401)"
            resp.raise_for_status()
            return True, "ok"
        except httpx.HTTPError as exc:
            # Return error text without secrets.
            return False, f"Connection failed: {type(exc).__name__}"

    # Lists the account's rooms/people for selection (one feed is created per room/person).
    async def discover(self, config):
        async with self._client(config) as client:
            resp = await client.get("/api/v1/chats")
            resp.raise_for_status()
            data = resp.json()
        out = []
        for ch in data.get("chats", []):
            is_room = bool(ch.get("is_room"))
            name = ch.get("name") or ch.get("partner")
            out.append({
                "id": ch["partner"],
                "label": f"{name} " + ("(Room)" if is_room else "(1:1)"),
                "is_room": is_room,
                "count": ch.get("count"),
            })
        return out

    async def poll(self, ctx, config, since, known_keys=None):
        # Room/person feed: only its messages within the time window.
        if config.get("partner"):
            return await self._poll_room(ctx, config)
        # Legacy: all rooms via /api/feed (append-only).
        params = {
            "since": since or 0,
            "limit": min(int(config.get("limit", 200)), _MAX_LIMIT),
            "include_outgoing": bool(config.get("include_outgoing", False)),
            "include_muc": bool(config.get("include_muc", True)),
        }
        async with self._client(config) as client:
            resp = await client.get("/api/feed", params=params)
            resp.raise_for_status()
            data = resp.json()
        items, next_since = self._to_items(ctx, data, since, config["base_url"].rstrip("/"))
        return items, next_since, None

    # Polls a single room/person over the time window max_age_hours.
    # present_keys = all messages within the window -> older ones are removed by the daemon
    # (notifications expire over time).
    async def _poll_room(self, ctx, config):
        hours = int(config.get("max_age_hours", _DEFAULT_MAX_AGE_HOURS))
        params = {
            "partner": config["partner"],
            "hours": hours,
            "limit": _MAX_LIMIT,
            "include_outgoing": bool(config.get("include_outgoing", False)),
        }
        async with self._client(config) as client:
            resp = await client.get("/api/v1/messages", params=params)
            resp.raise_for_status()
            data = resp.json()
        return self._room_items(ctx, config, data)

    # Maps the /api/v1/messages response to items. Pure -> testable in isolation.
    def _room_items(self, ctx, config, data):
        base_url = config["base_url"].rstrip("/")
        partner = config["partner"]
        is_room = bool(config.get("is_room"))
        deep_link = base_url + "/c/" + quote(partner)
        items = []
        present = set()
        for msg in data.get("messages", []):
            ts = msg.get("ts")
            text = msg.get("text")
            # Attachment/not decryptable: show a note instead of text (the API then returns text=null).
            body = text if text else "[Attachment/encrypted]"
            # /api/v1/messages has no message ID -> synthesize a stable key.
            external_id = f"{ts}:{self._hash(msg.get('sender'), text)}"
            item = Item(
                feed_id=ctx.feed_id,
                user_id=ctx.user_id,
                source_type="groupchat" if is_room else "chat",
                external_id=external_id,
                title=msg.get("name") or partner,
                body=body,
                sender=msg.get("sender"),
                url=deep_link,
                ts_source=ts,
                ts_due=None,
                raw=None,
            )
            items.append(item)
            present.add(item.dedup_key)
        return items, None, present

    def _hash(self, sender, text):
        h = hashlib.md5()
        h.update((sender or "").encode("utf-8"))
        h.update(b"\x00")
        h.update((text or "").encode("utf-8"))
        return h.hexdigest()[:8]

    # Maps the /api/feed response to NextUp items. Field names per the chat service's read API.
    # Pure (no I/O) -> testable in isolation.
    def _to_items(self, ctx, data, since, base_url):
        items = []
        for msg in data.get("items", []):
            # is_room distinguishes a group room from 1:1; external_id is the stable ID.
            is_room = bool(msg.get("is_room"))
            rel_url = msg.get("url") or ""
            # url is relative (/c/<JID>) -> make it absolute for the deep link.
            url = base_url + rel_url if rel_url.startswith("/") else (rel_url or None)
            items.append(Item(
                feed_id=ctx.feed_id,
                user_id=ctx.user_id,
                source_type="groupchat" if is_room else "chat",
                external_id=str(msg["external_id"]),
                title=msg.get("title"),
                body=msg.get("body"),
                sender=msg.get("sender"),
                url=url,
                ts_source=msg.get("ts_source"),
                ts_due=None,
                raw=None,
            ))
        next_since = data.get("next_since", since)
        return items, next_since
