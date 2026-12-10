// Unit tests for the darts tip view's pure rules.
//
// The kiosk reads these from two metres away, so the cases that matter are
// the awkward ones: a match just after midnight (which local day does it
// belong to?), a tip the backend could not produce yet, a draw-shaped tip
// that names no winner, and a link that is not Kicktipp's.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  dayHeading,
  formatMatchTime,
  groupMatchesByDay,
  isKicktippUrl,
  localDayKey,
  parseTip,
  predictedWinner,
  tipLabel,
  winnerName,
} from "../../app/static/js/darts-format.js";

function match(overrides = {}) {
  return {
    key: "m1",
    start: "2026-12-11T20:00:00+01:00",
    round: "1. Runde",
    player1: "Luke Littler",
    player2: "Michael van Gerwen",
    sets_to_win: 3,
    tip: "3:1",
    summary: "Littler ist in Form.",
    analysed_at: "2026-12-11T08:00:00+01:00",
    ...overrides,
  };
}

// -- time and day -----------------------------------------------------------

test("formatMatchTime prints the Berlin wall-clock time whatever the offset", () => {
  assert.equal(formatMatchTime("2026-12-11T20:00:00+01:00"), "20:00");
  // The same instant written in UTC is still 20:00 in Munich.
  assert.equal(formatMatchTime("2026-12-11T19:00:00Z"), "20:00");
  // Summer time: +02:00 in Berlin.
  assert.equal(formatMatchTime("2026-07-01T12:30:00Z"), "14:30");
});

test("formatMatchTime stays silent on unusable input", () => {
  for (const bad of [null, undefined, "", "morgen", 42, {}]) {
    assert.equal(formatMatchTime(bad), "");
  }
});

test("localDayKey uses the Berlin date, not the UTC date", () => {
  // 23:30 UTC on the 11th is already 00:30 on the 12th in Munich.
  assert.equal(localDayKey("2026-12-11T23:30:00Z"), "2026-12-12");
  assert.equal(localDayKey("2026-12-11T13:00:00+01:00"), "2026-12-11");
  assert.equal(localDayKey("kaputt"), "");
});

test("dayHeading names today, tomorrow and yesterday and dates the rest", () => {
  const now = new Date("2026-12-11T10:00:00+01:00"); // a Friday
  assert.equal(dayHeading("2026-12-11", now), "Heute, Fr 11.12.");
  assert.equal(dayHeading("2026-12-12", now), "Morgen, Sa 12.12.");
  assert.equal(dayHeading("2026-12-10", now), "Gestern, Do 10.12.");
  assert.equal(dayHeading("2026-12-14", now), "Mo 14.12.");
});

test("dayHeading compares against the Berlin day of now", () => {
  // 23:30 UTC on the 10th is already the 11th in Munich.
  const now = new Date("2026-12-10T23:30:00Z");
  assert.equal(dayHeading("2026-12-11", now), "Heute, Fr 11.12.");
});

test("dayHeading returns an empty string for a broken key", () => {
  assert.equal(dayHeading("", new Date()), "");
  assert.equal(dayHeading("2026-13-45", new Date()), "");
});

// -- grouping ---------------------------------------------------------------

test("groupMatchesByDay groups by local day in start order", () => {
  const matches = [
    match({ key: "c", start: "2026-12-12T13:00:00+01:00" }),
    match({ key: "a", start: "2026-12-11T20:00:00+01:00" }),
    match({ key: "b", start: "2026-12-11T23:30:00Z" }), // 00:30 on the 12th
    match({ key: "d", start: "2026-12-11T14:00:00+01:00" }),
  ];
  const groups = groupMatchesByDay(matches);
  assert.deepEqual(
    groups.map((group) => [group.day, group.matches.map((m) => m.key)]),
    [
      ["2026-12-11", ["d", "a"]],
      ["2026-12-12", ["b", "c"]],
    ],
  );
});

test("groupMatchesByDay drops entries without a readable start", () => {
  const groups = groupMatchesByDay([
    match({ key: "ok" }),
    match({ key: "bad", start: "irgendwann" }),
    null,
    "kein Spiel",
  ]);
  assert.deepEqual(
    groups.flatMap((group) => group.matches.map((m) => m.key)),
    ["ok"],
  );
});

test("groupMatchesByDay copes with a missing or non-array list", () => {
  assert.deepEqual(groupMatchesByDay(undefined), []);
  assert.deepEqual(groupMatchesByDay({}), []);
  assert.deepEqual(groupMatchesByDay([]), []);
});

// -- tips -------------------------------------------------------------------

test("parseTip reads a sets score", () => {
  assert.deepEqual(parseTip("3:1"), { player1: 3, player2: 1 });
  assert.deepEqual(parseTip(" 4:10 "), { player1: 4, player2: 10 });
});

test("parseTip refuses anything that is not a plain score", () => {
  for (const bad of [null, undefined, "", "3-1", "3:", ":1", "a:b", "3:1:2", 31, "-1:3"]) {
    assert.equal(parseTip(bad), null, String(bad));
  }
});

test("tipLabel prints the normalised score or nothing", () => {
  assert.equal(tipLabel("3:1"), "3:1");
  assert.equal(tipLabel(" 03:2 "), "3:2");
  assert.equal(tipLabel(null), "");
  assert.equal(tipLabel("Sieg Littler"), "");
});

test("predictedWinner follows the higher set count", () => {
  assert.equal(predictedWinner(match({ tip: "3:1" })), "player1");
  assert.equal(predictedWinner(match({ tip: "2:3" })), "player2");
});

test("predictedWinner names nobody for a level or missing tip", () => {
  assert.equal(predictedWinner(match({ tip: "2:2" })), null);
  assert.equal(predictedWinner(match({ tip: null })), null);
  assert.equal(predictedWinner(null), null);
});

test("winnerName returns the predicted winner's name", () => {
  assert.equal(winnerName(match({ tip: "3:1" })), "Luke Littler");
  assert.equal(winnerName(match({ tip: "0:3" })), "Michael van Gerwen");
  assert.equal(winnerName(match({ tip: null })), "");
  assert.equal(winnerName(match({ tip: "3:0", player1: null })), "");
});

// -- links ------------------------------------------------------------------

test("isKicktippUrl only accepts https links on www.kicktipp.de", () => {
  assert.equal(isKicktippUrl("https://www.kicktipp.de/menzing-spickers/tabellen"), true);
  assert.equal(isKicktippUrl("https://www.kicktipp.de/menzing-spickers/tippabgabe"), true);
});

test("isKicktippUrl refuses look-alikes and other schemes", () => {
  for (const bad of [
    null,
    undefined,
    "",
    "http://www.kicktipp.de/menzing-spickers/tabellen",
    "https://kicktipp.de/menzing-spickers/tabellen",
    "https://www.kicktipp.de.evil.example/x",
    "https://www.kicktipp.de@evil.example/x",
    "javascript:alert(1)//https://www.kicktipp.de/",
    "https://www.kicktipp.de",
    42,
  ]) {
    assert.equal(isKicktippUrl(bad), false, String(bad));
  }
});
