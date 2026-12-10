// Unit tests for the pure helpers of the admin section "Darts-Tippspiel".
//
// The one rule that matters most here: the API key is write-only. It is
// sent only when something was typed, never echoed, and the field never
// pretends to show a stored key.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildSavePayload,
  clearKeyButtonLabel,
  formatStatus,
  keyPlaceholder,
  toggleButtonLabel,
} from "../../app/static/admin/darts.js";

test("buildSavePayload sends group and push service, trimmed", () => {
  assert.deepEqual(
    buildSavePayload({ group: " menzing-spickers ", notifyService: " notify.mobile_app_iphone ", apiKey: "" }),
    { group: "menzing-spickers", notify_service: "notify.mobile_app_iphone" },
  );
});

test("buildSavePayload only sends the key when one was typed", () => {
  assert.deepEqual(
    buildSavePayload({ group: "g", notifyService: "notify.x", apiKey: "  sk-ant-test  " }),
    { group: "g", notify_service: "notify.x", api_key: "sk-ant-test" },
  );
  for (const empty of ["", "   ", undefined, null]) {
    assert.equal("api_key" in buildSavePayload({ group: "g", notifyService: "n", apiKey: empty }), false);
  }
});

test("buildSavePayload never carries the enabled flag (the toggle owns it)", () => {
  assert.equal("enabled" in buildSavePayload({ group: "g", notifyService: "n", apiKey: "k" }), false);
});

test("keyPlaceholder says whether a key is stored without showing it", () => {
  assert.equal(keyPlaceholder(true), "gespeichert");
  assert.equal(keyPlaceholder(false), "nicht gesetzt");
});

test("toggleButtonLabel names the state and the action", () => {
  assert.equal(toggleButtonLabel(true), "Analyse ist AN – ausschalten");
  assert.equal(toggleButtonLabel(false), "Analyse ist AUS – einschalten");
});

test("clearKeyButtonLabel asks for a second tap once armed", () => {
  assert.equal(clearKeyButtonLabel(false), "Key entfernen");
  assert.match(clearKeyButtonLabel(true), /erneut tippen/);
});

test("formatStatus before the first run", () => {
  assert.equal(formatStatus(null), "Noch nie gelaufen.");
  assert.equal(formatStatus({ last_run: null }), "Noch nie gelaufen.");
});

test("formatStatus reports matches and tips", () => {
  const text = formatStatus(
    { last_run: "2026-12-11T08:00:00+00:00", matches: 12, tipped: 9, error: null },
    { locale: "de-DE", timeZone: "Europe/Berlin" },
  );
  assert.match(text, /^Letzter Lauf 11\.12\.2026, 09:00:00: 12 Spiele, 9 getippt\.$/);
});

test("formatStatus puts an error in front", () => {
  const text = formatStatus(
    { last_run: "2026-12-11T08:00:00+00:00", matches: 3, tipped: 0, error: "API-Key ungültig" },
    { locale: "de-DE", timeZone: "Europe/Berlin" },
  );
  assert.match(text, /Fehler – API-Key ungültig/);
});

test("formatStatus tolerates missing counters", () => {
  const text = formatStatus(
    { last_run: "2026-12-11T08:00:00+00:00" },
    { locale: "de-DE", timeZone: "Europe/Berlin" },
  );
  assert.match(text, /0 Spiele, 0 getippt/);
});
