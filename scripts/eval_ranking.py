# eval_ranking.py — Read-only eval harness comparing ranking strategies against the current top-N items.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Read-only eval harness that compares different ranking strategies against the
#   real current top-N items, without modifying the live DB.
# Strategies:
# - Baseline: the urgency/final_score order currently stored in the DB.
# - S1 (prompt calibration): re-score each item individually with a prompt that
#   enforces the full scale and distinct values in the 90-100 band.
# - S2 (comparative top-N): send all N items to the LLM together, relative ranking
#   with spread-out scores.
# Flow:
# - Load config, open the DB READ-ONLY, top-N via store.get_ranking, LLM calls, HTML.
# Operations and maintenance notes:
# - Usage: ./venv/bin/python -m scripts.eval_ranking --config config.yaml
#   [--top 12] [--login <login>] > eval.html
# - SELECTs on the DB only; LLM load = N single calls (S1) + 1 combined call (S2).

import argparse
import asyncio
import html
import json
import statistics
import sys
import time
from types import SimpleNamespace

from src import store
from src.config import cfg_get, load_config
from src.llm import LLMClient
import sqlite3


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def build_llm(cfg, temperature, timeout=None):
    if timeout is None:
        timeout = int(cfg_get(cfg, "llm.request_timeout", 60))
    return LLMClient(
        backend=cfg_get(cfg, "llm.backend", "ollama"),
        base_url=cfg_get(cfg, "llm.base_url", "http://127.0.0.1:11434"),
        model=cfg_get(cfg, "llm.model", "llama3.1"),
        api_key=cfg_get(cfg, "llm.api_key", ""),
        tls_verify=bool(cfg_get(cfg, "llm.tls_verify", True)),
        timeout=timeout,
        temperature=temperature,
        override_threshold=int(cfg_get(cfg, "scoring.override_threshold", 90)),
    )


def open_ro(path):
    # Explicitly read-only: prevents any write operation on the live DB.
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def pick_user(conn, login):
    users = conn.execute("SELECT id, login FROM users ORDER BY id").fetchall()
    if not users:
        return None
    if login:
        for u in users:
            if u["login"] == login:
                return u
    # Otherwise: the user with the most open, scored items.
    best, best_n = users[0], -1
    now = time.time()
    for u in users:
        n = len(store.get_ranking(conn, u["id"], now, None, 50))
        if n > best_n:
            best, best_n = u, n
    return best


# --- S1: calibrated single-item prompt --------------------------------------

S1_SYSTEM = "\n".join([
    "You rate the urgency of an incoming entry for the user.",
    'Return ONLY a JSON object: {"urgency": <0-100>, "reason": "<short>", "override": <true|false>}.',
    "Use the FULL scale and assign values as DISTINCT as possible - avoid clustering on round numbers (e.g. 95).",
    "Fine gradation in the upper band is explicitly desired:",
    "- 96-100: absolute priority, ongoing critical outage / security incident / deadline in minutes.",
    "- 90-95: very urgent, but not (yet) an ongoing total outage; must happen today.",
    "- 70-89: to be done today.",
    "- 40-69: relevant this week.",
    "- 10-39: low relevance, can wait.",
    "- 0-9: pure information/automated (newsletter, advertising, status/routine notice).",
    "Differentiate within a band: two similarly urgent things still get",
    "different values, depending on severity, deadline proximity and reach of impact.",
    "Most entries are NOT urgent. Assign 90+ only for real emergencies.",
    "override = true ONLY when urgency >= 90 AND a real emergency.",
])


async def score_s1(client, it):
    ns = SimpleNamespace(
        source_type=it["source_type"], sender=it["sender"],
        title=it["title"], body=it["body"], ts_due=it["ts_due"],
    )
    user = client._build_user(ns)
    content = await client._call(S1_SYSTEM, user)
    return client._parse(content).urgency


# --- S2: comparative top-N --------------------------------------------------

S2_SYSTEM = "\n".join([
    "You order a LIST of incoming entries by urgency for the user.",
    "Consider the entries IN COMPARISON to each other and decide what really needs to be",
    "handled first.",
    'Return ONLY a JSON object: {"ranking": [{"id": <number>, "score": <0-100>, "reason": "<short>"}]}.',
    "Sort in descending order of urgency (most important first).",
    "Spread the scores over the FULL scale and assign DISTINCT values - exactly one entry",
    "may be the most important. Avoid ties. Each id exactly once.",
])


def build_s2_user(items):
    lines = ["Entries (id = sequential number):", ""]
    for idx, it in enumerate(items, 1):
        body = " ".join((it["body"] or "").split())[:280]
        due = ("  due(unix)=%s" % it["ts_due"]) if it["ts_due"] else ""
        lines.append("[%d] source=%s sender=%s%s" % (idx, it["source_type"], it["sender"] or "-", due))
        lines.append("    title: %s" % (it["title"] or "-"))
        lines.append("    content: %s" % body)
    return "\n".join(lines)


async def score_s2(client, items):
    user = build_s2_user(items)
    content = await client._call(S2_SYSTEM, user)
    data = json.loads(content)
    out = {}
    for row in data.get("ranking", []):
        try:
            rid = int(row.get("id"))
            sc = int(round(float(row.get("score", 0))))
        except (TypeError, ValueError):
            continue
        out[rid] = max(0, min(100, sc))
    return out


# --- HTML report -------------------------------------------------------------

def ranks_from_scores(scores):
    # scores: dict index->value. Returns: dict index->rank (1 = highest value).
    order = sorted(scores, key=lambda i: (-scores[i], i))
    return {idx: pos + 1 for pos, idx in enumerate(order)}


def spread(values):
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return "-"
    return "min %d / max %d / span %d / stdev %.1f" % (
        min(vals), max(vals), max(vals) - min(vals), statistics.pstdev(vals))


def render_html(items, base_urg, s1_urg, s2_score, model, login, top):
    n = len(items)
    idxs = list(range(1, n + 1))
    base_rank = {i: i for i in idxs}  # Baseline arrives already sorted.
    s1_rank = ranks_from_scores({i: (s1_urg.get(i) if s1_urg.get(i) is not None else -1) for i in idxs})
    s2_rank = ranks_from_scores({i: (s2_score.get(i) if s2_score.get(i) is not None else -1) for i in idxs})

    def esc(s):
        return html.escape(str(s if s is not None else ""))

    def delta_badge(base_r, new_r):
        if new_r is None:
            return '<span class="d na">-</span>'
        d = base_r - new_r
        if d > 0:
            return '<span class="d up">&#9650;%d</span>' % d
        if d < 0:
            return '<span class="d down">&#9660;%d</span>' % (-d)
        return '<span class="d eq">=</span>'

    rows = []
    for i, it in enumerate(items, 1):
        esc_flag = ' <span class="esc">ESC</span>' if it["override"] else ""
        rows.append(
            "<tr>"
            '<td class="ti"><div class="tt">%s</div>'
            '<div class="mt">%s &middot; %s%s</div></td>'
            '<td class="num">%s<div class="fs">final %.0f</div></td>'
            '<td class="num">%s %s</td>'
            '<td class="num">%s %s</td>'
            "</tr>" % (
                esc(it["title"] or "(no title)"),
                esc(it["group_name"]), esc(it["source_type"]), esc_flag,
                _valcell(base_urg.get(i)), it["final_score"] or 0,
                _valcell(s1_urg.get(i)), delta_badge(base_rank[i], s1_rank.get(i)),
                _valcell(s2_score.get(i)), delta_badge(base_rank[i], s2_rank.get(i)),
            )
        )

    summary = (
        "<div class='sum'>"
        "<b>Baseline</b> urgency: %s<br>"
        "<b>S1 Prompt calibration</b> urgency: %s<br>"
        "<b>S2 Comparative top-N</b> score: %s"
        "</div>" % (
            esc(spread([base_urg[i] for i in idxs])),
            esc(spread([s1_urg.get(i) for i in idxs])),
            esc(spread([s2_score.get(i) for i in idxs])),
        )
    )

    # No %-format on the CSS (contains % and {}), use concatenation instead.
    css = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>NextUp - Ranking Experiment</title><style>
*{box-sizing:border-box} body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
background:#0e1120;color:#e8ebf6;padding:26px}
h1{font-size:20px;margin:0 0 4px} .meta{color:#8b93ad;font-size:13px;margin-bottom:18px}
.sum{background:#171b2e;border:1px solid rgba(140,150,190,.18);border-radius:12px;padding:12px 16px;
font-size:13px;line-height:1.7;margin-bottom:18px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid rgba(140,150,190,.14);vertical-align:top}
th{color:#8b93ad;font-size:11px;text-transform:uppercase;letter-spacing:.06em;position:sticky;top:0;background:#0e1120}
.ti{max-width:560px} .tt{font-weight:600} .mt{color:#8b93ad;font-size:11.5px;margin-top:3px}
.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.fs{color:#667089;font-size:11px} .v{font-size:17px;font-weight:800}
.esc{color:#ff6a6a;border:1px solid #ff6a6a;border-radius:4px;padding:0 4px;font-size:10px;font-weight:700}
.d{font-size:11px;font-weight:700;margin-left:4px} .up{color:#4ade80} .down{color:#ff6a6a} .eq{color:#667089} .na{color:#667089}
.na2{color:#667089}
</style></head><body>"""
    meta = ('<h1>NextUp - Ranking Experiment</h1><div class="meta">User: ' + esc(login)
            + ' &middot; Top ' + str(top) + ' open items &middot; Model: ' + esc(model)
            + ' &middot; read-only, no changes to the live DB. '
            '&#9650; = rises vs. baseline, &#9660; = falls.</div>')
    table = ('<table><thead><tr><th>Item (baseline order)</th><th>Baseline</th>'
             '<th>S1 Prompt calibration</th><th>S2 Comparative top-N</th></tr></thead><tbody>'
             + "\n".join(rows) + '</tbody></table></body></html>')
    return css + meta + summary + table


def _valcell(v):
    if v is None:
        return '<span class="v na2">n/a</span>'
    return '<span class="v">%d</span>' % v


async def run(args):
    cfg = load_config(args.config)
    db_path = cfg_get(cfg, "database.path", "nextup.db")
    conn = open_ro(db_path)
    user = pick_user(conn, args.login)
    if not user:
        log("No user found in the DB.")
        return 2
    now = time.time()
    rows = store.get_ranking(conn, user["id"], now, None, args.top)
    items = [dict(r) for r in rows][:args.top]
    if not items:
        log("No open items for user %s." % user["login"])
        return 2
    n = len(items)
    log("User=%s, loaded top-%d items." % (user["login"], n))

    base_urg = {i: (it["urgency"] or 0) for i, it in enumerate(items, 1)}

    # S1: single-item scoring with calibrated prompt (slightly higher temperature for spread).
    client1 = build_llm(cfg, temperature=0.45)
    s1_urg = {}
    for i, it in enumerate(items, 1):
        try:
            s1_urg[i] = await score_s1(client1, it)
            log("S1 %d/%d -> %s" % (i, n, s1_urg[i]))
        except Exception as exc:
            s1_urg[i] = None
            log("S1 %d/%d ERROR: %s: %s" % (i, n, type(exc).__name__, exc))

    # S2: one combined call over all items -> larger prompt, longer timeout needed.
    client2 = build_llm(cfg, temperature=0.2, timeout=240)
    try:
        s2_score = await score_s2(client2, items)
        log("S2 ok: %d scores" % len(s2_score))
    except Exception as exc:
        s2_score = {}
        log("S2 ERROR: %s: %s" % (type(exc).__name__, exc))

    model = cfg_get(cfg, "llm.model", "")
    sys.stdout.write(render_html(items, base_urg, s1_urg, s2_score, model, user["login"], n))
    return 0


def main():
    p = argparse.ArgumentParser(description="NextUp ranking eval (read-only)")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--top", type=int, default=12)
    p.add_argument("--login", default=None)
    args = p.parse_args()
    rc = asyncio.run(run(args))
    sys.exit(rc or 0)


if __name__ == "__main__":
    main()
