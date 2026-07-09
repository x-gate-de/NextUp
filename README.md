# NextUp

**NextUp** is a self-hosted, multi-user dashboard that aggregates information from many
sources (email, chat, calendars, helpdesk/project tickets, …), scores every item for
**importance** with an LLM, and shows you a single, ranked **"what to do next"** list.

It is built to require *no extra busywork*: items appear automatically and **disappear by
themselves** once you handle them at the source (e.g. read/move/delete a mail). No manual
"mark as done".

> Status: working. Backend (poll/score/decay/retention daemon), web UI, and connectors
> for Chat, IMAP, CalDAV and Odoo are implemented and covered by self-tests.

---

## Highlights

- **Feed groups → feeds.** Organize sources into groups (e.g. *Work*, *Private*); each feed
  is a configured instance of a connector type. Groups and feeds each carry a priority (1–5).
- **LLM importance scoring.** Each item is rated by an LLM (Ollama by default, or any
  OpenAI-compatible endpoint). A per-user (and per-group) free-text *importance profile*
  steers the rating. `final_score = urgency × group_weight × feed_weight`, with an additive
  override boost for true emergencies and a deterministic time-decay (deadlines rise, old
  items sink) — no LLM call needed between re-scores.
- **Comparative re-rank.** A periodic pass lets the LLM order the top-N open items
  *together* (not just in isolation), spreading out the top of the list; the displayed
  number is the comparative `rank_score` (0–100). Configurable/disable via `scoring.rerank_*`.
- **Reconciliation, not confirmation.** Connectors report what currently exists in the
  source; items that are gone get removed automatically. IMAP feeds mirror the last *N* days
  of selected folders; Odoo feeds mirror your currently-assigned open tickets/tasks.
- **Dashboard views.** Default is a **signal field** (bento heatmap — card size and color
  temperature follow importance, the score is a ring gauge, escalations glow). A **list** and
  a responsive **grid** view are also available, plus light/dark, accent color and density —
  all in a settings menu, persisted per browser.
- **Installable PWA.** Add to the home screen on iOS/Android for a standalone app.
- **Transparent.** A built-in status/protocol page shows what was fetched and the exact
  prompt sent to / response received from the LLM.

## Connectors

| Connector | Source | Notes |
|---|---|---|
| `chat` | A chat archive service (read-only HTTP API) | per room/person, time-windowed; see [`docs/chat-feed-api.md`](docs/chat-feed-api.md) |
| `imap` | IMAP mailbox | read-only (EXAMINE/BODY.PEEK), selectable folders |
| `caldav` | CalDAV calendar | upcoming events in a configurable window; due date drives decay |
| `odoo_helpdesk` | Odoo (XML-RPC) | tickets assigned to you (open) |
| `odoo_project` | Odoo (XML-RPC) | project tasks assigned to you (open) |

New connectors implement one interface (`validate_config` / `discover` / `poll`) and are
independent of scoring and the web UI.

## Architecture

- **Daemon** (`run_daemon.py`): asyncio loops for polling, scoring, time-decay and retention,
  over a single SQLite (WAL) database. Per-feed error isolation with exponential backoff.
- **Web UI** (`run_web.py`): FastAPI + signed session cookies; reads the same database.
- **Storage**: SQLite. Feed credentials are stored Fernet-encrypted; passwords hashed with
  PBKDF2-HMAC-SHA256.

## Requirements

- Python ≥ 3.10
- A reachable LLM endpoint (e.g. your own [Ollama](https://ollama.com))
- A reverse proxy terminating TLS (nginx/Caddy/Traefik) for production

## Quickstart

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

cp config.yaml.example config.yaml      # then fill in the secrets (chmod 600)
./venv/bin/python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"   # -> security.fernet_key
./venv/bin/python -c "import secrets;print(secrets.token_urlsafe(48))"                                  # -> security.session_secret
# point llm.base_url / llm.model at your LLM

./venv/bin/python -m scripts.create_user --login you   # create the first user (password prompted)

./venv/bin/python run_daemon.py --config config.yaml   # background daemon
./venv/bin/python run_web.py --config config.yaml      # web UI (default 127.0.0.1:8090)
```

Open the web UI, set your importance profile, create a group, and add feeds. See
[`deploy/INSTALL.md`](deploy/INSTALL.md) for systemd/nginx examples.

## Configuration

`config.yaml` (see `config.yaml.example`) groups settings under `web`, `database`,
`security` (Fernet key + session secret + login throttling), `llm` (backend/base_url/model),
`scoring` (override threshold/floor, decay, `rescore_interval`, `score_tick`), `polling`
(default interval, backoff), `retention` (per-category age limits) and `debug`. Per-feed
credentials are entered in the UI and stored encrypted — never in this file.

## Development

```bash
for t in core chat imap caldav odoo daemon web; do ./venv/bin/python -m scripts.selftest_$t; done
```

The self-tests run without external services (connectors are unit-tested via pure mapping
functions; the daemon/web via fakes).

## License

GNU General Public License v3.0 or later — see [`LICENSE`](LICENSE).
