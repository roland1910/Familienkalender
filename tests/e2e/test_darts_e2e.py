"""E2E tests for the darts tip game: the calendar view and the admin section.

Both /api/darts and /api/admin/darts* are mocked via Playwright route
interception — the tests must not depend on fixtures, a language model or
a push service, and they pin the frontend against the agreed contract.

The ``_e2e`` suffix keeps the module name clear of a backend test module
(pytest imports test modules by their basename).
"""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e.helpers import goto_calendar
from tests.e2e.test_admin import goto_admin

pytestmark = pytest.mark.e2e

BERLIN = ZoneInfo("Europe/Berlin")
TABLE_URL = "https://www.kicktipp.de/menzing-spickers/tabellen"
TIP_URL = "https://www.kicktipp.de/menzing-spickers/tippabgabe"


def _at(days: int, hour: int, minute: int = 0) -> str:
    day = datetime.now(BERLIN).date() + timedelta(days=days)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=BERLIN).isoformat()


def _match(key: str, start: str, **overrides) -> dict:
    return {
        "key": key,
        "start": start,
        "round": "1. Runde",
        "player1": "Luke Littler",
        "player2": "Michael van Gerwen",
        "sets_to_win": 3,
        "tip": "3:1",
        "summary": "Littler wirft konstant über 100 im Schnitt.",
        "analysed_at": _at(0, 8),
        **overrides,
    }


def _payload(matches: list[dict], **overrides) -> dict:
    return {
        "group": "menzing-spickers",
        "table_url": TABLE_URL,
        "tip_url": TIP_URL,
        "enabled": True,
        "matches": matches,
        "status": {"last_run": _at(0, 8), "error": None},
        **overrides,
    }


def _route_darts(page: Page, payload: dict) -> None:
    page.route("**/api/darts", lambda route: route.fulfill(json=payload))


def _open_darts(page: Page, server_url: str) -> None:
    goto_calendar(page, server_url)
    page.locator("#btn-mode-darts").click()
    expect(page.locator("#darts .darts-view")).to_be_visible()


# -- calendar view -----------------------------------------------------------


def test_switching_to_the_tip_game_and_back(page: Page, server_url: str) -> None:
    _route_darts(page, _payload([_match("a", _at(0, 20))]))
    _open_darts(page, server_url)

    expect(page.locator("#btn-mode-darts")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#calendar")).to_be_hidden()
    expect(page.locator("#period-title")).to_have_text("Darts-Tippspiel")
    # Calendar paging makes no sense here — the controls step aside.
    expect(page.locator("#btn-prev")).to_be_hidden()
    expect(page.locator("#btn-month")).to_be_hidden()

    page.locator("#btn-mode-calendar").click()
    expect(page.locator("#darts")).to_be_hidden()
    expect(page.locator("#calendar")).to_be_visible()


def test_the_mode_survives_a_reload(page: Page, server_url: str) -> None:
    _route_darts(page, _payload([_match("a", _at(0, 20))]))
    _open_darts(page, server_url)
    page.reload()
    expect(page.locator("#darts .darts-view")).to_be_visible()
    expect(page.locator("#btn-mode-darts")).to_have_attribute("aria-pressed", "true")


def test_the_kicktipp_links_open_in_a_new_tab(page: Page, server_url: str) -> None:
    _route_darts(page, _payload([_match("a", _at(0, 20))]))
    _open_darts(page, server_url)

    table = page.locator("#darts a.darts-link", has_text="Tabelle bei Kicktipp")
    tip = page.locator("#darts a.darts-link", has_text="Tipps eintragen")
    expect(table).to_have_attribute("href", TABLE_URL)
    expect(tip).to_have_attribute("href", TIP_URL)
    for link in (table, tip):
        expect(link).to_have_attribute("target", "_blank")
        expect(link).to_have_attribute("rel", "noopener noreferrer")
        box = link.bounding_box()
        assert box is not None
        assert box["height"] >= 44, box


def test_a_link_that_is_not_kicktipp_is_never_rendered(page: Page, server_url: str) -> None:
    _route_darts(
        page,
        _payload(
            [_match("a", _at(0, 20))],
            table_url="https://evil.example/menzing-spickers/tabellen",
            tip_url="javascript:alert(1)",
        ),
    )
    _open_darts(page, server_url)
    expect(page.locator("#darts a")).to_have_count(0)


def test_matches_are_grouped_by_day_with_the_tip(page: Page, server_url: str) -> None:
    _route_darts(
        page,
        _payload(
            [
                _match("t2", _at(1, 13, 30), player1="Gerwyn Price", player2="Rob Cross",
                       tip="1:3"),
                _match("a", _at(0, 20)),
                _match("b", _at(0, 21, 15), player1="Nathan Aspinall",
                       player2="Stephen Bunting", tip=None, summary=None),
            ]
        ),
    )
    _open_darts(page, server_url)

    days = page.locator("#darts .darts-day")
    expect(days).to_have_count(2)
    expect(days.nth(0).locator(".darts-day-title")).to_contain_text("Heute")
    expect(days.nth(1).locator(".darts-day-title")).to_contain_text("Morgen")

    today = days.nth(0).locator(".darts-match")
    expect(today).to_have_count(2)
    # In start order, with the Berlin wall-clock time.
    expect(today.nth(0).locator(".darts-time")).to_have_text("20:00")
    expect(today.nth(1).locator(".darts-time")).to_have_text("21:15")

    first = today.nth(0)
    expect(first.locator(".darts-round")).to_have_text("1. Runde")
    expect(first.locator(".darts-tip")).to_have_text("3:1")
    expect(first.locator(".darts-player-winner")).to_have_text("Luke Littler")
    expect(first.locator(".darts-summary")).to_contain_text("über 100")

    # No tip yet: a plain note instead of a score, and nobody emphasised.
    pending = today.nth(1)
    expect(pending.locator(".darts-tip")).to_have_text("Analyse folgt")
    expect(pending.locator(".darts-player-winner")).to_have_count(0)
    expect(pending.locator(".darts-summary")).to_have_count(0)

    # A tip for player 2 emphasises player 2.
    tomorrow = days.nth(1).locator(".darts-match")
    expect(tomorrow.locator(".darts-player-winner")).to_have_text("Rob Cross")


def test_the_winner_stands_out_from_the_loser(page: Page, server_url: str) -> None:
    _route_darts(page, _payload([_match("a", _at(0, 20))]))
    _open_darts(page, server_url)
    winner = page.locator(".darts-player-winner")
    loser = page.locator(".darts-player-loser")

    def color(locator) -> str:
        return locator.evaluate("el => getComputedStyle(el).color")

    assert color(winner) != color(loser)


def test_foreign_strings_are_rendered_as_text(page: Page, server_url: str) -> None:
    attack = '<img src=x onerror="window.__dartsXss=1">'
    _route_darts(
        page,
        _payload(
            [_match("x", _at(0, 20), player1=attack, round=attack, summary=attack)]
        ),
    )
    _open_darts(page, server_url)
    expect(page.locator(".darts-player").first).to_have_text(attack)
    expect(page.locator(".darts-round")).to_have_text(attack)
    expect(page.locator(".darts-summary")).to_have_text(attack)
    expect(page.locator("#darts img")).to_have_count(0)
    assert page.evaluate("() => window.__dartsXss") is None


def test_no_matches_shows_a_hint(page: Page, server_url: str) -> None:
    _route_darts(page, _payload([]))
    _open_darts(page, server_url)
    expect(page.locator(".darts-empty")).to_have_text("Keine Spiele in den nächsten Tagen.")
    expect(page.locator(".darts-day")).to_have_count(0)


def test_a_failed_analysis_is_mentioned_quietly(page: Page, server_url: str) -> None:
    _route_darts(
        page,
        _payload(
            [_match("a", _at(0, 20))],
            status={"last_run": _at(0, 8), "error": "Claude nicht erreichbar."},
        ),
    )
    _open_darts(page, server_url)
    expect(page.locator(".darts-status-error")).to_contain_text("Claude nicht erreichbar.")
    # The matches stay on screen next to it.
    expect(page.locator(".darts-match")).to_have_count(1)


def test_a_backend_error_shows_the_german_message(page: Page, server_url: str) -> None:
    page.route(
        "**/api/darts",
        lambda route: route.fulfill(
            status=502, json={"detail": "Spielplan nicht erreichbar."}
        ),
    )
    goto_calendar(page, server_url)
    page.locator("#btn-mode-darts").click()
    expect(page.locator(".darts-error")).to_contain_text("Spielplan nicht erreichbar.")


def test_the_view_fits_a_phone_without_sideways_overflow(page: Page, server_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    long_name = "Dimitri Van den Bergh-Langername"
    _route_darts(
        page,
        _payload(
            [
                _match("a", _at(0, 20), player1=long_name, player2=long_name),
                _match("b", _at(1, 13)),
            ]
        ),
    )
    _open_darts(page, server_url)
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, overflow
    for card in page.locator(".darts-match").all():
        box = card.bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= 391, box


# -- admin section -----------------------------------------------------------


def _route_admin_darts(page: Page, *, run_status: int = 202) -> dict:
    """Stateful mock of the admin endpoints; returns the recorded requests."""
    state = {
        "group": "menzing-spickers",
        "notify_service": "notify.mobile_app_iphone",
        "enabled": False,
        "api_key_set": False,
        "status": {
            "last_run": None,
            "last_fixtures": None,
            "error": None,
            "matches": 0,
            "tipped": 0,
        },
    }
    record: dict = {"puts": [], "runs": 0, "pushes": 0}

    def handle(route: Route) -> None:
        if route.request.method == "GET":
            route.fulfill(json=state)
            return
        body = json.loads(route.request.post_data or "{}")
        record["puts"].append(body)
        group = body.get("group")
        if group is not None and not group:
            route.fulfill(status=400, json={"detail": "Ungültige Kicktipp-Gruppe."})
            return
        notify = body.get("notify_service")
        if notify is not None and not notify.startswith("notify."):
            route.fulfill(status=400, json={"detail": "Ungültiger Push-Dienst."})
            return
        for field in ("group", "notify_service", "enabled"):
            if field in body:
                state[field] = body[field]
        if body.get("api_key"):
            state["api_key_set"] = True
        if body.get("clear_api_key"):
            state["api_key_set"] = False
        route.fulfill(json=state)

    def handle_run(route: Route) -> None:
        record["runs"] += 1
        if run_status == 409:
            route.fulfill(status=409, json={})
        else:
            route.fulfill(status=202, json={"started": True})

    def handle_push(route: Route) -> None:
        record["pushes"] += 1
        route.fulfill(json={"ok": True})

    page.route("**/api/admin/darts", handle)
    page.route("**/api/admin/darts/run", handle_run)
    page.route("**/api/admin/darts/test-push", handle_push)
    return record


def _goto_darts_admin(page: Page, server_url: str) -> None:
    goto_admin(page, server_url, "syncs")
    expect(page.locator("#darts-heading")).to_be_visible()
    expect(page.locator("#darts-group")).to_have_value("menzing-spickers")


class TestDartsAdmin:
    def test_the_section_shows_the_settings_and_the_hint(
        self, page: Page, server_url: str
    ) -> None:
        _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        expect(page.locator("#darts-notify")).to_have_value("notify.mobile_app_iphone")
        expect(page.locator("#darts-api-key")).to_have_attribute("type", "password")
        expect(page.locator("#darts-api-key")).to_have_value("")
        expect(page.locator("#darts-api-key")).to_have_attribute(
            "placeholder", "nicht gesetzt"
        )
        expect(page.locator("#tab-syncs")).to_contain_text("Claude Opus 5.5")
        expect(page.locator("#tab-syncs")).to_contain_text("gegen Programme geschützt")
        expect(page.locator("#darts-status")).to_have_text("Noch nie gelaufen.")
        # Without a stored key there is nothing to remove.
        expect(page.locator("#btn-darts-clear-key")).to_be_hidden()

    def test_saving_sends_the_key_once_and_never_shows_it(
        self, page: Page, server_url: str
    ) -> None:
        record = _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        secret = "sk-ant-e2e-geheim"
        page.locator("#darts-group").fill("andere-runde")
        page.locator("#darts-api-key").fill(secret)
        page.locator("#btn-darts-save").click()

        expect(page.locator("#darts-message")).to_have_text("Einstellungen gespeichert.")
        assert record["puts"][-1] == {
            "group": "andere-runde",
            "notify_service": "notify.mobile_app_iphone",
            "api_key": secret,
        }
        key = page.locator("#darts-api-key")
        expect(key).to_have_value("")
        expect(key).to_have_attribute("placeholder", "gespeichert")
        assert secret not in page.content()

        # Saving again with an empty field keeps the stored key: no api_key.
        page.locator("#btn-darts-save").click()
        expect(page.locator("#darts-message")).to_have_text("Einstellungen gespeichert.")
        assert "api_key" not in record["puts"][-1]

    def test_a_validation_error_is_shown(self, page: Page, server_url: str) -> None:
        _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        page.locator("#darts-notify").fill("iphone")
        page.locator("#btn-darts-save").click()
        message = page.locator("#darts-message")
        expect(message).to_have_text("Ungültiger Push-Dienst.")
        expect(message).to_have_class("message error-text")

    def test_the_toggle_switches_the_analysis(self, page: Page, server_url: str) -> None:
        record = _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        toggle = page.locator("#btn-darts-toggle")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(toggle).to_have_text("Analyse ist AN \u2013 ausschalten")
        assert record["puts"][-1] == {"enabled": True}

    def test_removing_the_key_takes_two_taps(self, page: Page, server_url: str) -> None:
        record = _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        page.locator("#darts-api-key").fill("sk-ant-e2e")
        page.locator("#btn-darts-save").click()
        clear = page.locator("#btn-darts-clear-key")
        expect(clear).to_be_visible()
        puts_before = len(record["puts"])

        clear.click()
        expect(clear).to_contain_text("erneut tippen")
        assert len(record["puts"]) == puts_before  # nothing sent yet

        clear.click()
        expect(page.locator("#darts-message")).to_have_text("API-Key entfernt.")
        assert record["puts"][-1] == {"clear_api_key": True}
        expect(page.locator("#darts-api-key")).to_have_attribute(
            "placeholder", "nicht gesetzt"
        )
        expect(clear).to_be_hidden()

    def test_run_and_test_push(self, page: Page, server_url: str) -> None:
        record = _route_admin_darts(page)
        _goto_darts_admin(page, server_url)
        page.locator("#btn-darts-run").click()
        expect(page.locator("#darts-message")).to_contain_text("Analyse gestartet")
        page.locator("#btn-darts-test-push").click()
        expect(page.locator("#darts-message")).to_have_text("Test-Push gesendet.")
        assert record["runs"] == 1
        assert record["pushes"] == 1

    def test_a_running_analysis_is_reported(self, page: Page, server_url: str) -> None:
        _route_admin_darts(page, run_status=409)
        _goto_darts_admin(page, server_url)
        page.locator("#btn-darts-run").click()
        expect(page.locator("#darts-message")).to_have_text("Die Analyse läuft bereits.")
