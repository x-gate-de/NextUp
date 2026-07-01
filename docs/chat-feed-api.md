# Chat Feed API (chat archive service -> NextUp)

Read-only endpoint that NextUp's **chat connector** (Connector #1) polls.

This document describes the contract NextUp expects from an external "chat archive
service": a service that stores chat messages and exposes them over HTTP. Implement a
compatible endpoint and NextUp's chat connector (`src/connectors/chat.py`, tested in
`scripts/selftest_chat.py`) can ingest your messages.

## Principles

- **Read-only**, no side effects. NextUp never changes anything in the chat (no read-state, etc.).
- **Incremental** via `since` -> the connector regularly polls only what is new.
- **Stable IDs**: every message needs a stable, unique ID over time
  (the chat store's own `messages.id` is sufficient). NextUp derives its `dedup_key`
  from it (`chat:<account>:<id>`) and suppresses duplicates.

## Authentication

- One **API token** per chat account (created in the service's settings, stored
  server-side only as a hash). Passed as a header:
  ```
  Authorization: Bearer <token>
  ```
- The token determines the account -> the endpoint returns only messages of that one
  account. No account parameter is needed.
- Invalid/missing token -> `401`.

## Request

```
GET /api/feed?since=<float>&limit=<int>&include_outgoing=<bool>&include_muc=<bool>
```

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `since` | float (Unix seconds) | 0 | only messages with `ts_received > since` |
| `limit` | int | 200 | max count (upper bound 500), oldest first |
| `include_outgoing` | bool | `false` | include your own sent messages? Default: incoming only |
| `include_muc` | bool | `true` | include group rooms (MUC)? |

- Sorted **ascending** by `ts_source` (ties broken by `id`) so the connector can
  paginate reliably. `limit` max 1000.

## Response (200, application/json)

```json
{
  "account": "user@example.com",
  "count": 1,
  "next_since": 1782400000.12,
  "items": [
    {
      "external_id": 12001,
      "title": "On-call",
      "body": "Available from 6 PM.",
      "sender": "Max Mustermann",
      "ts_source": 1782400000.12,
      "ts_iso": "2026-06-25T17:06:40",
      "is_room": true,
      "url": "/c/oncall@conference.example.com"
    }
  ]
}
```

### Field mapping (item -> NextUp)

| Field from `/api/feed` | NextUp |
|---|---|
| `external_id` (int, stable `messages.id`) | `external_id` (dedup key) |
| `is_room` (bool) | `source_type`: `true`→`groupchat`, `false`→`chat` |
| `title` | `title` |
| `body` (for attachments `"[Attachment: …]"`, for undecryptable `"[encrypted]"`) | `body` |
| `sender` (string\|null) | `sender` |
| `ts_source` (float) | `ts_source` |
| `url` (relative, `/c/<JID>`) | `url` (connector prepends `base_url`) |

- `next_since`: largest `ts_source` in the response (or the unchanged `since` if empty).
  The connector uses this value as the `since` of the next request.
- Dedup is required: the window is `ts_source >= since`, so the boundary element may be
  returned again -> the connector deduplicates by `external_id` (embedded in `dedup_key`).

## Errors / operation

- `401` for missing/wrong/revoked token (body `{"detail": "..."}`), `422` for invalid
  parameters. Header `Authorization: Bearer <token>` (alternatively `X-API-Key`).
- TLS is mandatory.
- Rate: the connector polls every 30–60 seconds.

## Additional endpoints

NextUp's connector also recognizes these read-only endpoints exposed by a compatible
chat archive service:

- `GET /api/v1/messages` — message listing.
- `GET /api/v1/chats` — chat/room listing.

These share the same Bearer-token authentication and the `since`/`limit` parameters.

## What NextUp does NOT need

- No attachments/media in Phase 1 (a hint in the `body` is enough, e.g. "[Attachment: image.png]").
- No sending, no read-state, no device/OMEMO info.
- No history before `since` — plain forward polling is sufficient.
