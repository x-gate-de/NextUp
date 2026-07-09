// theme.js — applies design settings before first paint and wires the settings menu
// Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later  Copyright (C) 2026 X-GATE
//
// Purpose:
// - Applies the design settings (mode, accent color, view, density, columns) BEFORE
//   the first paint (blocking in <head>, no flicker) and wires up the settings menu
//   (gear icon).
// Operations and maintenance notes:
// - Persisted per browser via localStorage (keys: theme, accent, view, density, cols).
// - No inline scripts (CSP): interaction via addEventListener.

(function () {
  var KEYS = ["theme", "accent", "view", "density", "cols", "lines"];
  var DEFAULTS = { theme: "auto", accent: "blue", view: "signal", density: "comfortable", cols: "auto", lines: "1" };
  var root = document.documentElement;

  // 1) Apply the saved settings (or defaults) immediately.
  KEYS.forEach(function (k) {
    var v = DEFAULTS[k];
    try { v = localStorage.getItem(k) || DEFAULTS[k]; } catch (e) {}
    root.setAttribute("data-" + k, v);
  });

  function mark(key, val) {
    var els = document.querySelectorAll("[data-" + key + "-set]");
    for (var i = 0; i < els.length; i++) {
      els[i].classList.toggle("active", els[i].getAttribute("data-" + key + "-set") === val);
    }
  }

  function apply(key, val) {
    root.setAttribute("data-" + key, val);
    try { localStorage.setItem(key, val); } catch (e) {}
    mark(key, val);
  }

  // 2) Wire up the menu buttons once the DOM is ready.
  document.addEventListener("DOMContentLoaded", function () {
    KEYS.forEach(function (key) {
      var els = document.querySelectorAll("[data-" + key + "-set]");
      for (var i = 0; i < els.length; i++) {
        (function (b) {
          b.addEventListener("click", function () { apply(key, b.getAttribute("data-" + key + "-set")); });
        })(els[i]);
      }
      mark(key, root.getAttribute("data-" + key) || DEFAULTS[key]);
    });

    // Close the menu when clicking outside.
    document.addEventListener("click", function (e) {
      var menu = document.querySelector("details.design-menu");
      if (menu && menu.open && !menu.contains(e.target)) menu.removeAttribute("open");
    });
  });

  // PWA: register the service worker (for installability on iOS/Android).
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () {});
    });
  }
})();
