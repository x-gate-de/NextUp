# caldav_conn.py — Read-only CalDAV connector reading upcoming events.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Read-only CalDAV connector (e.g. SoGo): reads upcoming events from the calendars the
#   user selected within a configurable time window.
# Flow:
# - discover(): lists the principal's calendars for selection in the UI.
# - validate_config(): checks connection/login.
# - poll(): fetches VEVENTs in the window [now; now+window_days] and maps them to items.
#   ts_due = event start -> drives the time decay (boost as the event approaches).
# Operations and maintenance notes:
# - Read-only: only calendar queries (REPORT) are executed.
# - caldav/requests are blocking -> all network steps via asyncio.to_thread.
# - Events are re-fetched per poll for the window; dedup_key (UID+start) keeps this
#   idempotent. Past events fall off via retention (ts_due + grace period).

import asyncio
import datetime
import logging
import time

import icalendar

from ..models import Item
from .base import Connector

logger = logging.getLogger(__name__)

_DEFAULT_WINDOW_DAYS = 14


class CalDavConnector(Connector):
    connector_type = "caldav"

    def _client(self, config):
        # Keep the import local so the module stays importable even without caldav installed
        # (e.g. for the pure mapping test).
        from caldav import DAVClient
        return DAVClient(
            url=config["url"],
            username=config["username"],
            password=config["password"],
            ssl_verify_cert=bool(config.get("tls_verify", True)),
        )

    # --- discover -------------------------------------------------------------

    async def discover(self, config):
        return await asyncio.to_thread(self._discover_sync, config)

    def _discover_sync(self, config):
        client = self._client(config)
        principal = client.principal()
        out = []
        for cal in principal.calendars():
            try:
                label = cal.get_display_name()
            except Exception:
                label = None
            out.append({"id": str(cal.url), "label": label or str(cal.url)})
        return out

    # --- validate -------------------------------------------------------------

    async def validate_config(self, config):
        for key in ("url", "username", "password"):
            if not config.get(key):
                return False, f"{key} is required"
        try:
            await asyncio.to_thread(self._validate_sync, config)
            return True, "ok"
        except Exception as exc:
            return False, f"Connection failed: {type(exc).__name__}"

    def _validate_sync(self, config):
        # Fetching the principal is enough as a connection/login test.
        self._client(config).principal()

    # --- poll -----------------------------------------------------------------

    async def poll(self, ctx, config, since, known_keys=None):
        items, cursor = await asyncio.to_thread(self._poll_sync, ctx, config, since)
        # Cleanup via event retention (ts_due) -> no reconciliation needed.
        return items, cursor, None

    def _poll_sync(self, ctx, config, since):
        import caldav
        client = self._client(config)
        now = time.time()
        start = datetime.datetime.now(datetime.timezone.utc)
        window = int(config.get("window_days", _DEFAULT_WINDOW_DAYS))
        end = start + datetime.timedelta(days=window)

        items = []
        for cal_url in config.get("calendars", []):
            try:
                cal = caldav.Calendar(client=client, url=cal_url)
                results = cal.search(start=start, end=end, event=True, expand=True)
            except Exception:
                # A calendar error must not break the others.
                logger.warning("CalDAV calendar could not be read (skipped)")
                continue
            for ev in results:
                for vevent in self._iter_vevents(ev):
                    item = self._event_to_item(ctx, vevent, now)
                    if item:
                        items.append(item)
        # No forward cursor: the window is re-queried per poll.
        return items, None

    def _iter_vevents(self, ev):
        try:
            cal = icalendar.Calendar.from_ical(ev.data)
        except Exception:
            return []
        return list(cal.walk("vevent"))

    # Maps a VEVENT to an item. Pure (no I/O) -> testable in isolation.
    def _event_to_item(self, ctx, vevent, now):
        dtstart = vevent.get("dtstart")
        if dtstart is None:
            return None
        ts = self._to_ts(dtstart.dt)
        if ts is None:
            return None
        uid = str(vevent.get("uid") or "")
        summary = str(vevent.get("summary") or "(no title)")
        location = str(vevent.get("location") or "").strip()
        description = str(vevent.get("description") or "").strip()
        organizer = vevent.get("organizer")
        sender = None
        if organizer is not None:
            sender = str(organizer)
            if sender.lower().startswith("mailto:"):
                sender = sender[7:]

        # Put the start into the dedup_key so individual occurrences of a series stay distinguishable.
        external_id = f"{uid}:{int(ts)}"
        body_parts = []
        if location:
            body_parts.append("Location: " + location)
        if description:
            body_parts.append(description)
        body = ("\n".join(body_parts))[:500] or None

        return Item(
            feed_id=ctx.feed_id,
            user_id=ctx.user_id,
            source_type="calendar",
            external_id=external_id,
            title=summary,
            body=body,
            sender=sender,
            url=None,
            ts_source=ts,
            ts_due=ts,
            raw=None,
        )

    # Converts a date/datetime (also all-day) into a Unix timestamp.
    def _to_ts(self, dt):
        if isinstance(dt, datetime.datetime):
            if dt.tzinfo is not None:
                return dt.timestamp()
            # Interpret naive time as local time.
            return time.mktime(dt.timetuple())
        if isinstance(dt, datetime.date):
            midnight = datetime.datetime(dt.year, dt.month, dt.day)
            return time.mktime(midnight.timetuple())
        return None
