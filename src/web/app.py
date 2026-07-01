# app.py — FastAPI web UI: login, dashboard, item actions, feed management
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - FastAPI web UI: login, dashboard with an importance-ranked item list
#   (global + filterable by group), item actions (seen/snooze/done) and
#   management of feed groups and feeds.
# Flow:
# - A signed session cookie holds the user_id. Each request opens its own
#   SQLite connection (WAL, shared with the daemon).
# Operations and maintenance notes:
# - Phase 1 is read-only towards source systems; status lives only in NextUp.
# - Feed credentials are stored Fernet-encrypted; never render/log secrets.
# - Run behind nginx/traefik; serve the session cookie over HTTPS only (https_only).

import logging
import os
import time
from typing import List

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import db, store
from ..config import cfg_get, load_config
from ..connectors.registry import available_types, get_connector

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))
# Unix timestamp -> readable local time (for the debug log).
templates.env.filters["localtime"] = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"


# Unix timestamp -> relative wording ("12s ago" / "in 3min"); for the status page.
def _ago(t):
    if not t:
        return "-"
    d = time.time() - t
    future = d < 0
    d = abs(d)
    if d < 60:
        s = f"{int(d)}s"
    elif d < 3600:
        s = f"{int(d // 60)}min"
    elif d < 86400:
        s = f"{int(d // 3600)}h"
    else:
        s = f"{int(d // 86400)}d"
    return ("in " + s) if future else (s + " ago")


templates.env.filters["ago"] = _ago

# Unix timestamp -> compact date/time (e.g. "26.06.2026 10:56").
templates.env.filters["dt"] = lambda t: time.strftime("%d.%m.%Y %H:%M", time.localtime(t)) if t else "-"


def create_app(config_path=None):
    cfg = load_config(config_path or os.environ.get("NEXTUP_CONFIG", "config.yaml"))
    app = FastAPI(title="NextUp")
    app.state.cfg = cfg
    app.state.db_path = cfg_get(cfg, "database.path", "nextup.db")
    app.state.fernet_key = cfg_get(cfg, "security.fernet_key")

    # Signed session cookies. Set https_only once running behind TLS.
    app.add_middleware(
        SessionMiddleware,
        secret_key=cfg_get(cfg, "security.session_secret", "change-me"),
        https_only=bool(cfg_get(cfg, "web.session_https_only", False)),
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")
    _register_routes(app)
    return app


# Opens a request-local DB connection (WAL allows concurrent daemon access).
def _open(app):
    return db.connect(app.state.db_path)


def _current_user(request, conn):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    return conn.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()


def _register_routes(app):

    # PWA: web app manifest (public, no login).
    @app.get("/manifest.webmanifest")
    def manifest():
        return JSONResponse({
            "name": "NextUp", "short_name": "NextUp", "start_url": "/", "scope": "/",
            "display": "standalone", "orientation": "portrait-primary",
            "background_color": "#0d1117", "theme_color": "#0d1117",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        }, media_type="application/manifest+json")

    # PWA: serve the service worker at the root (scope "/"), public.
    @app.get("/sw.js")
    def service_worker():
        return FileResponse(
            os.path.join(_HERE, "static", "sw.js"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return templates.TemplateResponse("login.html", {"request": request, "error": None})

    @app.post("/login")
    def login(request: Request, login: str = Form(...), password: str = Form(...)):
        conn = _open(app)
        try:
            user = store.get_user_by_login(conn, login)
            if not user or not db.verify_password(password, user["pw_hash"]):
                return templates.TemplateResponse(
                    "login.html", {"request": request, "error": "Login failed."},
                    status_code=401,
                )
            request.session["user_id"] = user["id"]
            return RedirectResponse("/", status_code=303)
        finally:
            conn.close()

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, group: int = None):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            now = time.time()
            groups = store.list_groups(conn, user["id"])
            ranking = store.get_ranking(conn, user["id"], now, group_id=group)
            # Compact live status for the filter row.
            st = store.get_status(conn, user["id"])
            t = st["totals"]
            dash = {
                "alive": bool(st["last_event"] and (now - st["last_event"]) < 5400),
                "scored": t["scored"], "queue": t["open_unscored"], "total": t["items"],
            }
            return templates.TemplateResponse("dashboard.html", {
                "request": request, "user": user, "groups": groups,
                "items": ranking, "active_group": group, "dash": dash,
            })
        finally:
            conn.close()

    @app.post("/items/{item_id}/action")
    def item_action(request: Request, item_id: int, action: str = Form(...), minutes: int = Form(0)):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            # Tenant check: the item must belong to the logged-in user.
            owned = conn.execute(
                "SELECT id FROM items WHERE id = ? AND user_id = ?", (item_id, user["id"])
            ).fetchone()
            if owned:
                now = time.time()
                if action == "seen":
                    store.set_state(conn, item_id, now, seen=True)
                elif action == "done":
                    store.set_state(conn, item_id, now, done=True)
                elif action == "snooze":
                    store.set_state(conn, item_id, now, snoozed_until=now + max(1, minutes) * 60)
            return RedirectResponse(request.headers.get("referer", "/"), status_code=303)
        finally:
            conn.close()

    @app.get("/feeds", response_class=HTMLResponse)
    def feeds_page(request: Request, msg: str = None, error: str = None):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            groups = store.list_groups(conn, user["id"])
            feeds_by_group = {}
            for g in groups:
                feeds_by_group[g["id"]] = conn.execute(
                    "SELECT * FROM feeds WHERE group_id = ? ORDER BY id", (g["id"],)
                ).fetchall()
            return templates.TemplateResponse("feeds.html", {
                "request": request, "user": user, "groups": groups,
                "feeds_by_group": feeds_by_group, "connector_types": available_types(),
                "msg": msg, "error": error,
            })
        finally:
            conn.close()

    @app.post("/groups")
    def create_group(request: Request, name: str = Form(...), priority: int = Form(3),
                      profile_text: str = Form("")):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            store.create_group(conn, user["id"], name.strip(), time.time(),
                               priority=_clamp_prio(priority), profile_text=profile_text or None)
            return RedirectResponse("/feeds?msg=Group+created", status_code=303)
        except Exception as exc:
            return RedirectResponse(f"/feeds?error={type(exc).__name__}", status_code=303)
        finally:
            conn.close()

    # Chat step 1: verify credentials and offer rooms/people for selection.
    @app.post("/feeds/chat/discover", response_class=HTMLResponse)
    async def chat_discover(request: Request, group_id: int = Form(...),
                            base_url: str = Form(...), token: str = Form(...)):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)
            base = {"base_url": base_url.strip(), "token": token.strip()}
            try:
                rooms = await get_connector("chat").discover(base)
            except Exception as exc:
                return RedirectResponse(f"/feeds?error=Chat:+{type(exc).__name__}", status_code=303)
            return templates.TemplateResponse("feeds_chat_rooms.html", {
                "request": request, "user": user, "rooms": rooms,
                "form": {"group_id": group_id, **base},
            })
        finally:
            conn.close()

    # Chat step 2: create a feed for each selected room/person.
    @app.post("/feeds/chat/create")
    async def chat_create(request: Request):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            form = await request.form()
            group_id = int(form.get("group_id"))
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)
            base_url = (form.get("base_url") or "").strip()
            token = (form.get("token") or "").strip()
            count = int(form.get("count") or 0)
            created = 0
            now = time.time()
            for i in range(count):
                if form.get(f"include_{i}") != "on":
                    continue
                partner = form.get(f"partner_{i}")
                if not partner:
                    continue
                cfg = {
                    "base_url": base_url, "token": token, "partner": partner,
                    "is_room": form.get(f"room_{i}") == "1",
                    "max_age_hours": int(form.get(f"exp_{i}") or 24),
                    "include_outgoing": False,
                }
                enc = db.encrypt_config(app.state.fernet_key, cfg)
                store.create_feed(conn, group_id, "chat", (form.get(f"label_{i}") or partner)[:120],
                                  enc, now, priority=_clamp_prio(form.get(f"prio_{i}", 3)),
                                  llm_scoring=(form.get(f"llm_{i}") == "on"))
                created += 1
            # Nothing checked -> show the selection page again with a hint (don't lose the selection).
            if created == 0:
                try:
                    rooms = await get_connector("chat").discover({"base_url": base_url, "token": token})
                except Exception:
                    return RedirectResponse("/feeds?error=No+selection+made", status_code=303)
                return templates.TemplateResponse("feeds_chat_rooms.html", {
                    "request": request, "user": user, "rooms": rooms,
                    "form": {"group_id": group_id, "base_url": base_url, "token": token},
                    "error": "Please check at least one room/person (column 'Follow').",
                })
            return RedirectResponse(f"/feeds?msg={created}+chat+feed(s)+created", status_code=303)
        finally:
            conn.close()

    # IMAP step 1: verify credentials and offer folders for selection.
    @app.post("/feeds/imap/discover", response_class=HTMLResponse)
    async def imap_discover(request: Request, group_id: int = Form(...), name: str = Form(...),
                            priority: int = Form(3), host: str = Form(...), port: int = Form(993),
                            username: str = Form(...), password: str = Form(...),
                            ssl: str = Form("on"), tls_verify: str = Form("on"),
                            poll_interval: int = Form(0)):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)

            base = {
                "host": host.strip(), "port": int(port), "username": username.strip(),
                "password": password, "ssl": (ssl == "on"), "tls_verify": (tls_verify == "on"),
            }
            connector = get_connector("imap")
            try:
                folders = await connector.discover(base)
            except Exception as exc:
                return RedirectResponse(f"/feeds?error=IMAP:+{type(exc).__name__}", status_code=303)
            # Pass the credentials along as hidden fields in step 2 (run over HTTPS only).
            return templates.TemplateResponse("feeds_imap_folders.html", {
                "request": request, "user": user, "folders": folders,
                "form": {"group_id": group_id, "name": name, "priority": priority,
                         "poll_interval": poll_interval, **base},
            })
        finally:
            conn.close()

    # IMAP step 2: save the selected folders (create the feed).
    @app.post("/feeds/imap/create")
    async def imap_create(request: Request, group_id: int = Form(...), name: str = Form(...),
                          priority: int = Form(3), host: str = Form(...), port: int = Form(993),
                          username: str = Form(...), password: str = Form(...),
                          ssl: str = Form("on"), tls_verify: str = Form("on"),
                          poll_interval: int = Form(0), folders: List[str] = Form(default=[])):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)
            if not folders:
                return RedirectResponse("/feeds?error=No+folders+selected", status_code=303)

            feed_cfg = {
                "host": host.strip(), "port": int(port), "username": username.strip(),
                "password": password, "ssl": (ssl == "on"), "tls_verify": (tls_verify == "on"),
                "folders": folders,
            }
            ok, detail = await get_connector("imap").validate_config(feed_cfg)
            if not ok:
                return RedirectResponse(f"/feeds?error=Validation:+{detail}", status_code=303)
            enc = db.encrypt_config(app.state.fernet_key, feed_cfg)
            store.create_feed(conn, group_id, "imap", name.strip(), enc, time.time(),
                              priority=_clamp_prio(priority), poll_interval=(poll_interval or None))
            return RedirectResponse("/feeds?msg=Mail+feed+created", status_code=303)
        finally:
            conn.close()

    # CalDAV step 1: verify credentials and offer calendars for selection.
    @app.post("/feeds/caldav/discover", response_class=HTMLResponse)
    async def caldav_discover(request: Request, group_id: int = Form(...), name: str = Form(...),
                              priority: int = Form(3), url: str = Form(...),
                              username: str = Form(...), password: str = Form(...),
                              tls_verify: str = Form("on"), window_days: int = Form(14),
                              poll_interval: int = Form(0)):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)

            base = {"url": url.strip(), "username": username.strip(), "password": password,
                    "tls_verify": (tls_verify == "on")}
            try:
                calendars = await get_connector("caldav").discover(base)
            except Exception as exc:
                return RedirectResponse(f"/feeds?error=CalDAV:+{type(exc).__name__}", status_code=303)
            return templates.TemplateResponse("feeds_caldav_calendars.html", {
                "request": request, "user": user, "calendars": calendars,
                "form": {"group_id": group_id, "name": name, "priority": priority,
                         "poll_interval": poll_interval, "window_days": window_days, **base},
            })
        finally:
            conn.close()

    # CalDAV step 2: save the selected calendars (create the feed).
    @app.post("/feeds/caldav/create")
    async def caldav_create(request: Request, group_id: int = Form(...), name: str = Form(...),
                            priority: int = Form(3), url: str = Form(...),
                            username: str = Form(...), password: str = Form(...),
                            tls_verify: str = Form("on"), window_days: int = Form(14),
                            poll_interval: int = Form(0), calendars: List[str] = Form(default=[])):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)
            if not calendars:
                return RedirectResponse("/feeds?error=No+calendar+selected", status_code=303)

            feed_cfg = {"url": url.strip(), "username": username.strip(), "password": password,
                        "tls_verify": (tls_verify == "on"), "calendars": calendars,
                        "window_days": int(window_days)}
            ok, detail = await get_connector("caldav").validate_config(feed_cfg)
            if not ok:
                return RedirectResponse(f"/feeds?error=Validation:+{detail}", status_code=303)
            enc = db.encrypt_config(app.state.fernet_key, feed_cfg)
            store.create_feed(conn, group_id, "caldav", name.strip(), enc, time.time(),
                              priority=_clamp_prio(priority), poll_interval=(poll_interval or None))
            return RedirectResponse("/feeds?msg=Calendar+feed+created", status_code=303)
        finally:
            conn.close()

    # Odoo feed (single step): help desk tickets or project tasks assigned to me.
    @app.post("/feeds/odoo")
    async def create_odoo_feed(request: Request, group_id: int = Form(...),
                               connector_type: str = Form(...), name: str = Form(...),
                               priority: int = Form(3), url: str = Form(...),
                               database: str = Form(...), username: str = Form(...),
                               access_token: str = Form(...), tls_verify: str = Form("on"),
                               open_only: str = Form("on"), poll_interval: int = Form(0)):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            if connector_type not in ("odoo_helpdesk", "odoo_project"):
                return RedirectResponse("/feeds?error=Invalid+Odoo+type", status_code=303)
            grp = conn.execute(
                "SELECT id FROM feed_groups WHERE id = ? AND user_id = ?", (group_id, user["id"])
            ).fetchone()
            if not grp:
                return RedirectResponse("/feeds?error=Unknown+group", status_code=303)

            feed_cfg = {"url": url.strip(), "database": database.strip(),
                        "username": username.strip(), "access_token": access_token.strip(),
                        "tls_verify": (tls_verify == "on"), "open_only": (open_only == "on")}
            ok, detail = await get_connector(connector_type).validate_config(feed_cfg)
            if not ok:
                return RedirectResponse(f"/feeds?error=Validation:+{detail}", status_code=303)
            enc = db.encrypt_config(app.state.fernet_key, feed_cfg)
            store.create_feed(conn, group_id, connector_type, name.strip(), enc, time.time(),
                              priority=_clamp_prio(priority), poll_interval=(poll_interval or None))
            return RedirectResponse("/feeds?msg=Odoo+feed+created", status_code=303)
        finally:
            conn.close()

    # Loads a feed owned by the logged-in user (otherwise None).
    def _owned_feed(conn, user_id, feed_id):
        return conn.execute(
            "SELECT f.* FROM feeds f JOIN feed_groups g ON g.id = f.group_id "
            "WHERE f.id = ? AND g.user_id = ?",
            (feed_id, user_id),
        ).fetchone()

    # Manual immediate sync of a feed (the daemon handles the request promptly).
    @app.post("/feeds/{feed_id}/sync")
    def sync_feed(request: Request, feed_id: int):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            if _owned_feed(conn, user["id"], feed_id):
                now = time.time()
                store.mark_feed_due(conn, feed_id, now)
                store.create_sync_request(conn, feed_id, now)
            return RedirectResponse("/status?msg=Sync+triggered", status_code=303)
        finally:
            conn.close()

    # Change general settings (name/priority/interval/active).
    @app.post("/feeds/{feed_id}/settings")
    def feed_settings(request: Request, feed_id: int, name: str = Form(...), priority: int = Form(3),
                      poll_interval: int = Form(0), enabled: str = Form("off"),
                      llm_scoring: str = Form("off")):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            feed = _owned_feed(conn, user["id"], feed_id)
            if feed:
                new_prio = _clamp_prio(priority)
                new_llm = (llm_scoring == "on")
                conn.execute("UPDATE feeds SET name = ? WHERE id = ?", (name.strip(), feed_id))
                conn.commit()
                store.update_feed_settings(conn, feed_id, priority=new_prio,
                                           poll_interval=int(poll_interval), enabled=(enabled == "on"),
                                           llm_scoring=new_llm)
                # Priority and the LLM switch feed into the score -> re-score.
                if new_prio != feed["priority"] or bool(new_llm) != bool(feed["llm_scoring"]):
                    store.clear_scores_for_feed(conn, feed_id)
            return RedirectResponse(f"/feeds/{feed_id}/edit?msg=Settings+saved", status_code=303)
        finally:
            conn.close()

    # Change connector configuration (incl. IMAP folders / CalDAV calendars).
    # Empty password/token fields leave the stored value unchanged.
    @app.post("/feeds/{feed_id}/config")
    async def feed_config(request: Request, feed_id: int):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            feed = _owned_feed(conn, user["id"], feed_id)
            if not feed:
                return RedirectResponse("/feeds?error=Unknown+feed", status_code=303)
            stored = db.decrypt_config(app.state.fernet_key, feed["config_enc"])
            form = await request.form()
            ct = feed["connector_type"]
            cfg = _rebuild_feed_config(ct, form, stored)

            ok, detail = await get_connector(ct).validate_config(cfg)
            if not ok:
                return RedirectResponse(f"/feeds/{feed_id}/edit?error=Validation:+{detail}", status_code=303)
            enc = db.encrypt_config(app.state.fernet_key, cfg)
            conn.execute("UPDATE feeds SET config_enc = ? WHERE id = ?", (enc, feed_id))
            conn.commit()
            return RedirectResponse(f"/feeds/{feed_id}/edit?msg=Configuration+saved", status_code=303)
        finally:
            conn.close()

    @app.post("/feeds/{feed_id}/delete")
    def feed_delete(request: Request, feed_id: int):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            if _owned_feed(conn, user["id"], feed_id):
                store.delete_feed(conn, feed_id)
            return RedirectResponse("/feeds?msg=Feed+deleted", status_code=303)
        finally:
            conn.close()

    # Feed edit page. For IMAP/CalDAV the available folders/calendars are
    # (best-effort) freshly loaded so the selection can be adjusted.
    @app.get("/feeds/{feed_id}/edit", response_class=HTMLResponse)
    async def feed_edit(request: Request, feed_id: int, msg: str = None, error: str = None):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            feed = _owned_feed(conn, user["id"], feed_id)
            if not feed:
                return RedirectResponse("/feeds?error=Unknown+feed", status_code=303)
            cfg = db.decrypt_config(app.state.fernet_key, feed["config_enc"])
            selectable, discover_error = None, None
            if feed["connector_type"] in ("imap", "caldav"):
                try:
                    selectable = await get_connector(feed["connector_type"]).discover(cfg)
                except Exception as exc:
                    discover_error = type(exc).__name__
            selected = set(cfg.get("folders") or cfg.get("calendars") or [])
            return templates.TemplateResponse("feed_edit.html", {
                "request": request, "user": user, "feed": feed, "cfg": cfg,
                "selectable": selectable, "selected": selected, "discover_error": discover_error,
                "msg": msg, "error": error,
            })
        finally:
            conn.close()

    # Live status counters as JSON (for partial updates of the status page without reload).
    @app.get("/api/status")
    def api_status(request: Request):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return JSONResponse({"error": "auth"}, status_code=401)
            st = store.get_status(conn, user["id"])
            t = st["totals"]
            now = time.time()
            processed = t["scored"] + t["open_unscored"]
            pct = (100 * t["scored"] // processed) if processed else 100
            return JSONResponse({
                "alive": bool(st["last_event"] and now - st["last_event"] < 5400),
                "scored": t["scored"], "queue": t["open_unscored"], "done": t["done"],
                "total": t["items"], "pending": t["pending_sync"], "pct": pct,
                "last_event_ago": _ago(st["last_event"]),
            })
        finally:
            conn.close()

    # Status + log (debug) on one page. dbg filters the log by kind.
    @app.get("/status", response_class=HTMLResponse)
    def status_page(request: Request, dbg: str = None, msg: str = None):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            status = store.get_status(conn, user["id"])
            events = store.get_debug_events(conn, user["id"], limit=120, kind=dbg)
            return templates.TemplateResponse("status.html", {
                "request": request, "user": user, "st": status, "events": events,
                "now": time.time(), "active_dbg": dbg, "msg": msg,
            })
        finally:
            conn.close()

    @app.post("/profile")
    def update_profile(request: Request, profile_text: str = Form("")):
        conn = _open(app)
        try:
            user = _current_user(request, conn)
            if not user:
                return RedirectResponse("/login", status_code=303)
            conn.execute("UPDATE users SET profile_text = ? WHERE id = ?",
                         (profile_text or None, user["id"]))
            conn.commit()
            # The profile feeds into every scoring -> re-score open items.
            store.clear_scores_for_user(conn, user["id"])
            return RedirectResponse("/feeds?msg=Profile+saved+(items+will+be+re-scored)", status_code=303)
        finally:
            conn.close()


def _clamp_prio(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 3
    return 1 if value < 1 else 5 if value > 5 else value


# Rebuilds the connector configuration from the edit form.
# Empty secret fields (password/token) keep the stored value.
def _rebuild_feed_config(connector_type, form, stored):
    def keep(field, key):
        value = (form.get(field) or "").strip()
        return value if value else stored.get(key, "")

    def checked(field):
        return form.get(field) == "on"

    if connector_type == "chat":
        cfg = {"base_url": (form.get("base_url") or "").strip(), "token": keep("token", "token")}
        # Room/person feeds keep partner/is_room; max_age_hours is editable.
        if stored.get("partner"):
            cfg["partner"] = stored.get("partner")
            cfg["is_room"] = stored.get("is_room", False)
            cfg["max_age_hours"] = int(form.get("max_age_hours") or stored.get("max_age_hours") or 24)
            cfg["include_outgoing"] = stored.get("include_outgoing", False)
        return cfg
    if connector_type == "imap":
        return {
            "host": (form.get("host") or "").strip(),
            "port": int(form.get("port") or 993),
            "username": (form.get("username") or "").strip(),
            "password": keep("password", "password"),
            "ssl": checked("ssl"),
            "tls_verify": checked("tls_verify"),
            "folders": [f for f in form.getlist("folders")],
            "window_days": int(form.get("window_days") or stored.get("window_days") or 30),
        }
    if connector_type == "caldav":
        return {
            "url": (form.get("url") or "").strip(),
            "username": (form.get("username") or "").strip(),
            "password": keep("password", "password"),
            "tls_verify": checked("tls_verify"),
            "calendars": [c for c in form.getlist("calendars")],
            "window_days": int(form.get("window_days") or 14),
        }
    if connector_type in ("odoo_helpdesk", "odoo_project"):
        return {
            "url": (form.get("url") or "").strip(),
            "database": (form.get("database") or "").strip(),
            "username": (form.get("username") or "").strip(),
            "access_token": keep("access_token", "access_token"),
            "tls_verify": checked("tls_verify"),
            "open_only": checked("open_only"),
        }
    raise ValueError("Unknown connector type")
