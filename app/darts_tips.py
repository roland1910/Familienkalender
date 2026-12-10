"""Darts tip assistant for the Kicktipp group (PDC World Championship).

What it does, run by a background loop every few minutes:

1. **Fixtures:** asks Claude (with web search) for the matches of the PDC
   World Darts Championship in the next days — pairing, round, sets to win
   and the start of the session the match is played in. Refreshed every
   ``FIXTURE_INTERVAL_SECONDS``; a failed refresh keeps the known matches.
2. **Analysis:** every match starting within ``ANALYSE_AHEAD_HOURS`` that has
   no tip yet gets one Claude Opus 5.5 analysis (effort ``high``, web search)
   that ends in a set score. Each analysis is paid for exactly once: the tip
   is stored and survives every later fixture refresh.
3. **Push:** new tips go out as ONE digest to the configured Home Assistant
   notify service; shortly before a session starts a second push reminds to
   enter the tips. Tapping either opens Kicktipp's tip page.

Why the user still enters the tips himself: Kicktipp's login is protected by
Cloudflare Turnstile against automated programs, and this add-on does not
circumvent that. So there is no Kicktipp login here, no stored Kicktipp
password and no scraping of pages behind the login — only links.

The group's rules ask members to tip without AI support; Roland cleared the
assistant with his group (decision of 2026-12-11).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import require_admin
from app.models import LOCAL_TZ as BERLIN
from app.models import DartsMatch
from app.power import create_client as create_ha_client
from app.storage import Storage, get_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/darts")
admin_router = APIRouter(prefix="/api/admin/darts", dependencies=[Depends(require_admin)])

MODEL = "claude-opus-5-5"
EFFORT = "high"
MAX_TOKENS = 16000
REQUEST_TIMEOUT_SECONDS = 900
MAX_PAUSE_RESUMES = 4
WEB_SEARCH_TOOL = {"type": "web_search_20260318", "name": "web_search", "max_uses": 8}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

FIXTURE_INTERVAL_SECONDS = 3 * 3600
FIXTURE_WINDOW_DAYS = 3
ANALYSE_AHEAD_HOURS = 36
MAX_ANALYSES_PER_RUN = 12
REMIND_BEFORE_MINUTES = 90
LOOP_INTERVAL_SECONDS = 600

MAX_NAME_LENGTH = 80
MAX_ROUND_LENGTH = 40
MAX_SUMMARY_LENGTH = 600
MAX_ERROR_LENGTH = 300
SETS_TO_WIN = (3, 4, 5, 6, 7)

KICKTIPP_BASE = "https://www.kicktipp.de/"
DEFAULT_GROUP = "menzing-spickers"
DEFAULT_NOTIFY_SERVICE = "notify.mobile_app_iphone"
_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SERVICE_RE = re.compile(r"^notify\.[a-z0-9_]+$")

API_KEY_KEY = "anthropic_api_key"
GROUP_KEY = "kicktipp_group"
NOTIFY_KEY = "darts_notify_service"
ENABLED_KEY = "darts_tips_enabled"
STATUS_KEY = "darts_tips_status"

RUN_LOCK = asyncio.Lock()
# Between the two player names, in pushes and error messages.
VERSUS = " \N{EN DASH} "


class DartsError(Exception):
    """A fixture fetch, analysis or push failed (German message)."""


@dataclass(frozen=True, slots=True)
class Fixture:
    start: datetime
    round_name: str
    player1: str
    player2: str
    sets_to_win: int


@dataclass(frozen=True, slots=True)
class Tip:
    sets_p1: int
    sets_p2: int
    summary: str


class Analyst(Protocol):
    async def fixtures_for(self, now: datetime) -> list[Fixture]: ...

    async def tip_for(self, match: DartsMatch) -> Tip: ...


class Notifier(Protocol):
    async def __call__(self, service: str, title: str, message: str, url: str) -> None: ...


# --- configuration ---------------------------------------------------------


def get_config(storage: Storage) -> dict:
    """Public configuration. The API key is reported as set/unset only."""
    group = storage.get_setting(GROUP_KEY) or DEFAULT_GROUP
    if not _GROUP_RE.fullmatch(group):
        group = DEFAULT_GROUP
    service = storage.get_setting(NOTIFY_KEY) or DEFAULT_NOTIFY_SERVICE
    if not _SERVICE_RE.fullmatch(service):
        service = DEFAULT_NOTIFY_SERVICE
    return {
        "group": group,
        "notify_service": service,
        "enabled": storage.get_setting(ENABLED_KEY) != "off",
        "api_key_set": bool(storage.get_setting(API_KEY_KEY)),
    }


def set_config(
    storage: Storage,
    *,
    group: str | None = None,
    notify_service: str | None = None,
    enabled: bool | None = None,
) -> None:
    if group is not None:
        if not _GROUP_RE.fullmatch(group):
            raise ValueError("Ungültiger Kicktipp-Gruppenname (nur a-z, 0-9 und -).")
        storage.set_setting(GROUP_KEY, group)
    if notify_service is not None:
        if not _SERVICE_RE.fullmatch(notify_service):
            raise ValueError("Ungültiger Push-Dienst (Form: notify.name).")
        storage.set_setting(NOTIFY_KEY, notify_service)
    if enabled is not None:
        storage.set_setting(ENABLED_KEY, "on" if enabled else "off")


def set_api_key(storage: Storage, key: str) -> None:
    key = key.strip()
    if not key or len(key) > 300 or any(ch.isspace() for ch in key):
        raise ValueError("Ungültiger API-Key.")
    storage.set_setting(API_KEY_KEY, key)


def clear_api_key(storage: Storage) -> None:
    storage.set_setting(API_KEY_KEY, "")


def kicktipp_urls(group: str) -> dict:
    return {
        "table_url": f"{KICKTIPP_BASE}{group}/tabellen",
        "tip_url": f"{KICKTIPP_BASE}{group}/tippabgabe",
    }


def get_status(storage: Storage) -> dict:
    raw = storage.get_setting(STATUS_KEY)
    try:
        status = json.loads(raw) if raw else {}
    except ValueError:
        status = {}
    if not isinstance(status, dict):
        status = {}
    return {
        "last_run": status.get("last_run"),
        "last_fixtures": status.get("last_fixtures"),
        "error": status.get("error"),
        "matches": status.get("matches", 0),
        "tipped": status.get("tipped", 0),
    }


def _set_status(storage: Storage, **changes: Any) -> None:
    status = get_status(storage)
    status.update(changes)
    storage.set_setting(STATUS_KEY, json.dumps(status))


def _sanitize(message: str) -> str:
    return " ".join(str(message).split())[:MAX_ERROR_LENGTH]


# --- parsing ----------------------------------------------------------------


def _normalize_name(name: str) -> str:
    folded = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(folded.split())


def match_key(start: datetime, player1: str, player2: str) -> str:
    day = start.astimezone(BERLIN).date().isoformat()
    names = sorted((_normalize_name(player1), _normalize_name(player2)))
    return f"{day}|{names[0]}|{names[1]}"


def _clean_text(value: object, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > max_length:
        return None
    return text


def parse_fixtures(payload: object, now: datetime) -> list[Fixture]:
    """Validated fixtures from Claude's JSON; broken entries are skipped."""
    if not isinstance(payload, dict) or not isinstance(payload.get("matches"), list):
        return []
    earliest = now - timedelta(hours=12)
    latest = now + timedelta(days=FIXTURE_WINDOW_DAYS + 1)
    fixtures: list[Fixture] = []
    skipped = 0
    for entry in payload["matches"]:
        fixture = _parse_fixture(entry, earliest, latest)
        if fixture is None:
            skipped += 1
        else:
            fixtures.append(fixture)
    if skipped:
        logger.info("Skipped %d unusable darts fixtures", skipped)
    return fixtures


def _parse_fixture(entry: object, earliest: datetime, latest: datetime) -> Fixture | None:
    if not isinstance(entry, dict):
        return None
    player1 = _clean_text(entry.get("player1"), MAX_NAME_LENGTH)
    player2 = _clean_text(entry.get("player2"), MAX_NAME_LENGTH)
    round_name = _clean_text(entry.get("round"), MAX_ROUND_LENGTH) or "WM"
    sets = entry.get("sets_to_win")
    raw_start = entry.get("start")
    if not player1 or not player2 or _normalize_name(player1) == _normalize_name(player2):
        return None
    if type(sets) is not int or sets not in SETS_TO_WIN or not isinstance(raw_start, str):
        return None
    try:
        start = datetime.fromisoformat(raw_start)
    except ValueError:
        return None
    if start.tzinfo is None:
        return None
    start = start.astimezone(UTC)
    if not earliest <= start <= latest:
        return None
    return Fixture(start, round_name, player1, player2, sets)


def parse_tip(payload: object, sets_to_win: int) -> Tip:
    """A validated set score; raises DartsError for impossible results."""
    if not isinstance(payload, dict):
        raise DartsError("Analyse lieferte kein Ergebnis.")
    winner = payload.get("winner")
    loser_sets = payload.get("loser_sets")
    if type(winner) is not int or winner not in (1, 2):
        raise DartsError("Analyse lieferte keinen gültigen Sieger.")
    if type(loser_sets) is not int or not 0 <= loser_sets < sets_to_win:
        raise DartsError("Analyse lieferte ein unmögliches Satzergebnis.")
    summary = payload.get("summary")
    summary = " ".join(summary.split()) if isinstance(summary, str) else ""
    summary = summary[:MAX_SUMMARY_LENGTH]
    if winner == 1:
        return Tip(sets_to_win, loser_sets, summary)
    return Tip(loser_sets, sets_to_win, summary)


def extract_json(text: str) -> object:
    """The last JSON object in a reply (Claude may write prose before it)."""
    decoder = json.JSONDecoder()
    found: object = None
    index = text.find("{")
    while index != -1:
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict):
            found = value
        index = text.find("{", end)
    if found is None:
        raise DartsError("Antwort enthielt kein lesbares JSON.")
    return found


# --- Claude -----------------------------------------------------------------

_FIXTURE_PROMPT = """\
Heute ist {today} (Zeitzone Europe/Berlin). Recherchiere mit der Websuche den \
offiziellen Spielplan (Order of Play) der PDC World Darts Championship 2026/27 \
(Alexandra Palace). Liste ALLE Spiele, die von heute bis einschließlich {last_day} \
angesetzt sind, und — falls schon bekannt — die Paarungen dieser Tage.

Regeln:
- "start" ist der Beginn der SESSION (Nachmittag oder Abend), in der das Spiel \
läuft, als ISO-8601 mit Zeitzonen-Offset (z. B. 2026-12-11T20:00:00+01:00).
- "sets_to_win": 1. und 2. Runde 3, 3. und 4. Runde 4, Viertelfinale 5, \
Halbfinale 6, Finale 7.
- "round" auf Deutsch, z. B. "1. Runde", "Viertelfinale".
- Nur Spiele mit feststehenden Spielern, keine Platzhalter wie "Sieger Spiel 12".
- Erfinde nichts. Wenn ein Tag noch nicht angesetzt ist, lass ihn weg.

Antworte zum Schluss ausschließlich mit einem JSON-Objekt dieser Form:
{{"matches": [{{"start": "...", "round": "...", "player1": "...", \
"player2": "...", "sets_to_win": 3}}]}}
"""

_TIP_PROMPT = """\
Analysiere das Spiel der PDC World Darts Championship 2026/27:
{player1} gegen {player2} ({round}, Best of {best_of} Sätze, {sets} Sätze zum Sieg), \
Session-Beginn {start} (Europe/Berlin).

Recherchiere mit der Websuche aktuelle Form (Averages, Checkout-Quote, letzte \
Turniere), Bilanz gegeneinander, WM-Erfahrung, Wettquoten und Auffälligkeiten \
(Verletzung, Bühnenerfahrung, Ally-Pally-Atmosphäre). Ziel ist das Kicktipp-Tippspiel: \
richtiger Sieger bringt 2 Punkte, exaktes Satzergebnis 4 Punkte. Wähle deshalb \
den wahrscheinlichsten Sieger und dazu das wahrscheinlichste exakte Satzergebnis.

Antworte zum Schluss ausschließlich mit einem JSON-Objekt:
{{"winner": 1 oder 2 (1 = {player1}, 2 = {player2}), \
"loser_sets": Sätze des Verlierers (0 bis {max_loser}), \
"summary": "Begründung auf Deutsch, höchstens drei Sätze"}}
"""


class ClaudeAnalyst:
    """Fixtures and tips via Claude Opus 5.5 with web search."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    def from_key(cls, api_key: str) -> ClaudeAnalyst:
        import anthropic  # deferred: only the background loop needs it

        return cls(
            anthropic.AsyncAnthropic(
                api_key=api_key, timeout=REQUEST_TIMEOUT_SECONDS, max_retries=2
            )
        )

    async def _ask(self, prompt: str) -> object:
        messages: list[dict] = [{"role": "user", "content": prompt}]
        for _ in range(MAX_PAUSE_RESUMES + 1):
            response = await self._client.beta.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": EFFORT},
                tools=[WEB_SEARCH_TOOL],
                messages=messages,
            )
            if response.stop_reason == "refusal":
                raise DartsError("Claude hat die Analyse abgelehnt.")
            if response.stop_reason != "pause_turn":
                break
            # Server-side tool loop hit its limit: send the turn back unchanged.
            messages = [*messages, {"role": "assistant", "content": response.content}]
        else:
            raise DartsError("Analyse wurde nicht fertig.")
        if response.stop_reason == "max_tokens":
            raise DartsError("Analyse zu lang (max_tokens).")
        text = "\n".join(
            block.text for block in response.content if getattr(block, "type", "") == "text"
        )
        return extract_json(text)

    async def fixtures_for(self, now: datetime) -> list[Fixture]:
        today = now.astimezone(BERLIN).date()
        prompt = _FIXTURE_PROMPT.format(
            today=today.isoformat(),
            last_day=(today + timedelta(days=FIXTURE_WINDOW_DAYS - 1)).isoformat(),
        )
        payload = await self._ask(prompt)
        fixtures = parse_fixtures(payload, now)
        if not fixtures and isinstance(payload, dict) and payload.get("matches"):
            raise DartsError("Spielplan enthielt keine verwertbaren Spiele.")
        return fixtures

    async def tip_for(self, match: DartsMatch) -> Tip:
        prompt = _TIP_PROMPT.format(
            player1=match.player1,
            player2=match.player2,
            round=match.round_name,
            sets=match.sets_to_win,
            best_of=2 * match.sets_to_win - 1,
            max_loser=match.sets_to_win - 1,
            start=match.start.astimezone(BERLIN).strftime("%d.%m.%Y %H:%M"),
        )
        return parse_tip(await self._ask(prompt), match.sets_to_win)


# --- Home Assistant push ------------------------------------------------------


async def ha_notify(service: str, title: str, message: str, url: str) -> None:
    if not _SERVICE_RE.fullmatch(service):
        raise DartsError("Ungültiger Push-Dienst.")
    name = service.split(".", 1)[1]
    body = {"title": title, "message": message, "data": {"url": url, "clickAction": url}}
    try:
        async with create_ha_client() as client:
            response = await client.post(f"services/notify/{name}", json=body)
    except httpx.HTTPError as exc:
        raise DartsError("Home Assistant nicht erreichbar.") from exc
    if response.status_code >= 400:
        raise DartsError(f"Push fehlgeschlagen (HTTP {response.status_code}).")


# --- the run ------------------------------------------------------------------


def _describe(exc: Exception) -> str:
    """Short reason for the admin status line.

    The Claude API explains its refusals in plain words ("credit balance is
    too low") — that is the actionable part, so it is kept (shortened); other
    exceptions only show their type, never a payload.
    """
    message = getattr(exc, "message", None)
    if isinstance(message, str) and getattr(exc, "status_code", None):
        return f"Claude-API {exc.status_code}: {_sanitize(message)[:160]}"
    return type(exc).__name__


def _tip_line(match: DartsMatch) -> str:
    return f"{match.player1}{VERSUS}{match.player2} {match.tip_p1}:{match.tip_p2}"


def _fixtures_due(storage: Storage, now: datetime, force: bool) -> bool:
    if force:
        return True
    last = get_status(storage)["last_fixtures"]
    if not last:
        return True
    try:
        return (now - datetime.fromisoformat(last)).total_seconds() > FIXTURE_INTERVAL_SECONDS
    except ValueError:
        return True


async def run_darts_tips(
    storage: Storage,
    *,
    now: datetime,
    analyst: Analyst | None = None,
    notifier: Notifier = ha_notify,
    force_fixtures: bool = False,
) -> None:
    """One pass: fixtures (if due), analyses, digest push, reminders."""
    config = get_config(storage)
    if not config["enabled"]:
        return
    errors: list[str] = []
    key = storage.get_setting(API_KEY_KEY)
    if not key:
        _set_status(storage, last_run=now.isoformat(), error="Kein API-Key hinterlegt.")
        return
    if analyst is None:
        analyst = ClaudeAnalyst.from_key(key)

    if _fixtures_due(storage, now, force_fixtures):
        try:
            fixtures = await analyst.fixtures_for(now)
        except DartsError as exc:
            errors.append(str(exc))
        except Exception as exc:
            logger.exception("Darts fixture fetch failed")
            errors.append(f"Spielplan nicht abrufbar ({_describe(exc)}).")
        else:
            storage.upsert_darts_fixtures(
                [
                    DartsMatch(
                        key=match_key(f.start, f.player1, f.player2),
                        start=f.start,
                        round_name=f.round_name,
                        player1=f.player1,
                        player2=f.player2,
                        sets_to_win=f.sets_to_win,
                    )
                    for f in fixtures
                ]
            )
            _set_status(storage, last_fixtures=now.isoformat())

    upcoming = storage.get_darts_matches(now, now + timedelta(hours=ANALYSE_AHEAD_HOURS))
    for match in [m for m in upcoming if m.tip_p1 is None][:MAX_ANALYSES_PER_RUN]:
        try:
            tip = await analyst.tip_for(match)
        except DartsError as exc:
            errors.append(f"{match.player1}{VERSUS}{match.player2}: {exc}")
            continue
        except Exception as exc:
            logger.exception("Darts analysis failed")
            errors.append(f"{match.player1}{VERSUS}{match.player2}: {_describe(exc)}")
            continue
        storage.set_darts_tip(match.key, tip.sets_p1, tip.sets_p2, tip.summary, now)

    urls = kicktipp_urls(config["group"])
    service = config["notify_service"]
    window = storage.get_darts_matches(now - timedelta(hours=1), now + timedelta(days=4))
    fresh = [m for m in window if m.tip_p1 is not None and m.notified_at is None and m.start > now]
    if fresh:
        message = "\n".join(_tip_line(m) for m in fresh)
        try:
            await notifier(service, "🎯 Neue Darts-Tipps", message, urls["tip_url"])
        except Exception as exc:
            errors.append(f"Push: {exc}")
        else:
            storage.mark_darts_matches("notified_at", [m.key for m in fresh], now)

    remind_until = now + timedelta(minutes=REMIND_BEFORE_MINUTES)
    due = [
        m
        for m in window
        if m.tip_p1 is not None and m.reminded_at is None and now < m.start <= remind_until
    ]
    if due:
        first = min(m.start for m in due).astimezone(BERLIN).strftime("%H:%M")
        message = "\n".join(_tip_line(m) for m in due)
        try:
            title = f"Tipps jetzt eintragen (ab {first})"
            await notifier(service, title, message, urls["tip_url"])
        except Exception as exc:
            errors.append(f"Push: {exc}")
        else:
            storage.mark_darts_matches("reminded_at", [m.key for m in due], now)

    known = storage.get_darts_matches(now - timedelta(days=1), now + timedelta(days=4))
    _set_status(
        storage,
        last_run=now.isoformat(),
        error=_sanitize("; ".join(errors)) if errors else None,
        matches=len(known),
        tipped=sum(1 for m in known if m.tip_p1 is not None),
    )


async def run_locked(storage: Storage, *, force_fixtures: bool = False) -> bool:
    """Run once unless a run is already in progress; returns whether it ran."""
    if RUN_LOCK.locked():
        return False
    async with RUN_LOCK:
        await run_darts_tips(storage, now=datetime.now(UTC), force_fixtures=force_fixtures)
    return True


def periodic_enabled() -> bool:
    """Background loop only with DARTS_TIPS=1 (set by run.sh), like the scans."""
    return os.environ.get("DARTS_TIPS") == "1"


async def periodic_darts_tips(storage: Storage) -> None:
    while True:
        try:
            await run_locked(storage)
        except Exception:
            logger.exception("Darts tip run failed")
        await asyncio.sleep(LOOP_INTERVAL_SECONDS)


# --- public API -------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(BERLIN).isoformat() if value else None


@router.get("")
async def get_darts() -> dict:
    storage = get_storage()
    config = get_config(storage)
    now = datetime.now(UTC)
    matches = storage.get_darts_matches(now - timedelta(days=1), now + timedelta(days=4))
    status = get_status(storage)
    return {
        "group": config["group"],
        **kicktipp_urls(config["group"]),
        "enabled": config["enabled"],
        "matches": [
            {
                "key": m.key,
                "start": _iso(m.start),
                "round": m.round_name,
                "player1": m.player1,
                "player2": m.player2,
                "sets_to_win": m.sets_to_win,
                "tip": f"{m.tip_p1}:{m.tip_p2}" if m.tip_p1 is not None else None,
                "summary": m.summary,
                "analysed_at": _iso(m.analysed_at),
            }
            for m in matches
        ],
        "status": {"last_run": status["last_run"], "error": status["error"]},
    }


# --- admin API ----------------------------------------------------------------


class DartsSettingsUpdate(BaseModel):
    group: str | None = None
    notify_service: str | None = None
    enabled: bool | None = None
    api_key: str | None = None
    clear_api_key: bool = False


def _admin_payload(storage: Storage) -> dict:
    return {**get_config(storage), "status": get_status(storage)}


@admin_router.get("")
async def get_darts_admin() -> dict:
    return _admin_payload(get_storage())


@admin_router.put("")
async def put_darts_admin(update: DartsSettingsUpdate) -> dict:
    storage = get_storage()
    try:
        set_config(
            storage,
            group=update.group,
            notify_service=update.notify_service,
            enabled=update.enabled,
        )
        if update.clear_api_key:
            clear_api_key(storage)
        elif update.api_key:
            set_api_key(storage, update.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _admin_payload(storage)


_background: set[asyncio.Task] = set()


@admin_router.post("/run", status_code=202)
async def post_darts_run() -> dict:
    if RUN_LOCK.locked():
        raise HTTPException(status_code=409, detail="Analyse läuft bereits.")
    task = asyncio.create_task(run_locked(get_storage(), force_fixtures=True))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"started": True}


@admin_router.post("/test-push")
async def post_darts_test_push() -> dict:
    config = get_config(get_storage())
    try:
        await ha_notify(
            config["notify_service"],
            "🎯 Test vom Familienkalender",
            "So kommen die Darts-Tipps an.",
            kicktipp_urls(config["group"])["tip_url"],
        )
    except DartsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}
