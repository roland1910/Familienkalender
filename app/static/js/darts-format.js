// Pure rules for the darts tip view (no DOM): time and day formatting,
// grouping the matches by day, reading a sets tip and deciding which player
// it backs, and the Kicktipp link check. Kept out of darts-view.js so all of
// it runs under plain `node --test`.
//
// Times are formatted in Europe/Berlin EXPLICITLY (Intl with a timeZone)
// rather than through getHours(): a match at 23:30 UTC belongs to the next
// Munich day, and the grouping must not depend on the zone the browser or
// the test runner happens to run in.

export const TIME_ZONE = "Europe/Berlin";

const WEEKDAYS = ["So", "Mo", "Di", "Mi", "Do", "Fr", "Sa"];
const DAY_KEY_PATTERN = /^(\d{4})-(\d{2})-(\d{2})$/;
const TIP_PATTERN = /^(\d{1,2}):(\d{1,2})$/;
const KICKTIPP_PREFIX = "https://www.kicktipp.de/";

const PARTS_FORMAT = new Intl.DateTimeFormat("en-CA", {
  timeZone: TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

// Berlin wall-clock parts of a moment, or null when it is unreadable.
function berlinParts(value) {
  if (typeof value !== "string" && !(value instanceof Date)) return null;
  const moment = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(moment.getTime())) return null;
  const parts = {};
  for (const { type, value: part } of PARTS_FORMAT.formatToParts(moment)) {
    parts[type] = part;
  }
  return parts;
}

/** "HH:MM" in Berlin time for an ISO timestamp, "" when unreadable. */
export function formatMatchTime(iso) {
  const parts = berlinParts(iso);
  return parts === null ? "" : `${parts.hour}:${parts.minute}`;
}

/** The Berlin calendar day ("YYYY-MM-DD") of a moment, "" when unreadable. */
export function localDayKey(value) {
  const parts = berlinParts(value);
  return parts === null ? "" : `${parts.year}-${parts.month}-${parts.day}`;
}

// A day key as a UTC-noon Date — only used for day arithmetic and the
// weekday, both of which are zone-free once the key is fixed. Returns null
// for a key that is not a real date (2026-13-45).
function dayFromKey(key) {
  const found = typeof key === "string" ? DAY_KEY_PATTERN.exec(key) : null;
  if (found === null) return null;
  const [year, month, day] = found.slice(1).map(Number);
  const date = new Date(Date.UTC(year, month - 1, day, 12));
  if (date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) return null;
  return date;
}

/**
 * Heading for one day of matches: "Heute, Fr 11.12.", "Morgen, …",
 * "Gestern, …" or just "Mo 14.12.". `now` decides what "today" is, taken
 * as the Berlin day.
 */
export function dayHeading(key, now = new Date()) {
  const day = dayFromKey(key);
  const today = dayFromKey(localDayKey(now));
  if (day === null) return "";
  const dd = String(day.getUTCDate()).padStart(2, "0");
  const mm = String(day.getUTCMonth() + 1).padStart(2, "0");
  const label = `${WEEKDAYS[day.getUTCDay()]} ${dd}.${mm}.`;
  if (today === null) return label;
  const diff = Math.round((day - today) / 86400000);
  if (diff === 0) return `Heute, ${label}`;
  if (diff === 1) return `Morgen, ${label}`;
  if (diff === -1) return `Gestern, ${label}`;
  return label;
}

/**
 * The matches grouped by their Berlin day, days and matches in start order:
 * `[{day: "YYYY-MM-DD", matches: [...]}, …]`. Entries without a readable
 * start are dropped — a match with no date cannot be placed on a day.
 */
export function groupMatchesByDay(matches) {
  if (!Array.isArray(matches)) return [];
  const dated = [];
  for (const entry of matches) {
    if (entry === null || typeof entry !== "object") continue;
    const time = new Date(entry.start).getTime();
    const day = localDayKey(entry.start);
    if (Number.isNaN(time) || day === "") continue;
    dated.push({ entry, time, day });
  }
  dated.sort((a, b) => a.time - b.time);
  const groups = [];
  for (const { entry, day } of dated) {
    const last = groups.at(-1);
    if (last !== undefined && last.day === day) last.matches.push(entry);
    else groups.push({ day, matches: [entry] });
  }
  return groups;
}

/** A tip "3:1" as `{player1: 3, player2: 1}`, or null if it is no score. */
export function parseTip(tip) {
  if (typeof tip !== "string") return null;
  const found = TIP_PATTERN.exec(tip.trim());
  if (found === null) return null;
  return { player1: Number(found[1]), player2: Number(found[2]) };
}

/** The tip as display text ("3:1"), "" when there is no usable tip. */
export function tipLabel(tip) {
  const score = parseTip(tip);
  return score === null ? "" : `${score.player1}:${score.player2}`;
}

/** "player1" / "player2" for the side the tip backs, null if none. */
export function predictedWinner(match) {
  const score = parseTip(match?.tip);
  if (score === null || score.player1 === score.player2) return null;
  return score.player1 > score.player2 ? "player1" : "player2";
}

/** Name of the player the tip backs, "" if there is none. */
export function winnerName(match) {
  const side = predictedWinner(match);
  if (side === null) return "";
  const name = match[side];
  return typeof name === "string" ? name : "";
}

/**
 * Whether a link may be put on the page as an href: only https links on
 * www.kicktipp.de. The prefix check alone is not enough — a parsed origin
 * comparison also catches `https://www.kicktipp.de@evil.example/`.
 */
export function isKicktippUrl(url) {
  if (typeof url !== "string" || !url.startsWith(KICKTIPP_PREFIX)) return false;
  try {
    const parsed = new URL(url);
    return (
      parsed.origin === "https://www.kicktipp.de" &&
      parsed.username === "" &&
      parsed.password === ""
    );
  } catch {
    return false;
  }
}
