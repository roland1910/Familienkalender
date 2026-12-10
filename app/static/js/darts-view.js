// Darts tip game view: the PDC World Championship matches of the next days
// with the set-score tip Claude worked out for each, grouped by day, plus
// two big links to Kicktipp (the table, and the page where the tips are
// entered — by hand, Kicktipp's login is protected against programs).
//
// Data comes from GET /api/darts, refreshed every five minutes; the timer
// is owned here and torn down by stopDartsView() like the other views.
// Player names, round and reasoning are foreign strings (a fixture feed
// and a language model) — they go into the DOM via textContent only, and a
// link only becomes an href after isKicktippUrl() accepted it.

import { fetchDarts } from "./api.js";
import {
  dayHeading,
  formatMatchTime,
  groupMatchesByDay,
  isKicktippUrl,
  predictedWinner,
  tipLabel,
} from "./darts-format.js";
import { el } from "./dom.js";

const REFRESH_INTERVAL_MS = 5 * 60 * 1000;

let timer = null;
let activeContainer = null;
// Fingerprint of the last rendered payload: an unchanged refresh does not
// touch the DOM, so the kiosk never flickers every five minutes.
let lastFingerprint = null;

/** Start loading and refreshing into `container` (idempotent). */
export function startDartsView(container) {
  stopDartsView();
  activeContainer = container;
  load();
  timer = setInterval(load, REFRESH_INTERVAL_MS);
}

/** Stop refreshing (e.g. when switching to another view). */
export function stopDartsView() {
  if (timer !== null) {
    clearInterval(timer);
    timer = null;
  }
  activeContainer = null;
  lastFingerprint = null;
}

async function load() {
  const container = activeContainer;
  if (container === null) return;
  let payload;
  try {
    payload = await fetchDarts();
  } catch (error) {
    // Ignore a late answer after the view was left.
    if (container !== activeContainer) return;
    // Keep a list already on screen — a passing hiccup should not wipe it.
    if (lastFingerprint === null) renderDartsError(container, error.message);
    return;
  }
  if (container !== activeContainer) return;
  const fingerprint = JSON.stringify(payload);
  if (fingerprint === lastFingerprint) return;
  lastFingerprint = fingerprint;
  renderDartsView(container, payload);
}

// A large link button to Kicktipp, or nothing when the URL is not one of
// Kicktipp's: an unchecked href would let the payload point anywhere.
function kicktippLink(url, label, className) {
  if (!isKicktippUrl(url)) return null;
  const link = el("a", `darts-link ${className}`, label);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function player(name, isWinner, isLoser) {
  let className = "darts-player";
  if (isWinner) className += " darts-player-winner";
  if (isLoser) className += " darts-player-loser";
  return el("span", className, typeof name === "string" ? name : "");
}

function matchItem(match) {
  const item = el("li", "darts-match");
  item.dataset.key = typeof match.key === "string" ? match.key : "";

  const meta = el("div", "darts-match-meta");
  meta.append(el("span", "darts-time", formatMatchTime(match.start)));
  if (typeof match.round === "string" && match.round !== "") {
    meta.append(el("span", "darts-round", match.round));
  }

  const winner = predictedWinner(match);
  const players = el("div", "darts-players");
  players.append(
    player(match.player1, winner === "player1", winner === "player2"),
    el("span", "darts-versus", "–"),
    player(match.player2, winner === "player2", winner === "player1"),
  );

  const label = tipLabel(match.tip);
  const tip =
    label === ""
      ? el("div", "darts-tip darts-tip-pending", "Analyse folgt")
      : el("div", "darts-tip", label);

  const main = el("div", "darts-match-main");
  main.append(meta, players);
  const row = el("div", "darts-match-row");
  row.append(main, tip);
  item.append(row);

  if (typeof match.summary === "string" && match.summary !== "") {
    item.append(el("p", "darts-summary", match.summary));
  }
  return item;
}

/** Render one payload of GET /api/darts (exported for reuse; no timer logic). */
export function renderDartsView(container, payload, now = new Date()) {
  const view = el("div", "darts-view");

  const head = el("div", "darts-head");
  const links = [
    kicktippLink(payload?.table_url, "Tabelle bei Kicktipp", "darts-link-table"),
    kicktippLink(payload?.tip_url, "Tipps eintragen", "darts-link-tip"),
  ].filter((link) => link !== null);
  head.append(...links);
  view.append(head);

  const error = payload?.status?.error;
  if (typeof error === "string" && error !== "") {
    view.append(el("p", "darts-status-error", `Letzte Analyse fehlgeschlagen: ${error}`));
  }

  if (payload?.enabled === false) {
    view.append(el("p", "darts-hint", "Die Analyse ist ausgeschaltet."));
  }

  const groups = groupMatchesByDay(payload?.matches);
  if (groups.length === 0) {
    view.append(el("p", "darts-empty", "Keine Spiele in den nächsten Tagen."));
  }
  for (const group of groups) {
    const day = el("section", "darts-day");
    day.dataset.day = group.day;
    day.append(el("h2", "darts-day-title", dayHeading(group.day, now)));
    const list = el("ul", "darts-matches");
    for (const match of group.matches) list.append(matchItem(match));
    day.append(list);
    view.append(day);
  }
  container.replaceChildren(view);
}

/** Error state with the German message; refreshing keeps running. */
export function renderDartsError(container, message) {
  const view = el("div", "darts-view");
  const box = el("div", "darts-error");
  box.append(el("p", "darts-error-title", "Tippspiel nicht verfügbar"));
  box.append(el("p", "darts-error-message", message));
  view.append(box);
  container.replaceChildren(view);
}
