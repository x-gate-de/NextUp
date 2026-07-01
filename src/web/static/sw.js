// sw.js — minimal service worker for PWA installability
// Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later  Copyright (C) 2026 X-GATE
//
// Purpose:
// - Minimal service worker for PWA installability (iOS/Android).
// Operations and maintenance notes:
// - Deliberately conservative: navigations/pages ALWAYS go to the network (login/auth/live
//   data stay correct). Only /static/ assets are served cache-first (faster startup).

var CACHE = "nextup-static-v1";
var ASSETS = ["/static/style.css", "/static/theme.js", "/static/icon-192.png"];

self.addEventListener("install", function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(ASSETS); }).catch(function () {}));
  self.skipWaiting();
});

self.addEventListener("activate", function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
  }));
  self.clients.claim();
});

self.addEventListener("fetch", function (e) {
  var req = e.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  // Only static assets cache-first; everything else goes to the network normally (no respondWith).
  if (url.origin === self.location.origin && url.pathname.indexOf("/static/") === 0) {
    e.respondWith(
      caches.match(req).then(function (hit) {
        return hit || fetch(req).then(function (resp) {
          var copy = resp.clone();
          caches.open(CACHE).then(function (c) { c.put(req, copy); });
          return resp;
        });
      })
    );
  }
});
