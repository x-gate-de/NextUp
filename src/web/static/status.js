// status.js — refreshes the live status counters of the status page via fetch
// Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later  Copyright (C) 2026 X-GATE
//
// Purpose:
// - Refreshes the live status counters of the status page via fetch (without a full
//   reload), so expanded log details stay open while reading.
// Operations and maintenance notes:
// - Only runs when the marker element #status-live exists. Poll interval 5 s.

(function () {
  if (!document.getElementById("status-live")) return;

  function set(id, val) {
    var el = document.getElementById(id);
    if (el) el.textContent = val;
  }

  function tick() {
    fetch("/api/status", { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        set("st-scored", d.scored);
        set("st-queue", d.queue);
        set("st-done", d.done);
        set("st-total", d.total);
        set("st-activity", d.last_event_ago);
        var bar = document.getElementById("st-bar");
        if (bar) bar.style.width = d.pct + "%";
        var badge = document.getElementById("st-badge");
        if (badge) {
          badge.textContent = d.alive ? "active" : "inactive?";
          badge.className = "badge " + (d.alive ? "kind-poll" : "kind-error");
        }
        var q = document.getElementById("st-queue-wrap");
        if (q) q.style.display = d.queue ? "" : "none";
      })
      .catch(function () {});
  }

  tick();
  setInterval(tick, 5000);
})();
