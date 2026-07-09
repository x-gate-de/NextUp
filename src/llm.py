# llm.py — pluggable LLM client that scores the urgency of an item
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# The default backend is a self-hosted Ollama; OpenAI-compatible endpoints are also supported.
# Flow:
# - The system prompt carries the role + user/group profile text + override rule.
# - The user prompt carries the item fields. The response is strict JSON {urgency,reason,override}.
# Operations note:
# - The response is validated/clamped; invalid JSON -> one retry, then a neutral default.
# - Item content is sent to the (internal) LLM -> only configure trustworthy backends.
#   No secrets in the prompt.

import json
import logging

import httpx

from .models import ScoreResult

logger = logging.getLogger(__name__)


class LLMClient:
    # backend: "ollama" (default) or "openai_compatible".
    def __init__(self, backend, base_url, model, api_key="", tls_verify=True,
                 timeout=60, temperature=0.2, override_threshold=90):
        self.backend = backend
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.tls_verify = tls_verify
        self.timeout = timeout
        self.temperature = temperature
        self.override_threshold = override_threshold

    # Scores an item. Always returns a valid ScoreResult (default on errors).
    # If a `debug` dict is passed, the method fills it with the system/user prompt and
    # the raw response (for the web UI debug log).
    async def score(self, item, user_profile=None, group_profile=None, debug=None):
        system = self._build_system(user_profile, group_profile)
        user = self._build_user(item)
        if debug is not None:
            debug["system"] = system
            debug["user"] = user
            debug["raw"] = None
            debug["error"] = None
        # One retry on network/parse errors, then a neutral default (urgency=50).
        for attempt in range(2):
            try:
                content = await self._call(system, user)
                if debug is not None:
                    debug["raw"] = content
                return self._parse(content)
            except Exception as exc:
                if debug is not None:
                    debug["error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("LLM scoring failed (attempt %d/2): %s", attempt + 1, exc)
        return ScoreResult(urgency=50, reason="", override=False)

    def _build_system(self, user_profile, group_profile):
        parts = [
            "You rate the urgency of an incoming item for the user.",
            "Return ONLY a JSON object: "
            '{"urgency": <0-100>, "reason": "<short, <=200 chars>", "override": <true|false>}.',
            "Urgency scale (use the FULL range and assign values as DISTINCT as possible,"
            " avoid clustering on round numbers like 95):",
            "- 96-100: absolute priority, an ongoing critical outage / security incident /"
            " deadline within minutes.",
            "- 90-95: very urgent, but not (yet) an ongoing total outage; must be done today.",
            "- 70-89: to be handled today.",
            "- 40-69: relevant this week.",
            "- 10-39: low relevance, can wait.",
            "- 0-9: pure information/automation (newsletter, advertising, success/status"
            " notification, routine notification, unrelated invitation).",
            "Differentiate within a band too, by severity, deadline proximity and reach.",
            "Most items are NOT urgent. Assign 90+ only for real emergencies,"
            " not for routine, reports, invitations or newsletters.",
            f"override = true ONLY when urgency >= {self.override_threshold} AND there is a real"
            " emergency requiring immediate action. When in doubt, override = false.",
        ]
        if user_profile:
            parts.append("User profile/priorities (authoritative): " + user_profile)
        if group_profile:
            parts.append("Context of this feed group: " + group_profile)
        return "\n".join(parts)

    def _build_user(self, item):
        # Deliberately cap the body to bound prompt size and latency.
        body = (item.body or "")[:2000]
        lines = [
            f"Source: {item.source_type}",
            f"Sender: {item.sender or '-'}",
            f"Title: {item.title or '-'}",
        ]
        if item.ts_due:
            lines.append(f"Due (Unix): {item.ts_due}")
        lines.append("Content:")
        lines.append(body)
        return "\n".join(lines)

    # timeout optional: the comparative re-rank call (large prompt) needs more time.
    async def _call(self, system, user, timeout=None):
        if self.backend == "ollama":
            return await self._call_ollama(system, user, timeout)
        if self.backend == "openai_compatible":
            return await self._call_openai(system, user, timeout)
        raise ValueError(f"Unknown LLM backend: {self.backend}")

    async def _call_ollama(self, system, user, timeout=None):
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "format": "json",
            "stream": False,
            "options": {"temperature": self.temperature},
        }
        async with httpx.AsyncClient(verify=self.tls_verify, timeout=timeout or self.timeout) as client:
            resp = await client.post(self.base_url + "/api/chat", json=payload)
            resp.raise_for_status()
            return resp.json()["message"]["content"]

    async def _call_openai(self, system, user, timeout=None):
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "temperature": self.temperature,
        }
        async with httpx.AsyncClient(verify=self.tls_verify, timeout=timeout or self.timeout) as client:
            resp = await client.post(self.base_url + "/v1/chat/completions", json=payload, headers=headers)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]

    # Validates and clamps the model response to the expected format.
    def _parse(self, content):
        data = json.loads(content)
        urgency = int(round(float(data.get("urgency", 50))))
        urgency = 0 if urgency < 0 else 100 if urgency > 100 else urgency
        reason = str(data.get("reason", ""))[:200]
        # Accept override only if the threshold is reached.
        override = bool(data.get("override", False)) and urgency >= self.override_threshold
        return ScoreResult(urgency=urgency, reason=reason, override=override)

    # --- Comparative re-rank ------------------------------------------------
    # Rates a LIST of items IN COMPARISON to each other and returns spread-out,
    # distinct scores. Returns: dict {index (1-based): score 0-100}.
    # Deliberately without reasons -> smaller response, faster generation.
    async def rerank(self, items, user_profile=None, timeout=None):
        system = self._build_rerank_system(user_profile)
        user = self._build_rerank_user(items)
        content = await self._call(system, user, timeout=timeout)
        data = json.loads(content)
        out = {}
        for row in data.get("ranking", []):
            try:
                rid = int(row.get("id"))
                score = int(round(float(row.get("score", 0))))
            except (TypeError, ValueError):
                continue
            out[rid] = 0 if score < 0 else 100 if score > 100 else score
        return out

    def _build_rerank_system(self, user_profile):
        parts = [
            "You order a LIST of incoming items by urgency for the user.",
            "Consider the items IN COMPARISON to each other: what truly needs to be handled"
            " first? An ongoing outage beats a routine/appointment notification.",
            "Return ONLY a JSON object:"
            ' {"ranking": [{"id": <number>, "score": <0-100>}]}.',
            "Spread the scores over the FULL range and assign DISTINCT values (no ties);"
            " exactly one item is the most important. Every id exactly once.",
        ]
        if user_profile:
            parts.append("User profile/priorities (authoritative): " + user_profile)
        return "\n".join(parts)

    def _build_rerank_user(self, items):
        lines = ["Items (id = index):", ""]
        for idx, it in enumerate(items, 1):
            body = " ".join((getattr(it, "body", "") or "").split())[:280]
            due = ("  due(unix)=%s" % it.ts_due) if getattr(it, "ts_due", None) else ""
            lines.append("[%d] source=%s sender=%s%s" % (
                idx, getattr(it, "source_type", "-"), getattr(it, "sender", None) or "-", due))
            lines.append("    title: %s" % (getattr(it, "title", None) or "-"))
            lines.append("    content: %s" % body)
        return "\n".join(lines)
