# imap.py — Read-only IMAP connector reading new mail from selected folders.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Read-only IMAP connector: reads new mail from the folders the user selected.
# Flow:
# - discover(): lists the mailbox folders for selection in the UI.
# - validate_config(): checks connection/login.
# - poll(since): fetches mail per selected folder since `since` and maps it to items.
# Operations and maintenance notes:
# - STRICTLY READ-ONLY: folders are opened with EXAMINE (readonly), contents fetched
#   with BODY.PEEK[] -> NO \Seen flag is set and nothing is modified.
# - imaplib is blocking; all network steps run via asyncio.to_thread.
# - TLS verification is the default (IMAP4_SSL). Never log the password.

import asyncio
import base64
import calendar
import email
import email.policy
import email.utils
import imaplib
import logging
import re
import ssl
import time

from ..models import Item
from .base import Connector

logger = logging.getLogger(__name__)

_DEFAULT_MAX_PER_POLL = 50
_DEFAULT_WINDOW_DAYS = 30
# Parses a LIST response line: (flags) "delim" name.
_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.*)$')


# Decodes modified UTF-7 (IMAP folder names) for display.
def decode_mutf7(name):
    res = []
    i = 0
    while i < len(name):
        ch = name[i]
        if ch == "&":
            end = name.find("-", i + 1)
            if end == -1:
                end = len(name)
            chunk = name[i + 1:end]
            if chunk == "":
                res.append("&")
            else:
                b64 = chunk.replace(",", "/")
                b64 += "=" * (-len(b64) % 4)
                try:
                    res.append(base64.b64decode(b64).decode("utf-16-be"))
                except Exception:
                    res.append(name[i:end + 1])
            i = end + 1
        else:
            res.append(ch)
            i += 1
    return "".join(res)


class ImapConnector(Connector):
    connector_type = "imap"

    # --- Connection (blocking, runs in a thread) ------------------------------

    def _connect(self, config):
        host = config["host"]
        port = int(config.get("port", 993))
        if config.get("ssl", True):
            context = ssl.create_default_context()
            # Disable verification only on explicit request (e.g. self-signed).
            if not config.get("tls_verify", True):
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=context)
        else:
            conn = imaplib.IMAP4(host, port)
        conn.login(config["username"], config["password"])
        return conn

    # --- discover -------------------------------------------------------------

    async def discover(self, config):
        return await asyncio.to_thread(self._discover_sync, config)

    def _discover_sync(self, config):
        conn = self._connect(config)
        try:
            typ, data = conn.list()
            if typ != "OK":
                return []
            folders = []
            for line in data or []:
                if not isinstance(line, (bytes, bytearray)):
                    continue
                match = _LIST_RE.match(line)
                if not match:
                    continue
                # Skip non-selectable containers.
                if b"\\Noselect" in match.group("flags"):
                    continue
                raw = match.group("name").strip()
                if raw.startswith(b'"') and raw.endswith(b'"'):
                    raw = raw[1:-1]
                name = raw.decode("ascii", "replace")
                folders.append({"id": name, "label": decode_mutf7(name)})
            return folders
        finally:
            self._safe_logout(conn)

    # --- validate -------------------------------------------------------------

    async def validate_config(self, config):
        for key in ("host", "username", "password"):
            if not config.get(key):
                return False, f"{key} is required"
        try:
            await asyncio.to_thread(self._validate_sync, config)
            return True, "ok"
        except Exception as exc:
            return False, f"Connection failed: {type(exc).__name__}"

    def _validate_sync(self, config):
        conn = self._connect(config)
        self._safe_logout(conn)

    # --- poll -----------------------------------------------------------------

    async def poll(self, ctx, config, since, known_keys=None):
        return await asyncio.to_thread(self._poll_sync, ctx, config, known_keys or set())

    # Returns (new items, None, present_keys). present_keys = dedup_keys of all mail currently
    # in the watched folders (within the time window) -> if a mail disappears from the folder
    # (handled/moved/deleted), the daemon removes it from NextUp.
    # Only mail not yet known is loaded in full text (known_keys).
    def _poll_sync(self, ctx, config, known_keys):
        items = []
        present = set()
        failed = False
        window_days = int(config.get("window_days", _DEFAULT_WINDOW_DAYS))
        max_new = int(config.get("max_per_poll", _DEFAULT_MAX_PER_POLL))
        conn = self._connect(config)
        try:
            for folder in config.get("folders", []):
                try:
                    self._poll_folder(conn, ctx, folder, window_days, max_new, known_keys, items, present)
                except Exception:
                    # A broken folder must not break the others AND must not cause
                    # an erroneous deletion -> disable reconciliation this round.
                    logger.warning("IMAP folder could not be read (skipped)")
                    failed = True
                    continue
        finally:
            self._safe_logout(conn)
        # On partial failures, return no present set (no reconciliation -> no deletion).
        return items, None, (None if failed else present)

    def _poll_folder(self, conn, ctx, folder, window_days, max_new, known_keys, items, present):
        # readonly=True -> EXAMINE: does not change the folder state.
        typ, _ = conn.select(self._mailbox_arg(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError("EXAMINE failed")
        uidvalidity = self._uidvalidity(conn)
        # Time window: only consider mail from the last window_days.
        typ, data = conn.uid("SEARCH", None, "SINCE", self._since_date(time.time() - window_days * 86400))
        if typ != "OK":
            raise RuntimeError("SEARCH failed")
        uids = data[0].split() if data and data[0] else []
        new = []
        for raw in uids:
            uid = raw.decode("ascii", "replace")
            external_id = f"{folder}:{uidvalidity}:{uid}"
            key = f"{ctx.feed_id}:mail:{external_id}"
            present.add(key)
            if key not in known_keys:
                new.append((raw, external_id))
        # Load only new mail, newest first, capped at max_new.
        for raw, external_id in new[-max_new:]:
            # BODY.PEEK[] fetches the content WITHOUT setting \Seen; INTERNALDATE for the timestamp.
            typ, fetched = conn.uid("FETCH", raw, "(INTERNALDATE BODY.PEEK[])")
            if typ != "OK":
                continue
            for part in fetched:
                if not isinstance(part, tuple) or len(part) < 2:
                    continue
                ts = self._internaldate(part[0])
                item = self._message_to_item(ctx, external_id, part[1], ts)
                if item:
                    items.append(item)

    def _uidvalidity(self, conn):
        # UIDVALIDITY from the untagged response of EXAMINE/SELECT.
        try:
            typ, data = conn.response("UIDVALIDITY")
            if data and data[0]:
                return int(data[0])
        except Exception:
            pass
        return 0

    # Maps a raw mail to an item (external_id = folder:UIDVALIDITY:UID).
    # Pure (no I/O) -> testable in isolation.
    def _message_to_item(self, ctx, external_id, raw_bytes, ts_source):
        if not raw_bytes:
            return None
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        subject = self._header_text(msg, "subject")
        from_name, from_addr = email.utils.parseaddr(self._header_text(msg, "from") or "")
        sender = from_name or from_addr or None
        return Item(
            feed_id=ctx.feed_id,
            user_id=ctx.user_id,
            source_type="mail",
            external_id=external_id,
            title=subject or "(no subject)",
            body=self._snippet(msg),
            sender=sender,
            url=None,
            ts_source=ts_source,
            ts_due=None,
            raw=None,
        )

    # --- Helpers --------------------------------------------------------------

    def _header_text(self, msg, name):
        value = msg.get(name)
        return str(value) if value is not None else None

    def _snippet(self, msg):
        try:
            body = msg.get_body(preferencelist=("plain",))
        except Exception:
            body = None
        if body is None:
            return None
        try:
            text = body.get_content()
        except Exception:
            payload = body.get_payload(decode=True) or b""
            text = payload.decode(body.get_content_charset() or "utf-8", "replace")
        return text.strip()[:500] or None

    def _mailbox_arg(self, folder):
        # Quote folder names with special characters for SELECT/EXAMINE.
        if any(c in folder for c in ' "()'):
            return '"' + folder.replace('"', '\\"') + '"'
        return folder

    def _since_date(self, since):
        return time.strftime("%d-%b-%Y", time.gmtime(since))

    def _internaldate(self, meta):
        try:
            parsed = imaplib.Internaldate2tuple(meta)
            if parsed:
                return float(calendar.timegm(parsed))
        except Exception:
            pass
        return None

    def _safe_logout(self, conn):
        try:
            conn.logout()
        except Exception:
            pass
