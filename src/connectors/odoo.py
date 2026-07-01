# odoo.py — Read-only Odoo connectors (XML-RPC) for assigned tickets and tasks.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Read-only Odoo connectors (XML-RPC) for helpdesk tickets assigned to me
#   (helpdesk.ticket) and project tasks (project.task).
# Flow:
# - validate_config(): authenticates against Odoo (common.authenticate -> uid).
# - poll(): reads the open records assigned to the configured user since
#   `since` (write_date) and maps them to items. date_deadline -> ts_due (drives decay).
# Operations and maintenance notes:
# - Read-only: only authenticate/fields_get/search_read. No write.
# - Auth via access_token (API key) or password; both passed as the password to XML-RPC.
# - Model/field differences (user_ids vs user_id, stage close field) are detected via
#   fields_get. xmlrpc is blocking -> calls via asyncio.to_thread.

import asyncio
import calendar
import datetime
import html
import logging
import re
import ssl
import xmlrpc.client

from ..models import Item
from .base import Connector

logger = logging.getLogger(__name__)

_MAX_PER_POLL = 100
_TAG_RE = re.compile(r"<[^>]+>")


# Converts an Odoo datetime/date string (UTC) into Unix seconds.
def odoo_dt_to_ts(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return float(calendar.timegm(datetime.datetime.strptime(value, fmt).timetuple()))
        except ValueError:
            continue
    return None


# For a many2one value ([id, "Name"] or False), returns the name, otherwise None.
def m2o_name(value):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return value[1]
    return None


# Strips HTML from descriptions and shortens for the snippet.
def strip_html(value):
    if not value:
        return None
    text = html.unescape(_TAG_RE.sub(" ", value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:500] or None


# Lean, synchronous XML-RPC client (blocking; called in a thread).
class OdooClient:
    def __init__(self, url, database, username, secret, tls_verify=True):
        self.url = url.rstrip("/")
        self.database = database
        self.username = username
        self.secret = secret
        context = ssl.create_default_context()
        if not tls_verify:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self._common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", context=context)
        self._models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", context=context)
        self.uid = None

    def authenticate(self):
        self.uid = self._common.authenticate(self.database, self.username, self.secret, {})
        if not self.uid:
            raise PermissionError("Odoo authentication failed")
        return self.uid

    def execute(self, model, method, *args, **kw):
        return self._models.execute_kw(self.database, self.uid, self.secret, model, method, list(args), kw)

    def field_names(self, model):
        return set(self.execute(model, "fields_get", [], {"attributes": ["type"]}).keys())


class _OdooBase(Connector):
    model = ""
    source_type = ""

    def _client(self, config):
        return OdooClient(
            url=config["url"],
            database=config["database"],
            username=config["username"],
            secret=config.get("access_token") or config.get("password", ""),
            tls_verify=bool(config.get("tls_verify", True)),
        )

    async def validate_config(self, config):
        for key in ("url", "database", "username"):
            if not config.get(key):
                return False, f"{key} is required"
        if not (config.get("access_token") or config.get("password")):
            return False, "access_token or password is required"
        try:
            await asyncio.to_thread(self._validate_sync, config)
            return True, "ok"
        except PermissionError:
            return False, "Login rejected - check login (usually email), database and API key"
        except Exception as exc:
            return False, f"Connection failed: {type(exc).__name__}"

    def _validate_sync(self, config):
        self._client(config).authenticate()

    # Odoo feeds return "assigned to me" -> no selectable sub-objects.
    async def discover(self, config):
        return []

    async def poll(self, ctx, config, since, known_keys=None):
        items, present = await asyncio.to_thread(self._poll_sync, ctx, config)
        # present_keys = current "assigned to me/open" set -> the daemon removes
        # items for tickets/tasks that are no longer assigned or are closed.
        return items, None, present

    # Reads the full current set of assigned, open records (for reconciliation).
    def _poll_sync(self, ctx, config):
        client = self._client(config)
        client.authenticate()
        fields_available = client.field_names(self.model)
        # since=None -> no write_date restriction, i.e. the full current state.
        domain = self._domain(client, config, None, fields_available)
        fields = [f for f in self._read_fields() if f in fields_available]
        # Options as keyword arguments (fields/limit/order) - not positional, otherwise
        # Odoo interprets the dict as a field list ("Invalid field 'fields'").
        records = client.execute(
            self.model, "search_read", domain,
            fields=fields,
            limit=int(config.get("max_per_poll", _MAX_PER_POLL)),
            order="write_date desc",
        )
        base_url = client.url
        items = []
        present = set()
        for rec in records:
            item = self._record_to_item(ctx, rec, base_url)
            if item:
                items.append(item)
                present.add(item.dedup_key)
        return items, present

    def _read_fields(self):
        raise NotImplementedError

    def _domain(self, client, config, since, fields_available):
        raise NotImplementedError

    def _record_to_item(self, ctx, rec, base_url):
        raise NotImplementedError

    # Shared deep link into the Odoo web interface.
    def _record_url(self, base_url, rec_id):
        return f"{base_url}/web#id={rec_id}&model={self.model}&view_type=form"


class OdooHelpdeskConnector(_OdooBase):
    connector_type = "odoo_helpdesk"
    model = "helpdesk.ticket"
    source_type = "helpdesk"

    def _read_fields(self):
        return ["id", "name", "description", "stage_id", "partner_id", "user_id",
                "team_id", "priority", "create_date", "write_date", "date_deadline"]

    def _domain(self, client, config, since, fields_available):
        domain = [("user_id", "=", client.uid)]
        if config.get("open_only", True):
            closed = self._closed_stage_ids(client, "helpdesk.stage", fields_available)
            if closed:
                domain.append(("stage_id", "not in", closed))
        if since:
            domain.append(("write_date", ">", _odoo_dt(since)))
        return domain

    def _closed_stage_ids(self, client, stage_model, fields_available):
        # Detect the stage's close field (Odoo versions differ).
        stage_fields = client.field_names(stage_model)
        for candidate in ("fold", "is_close", "closed"):
            if candidate in stage_fields:
                try:
                    return client.execute(stage_model, "search", [(candidate, "=", True)])
                except Exception:
                    return []
        return []

    def _record_to_item(self, ctx, rec, base_url):
        ts = odoo_dt_to_ts(rec.get("write_date"))
        body_bits = []
        stage = m2o_name(rec.get("stage_id"))
        if stage:
            body_bits.append("Stage: " + stage)
        desc = strip_html(rec.get("description"))
        if desc:
            body_bits.append(desc)
        return Item(
            feed_id=ctx.feed_id, user_id=ctx.user_id, source_type=self.source_type,
            external_id=str(rec["id"]),
            title=rec.get("name") or "(no subject)",
            body=("\n".join(body_bits))[:500] or None,
            sender=m2o_name(rec.get("partner_id")),
            url=self._record_url(base_url, rec["id"]),
            ts_source=ts,
            ts_due=odoo_dt_to_ts(rec.get("date_deadline")),
            raw=None,
        )


class OdooProjectConnector(_OdooBase):
    connector_type = "odoo_project"
    model = "project.task"
    source_type = "project_task"

    def _read_fields(self):
        return ["id", "name", "description", "stage_id", "project_id", "user_ids", "user_id",
                "priority", "create_date", "write_date", "date_deadline"]

    def _domain(self, client, config, since, fields_available):
        # The assignee field depends on the Odoo version (user_ids many2many vs user_id).
        if "user_ids" in fields_available:
            domain = [("user_ids", "in", [client.uid])]
        elif "user_id" in fields_available:
            domain = [("user_id", "=", client.uid)]
        else:
            raise RuntimeError("project.task has neither user_ids nor user_id")
        if config.get("open_only", True):
            closed = self._closed_stage_ids(client, "project.task.type", fields_available)
            if closed:
                domain.append(("stage_id", "not in", closed))
        if since:
            domain.append(("write_date", ">", _odoo_dt(since)))
        return domain

    def _closed_stage_ids(self, client, stage_model, fields_available):
        stage_fields = client.field_names(stage_model)
        for candidate in ("fold", "is_closed", "closed"):
            if candidate in stage_fields:
                try:
                    return client.execute(stage_model, "search", [(candidate, "=", True)])
                except Exception:
                    return []
        return []

    def _record_to_item(self, ctx, rec, base_url):
        ts = odoo_dt_to_ts(rec.get("write_date"))
        body_bits = []
        project = m2o_name(rec.get("project_id"))
        if project:
            body_bits.append("Project: " + project)
        desc = strip_html(rec.get("description"))
        if desc:
            body_bits.append(desc)
        return Item(
            feed_id=ctx.feed_id, user_id=ctx.user_id, source_type=self.source_type,
            external_id=str(rec["id"]),
            title=rec.get("name") or "(no title)",
            body=("\n".join(body_bits))[:500] or None,
            sender=project,
            url=self._record_url(base_url, rec["id"]),
            ts_source=ts,
            ts_due=odoo_dt_to_ts(rec.get("date_deadline")),
            raw=None,
        )


# Formats a Unix timestamp as an Odoo UTC datetime for domain filters.
def _odoo_dt(ts):
    return datetime.datetime.utcfromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
