// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { test } from "node:test";
import { formatDateTime, formatNumber, formatTime, locale, resolveLocale, setLocale, t } from "./i18n.ts";
import { en, tr, type MessageKey } from "./messages.ts";

test("resolveLocale normalizes supported stored preferences and prioritizes them", () => {
  assert.equal(resolveLocale(" TR-tr ", ["en-US"]), "tr");
  assert.equal(resolveLocale(" EN ", ["tr-TR"]), "en");
});

test("resolveLocale picks the first supported browser language", () => {
  assert.equal(resolveLocale(null, ["tr-TR"]), "tr");
  assert.equal(resolveLocale(undefined, ["en-US", "tr-TR"]), "en");
  assert.equal(resolveLocale(null, ["de-DE", " TR "]), "tr");
  assert.equal(resolveLocale(null, ["fr-FR"]), "en");
  assert.equal(resolveLocale("xx", ["tr-TR"]), "tr");
});

test("English and Turkish messages have the same keys and placeholders", () => {
  const keys = Object.keys(en) as MessageKey[];
  assert.deepEqual(Object.keys(tr), keys);
  const placeholders = (message: string) =>
    new Set(Array.from(message.matchAll(/\{(\w+)\}/g), (match) => match[1]));

  for (const key of keys) {
    for (const value of [en[key], tr[key]]) {
      assert.ok(value.trim(), key);
      assert.doesNotMatch(value, /[\u2014\u2013\u00b7]/u, key);
    }
    assert.deepEqual(placeholders(tr[key]), placeholders(en[key]), key);
  }
});

test("t interpolates and follows the selected locale", () => {
  const previous = locale();
  try {
    setLocale("tr");
    assert.equal(locale(), "tr");
    assert.equal(t("document.title"), "Qua Araştırma");
    assert.equal(t("session.turn", { seq: 2, mode: "Analitik" }), "2. tur | Analitik");
    assert.equal(t("sources.sourcesTab", { count: 0 }), "Kaynaklar (0)");

    setLocale("en");
    assert.equal(locale(), "en");
    assert.equal(t("document.title"), "Qua Research");
    assert.equal(t("session.turn", { seq: 2, mode: "Analytical" }), "Turn 2 | Analytical");
  } finally {
    setLocale(previous);
  }
});

test("formatters follow the selected locale and preserve date-only sources", () => {
  const previous = locale();
  const iso = "2026-11-25T12:34:56Z";
  const date = new Date(iso);
  try {
    setLocale("tr");
    assert.equal(formatNumber(1234.5), "1.234,5");
    assert.equal(formatDateTime("2026-11-25"), "25.11.2026");
    assert.equal(formatDateTime(iso), date.toLocaleString("tr-TR"));
    assert.equal(formatTime(iso), date.toLocaleTimeString("tr-TR"));

    setLocale("en");
    assert.equal(formatNumber(1234.5), "1,234.5");
    assert.equal(formatDateTime("2026-11-25"), "11/25/2026");
    assert.equal(formatDateTime(iso), date.toLocaleString("en-US"));
    assert.equal(formatTime(iso), date.toLocaleTimeString("en-US"));
  } finally {
    setLocale(previous);
  }
});
