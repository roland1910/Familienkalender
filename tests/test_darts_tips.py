"""Tests for the darts tip assistant (app/darts_tips.py).

Every Claude and Home Assistant call is faked — no test touches the network.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import darts_tips
from app.darts_tips import (
    DartsError,
    Fixture,
    Tip,
    match_key,
    parse_fixtures,
    parse_tip,
    run_darts_tips,
)
from app.storage import Storage

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


@pytest.fixture
def storage(tmp_path):
    return Storage(tmp_path / "test.db")


def _configure(storage: Storage, **overrides) -> None:
    darts_tips.set_config(
        storage,
        enabled=overrides.get("enabled", True),
        group=overrides.get("group", "menzing-spickers"),
        notify_service=overrides.get("notify_service", "notify.mobile_app_iphone"),
    )
    if overrides.get("api_key", "sk-ant-test") is not None:
        darts_tips.set_api_key(storage, overrides.get("api_key", "sk-ant-test"))


def _fixture(p1="Luke Littler", p2="Christian Kist", hours=10, sets=3, rnd="1. Runde"):
    return Fixture(
        start=NOW + timedelta(hours=hours),
        round_name=rnd,
        player1=p1,
        player2=p2,
        sets_to_win=sets,
    )


class FakeAnalyst:
    """Stands in for the Claude client: fixtures plus one tip per match."""

    def __init__(self, fixtures, tips=None, fail_tips=()):
        self.fixtures = fixtures
        self.tips = tips or {}
        self.fail_tips = set(fail_tips)
        self.fixture_calls = 0
        self.tip_calls: list[str] = []

    async def fixtures_for(self, now):
        self.fixture_calls += 1
        return list(self.fixtures)

    async def tip_for(self, match):
        self.tip_calls.append(match.player1)
        if match.player1 in self.fail_tips:
            raise DartsError("Analyse fehlgeschlagen")
        return self.tips.get(match.player1, Tip(3, 1, "Klarer Favorit."))


class FakeNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    async def __call__(self, service, title, message, url):
        self.sent.append((service, title, message, url))


async def _run(storage, analyst, notifier, now=NOW, force=False):
    return await run_darts_tips(
        storage, now=now, analyst=analyst, notifier=notifier, force_fixtures=force
    )


class TestMatchKey:
    def test_is_independent_of_player_order_and_case(self):
        start = NOW
        assert match_key(start, "Luke Littler", "Christian Kist") == match_key(
            start, "christian  kist", "LUKE LITTLER"
        )

    def test_uses_the_local_date(self):
        # 23:30 UTC on the 11th is already the 12th in Berlin.
        late = datetime(2026, 12, 11, 23, 30, tzinfo=UTC)
        assert match_key(late, "A", "B").startswith("2026-12-12|")


class TestParseFixtures:
    def _payload(self, **match):
        base = {
            "start": "2026-12-11T20:00:00+01:00",
            "round": "1. Runde",
            "player1": "Luke Littler",
            "player2": "Christian Kist",
            "sets_to_win": 3,
        }
        base.update(match)
        return {"matches": [base]}

    def test_reads_a_valid_match(self):
        fixtures = parse_fixtures(self._payload(), NOW)
        assert len(fixtures) == 1
        assert fixtures[0].start == datetime(2026, 12, 11, 19, 0, tzinfo=UTC)
        assert fixtures[0].sets_to_win == 3

    @pytest.mark.parametrize(
        "bad",
        [
            {"start": "kein Datum"},
            {"start": "2026-12-11T20:00:00"},  # no offset
            {"player1": ""},
            {"player2": "x" * 200},
            {"sets_to_win": 9},
            {"sets_to_win": "3"},
            {"player1": "Kist", "player2": "kist"},
            {"start": "2027-03-01T20:00:00+01:00"},  # far outside the window
        ],
    )
    def test_skips_broken_entries(self, bad):
        assert parse_fixtures(self._payload(**bad), NOW) == []

    def test_a_non_list_payload_is_empty(self):
        assert parse_fixtures({"matches": "nope"}, NOW) == []
        assert parse_fixtures("nope", NOW) == []


class TestParseTip:
    def test_reads_a_tip_for_player_one(self):
        tip = parse_tip({"winner": 1, "loser_sets": 1, "summary": "Form."}, sets_to_win=3)
        assert (tip.sets_p1, tip.sets_p2) == (3, 1)

    def test_reads_a_tip_for_player_two(self):
        tip = parse_tip({"winner": 2, "loser_sets": 2, "summary": "x"}, sets_to_win=4)
        assert (tip.sets_p1, tip.sets_p2) == (2, 4)

    @pytest.mark.parametrize(
        "bad",
        [
            {"winner": 3, "loser_sets": 1, "summary": ""},
            {"winner": 1, "loser_sets": 3, "summary": ""},  # loser cannot reach 3
            {"winner": 1, "loser_sets": -1, "summary": ""},
            {"winner": "1", "loser_sets": 1, "summary": ""},
        ],
    )
    def test_rejects_impossible_scores(self, bad):
        with pytest.raises(DartsError):
            parse_tip(bad, sets_to_win=3)

    def test_clamps_a_long_summary(self):
        tip = parse_tip({"winner": 1, "loser_sets": 0, "summary": "a" * 5000}, 3)
        assert len(tip.summary) <= darts_tips.MAX_SUMMARY_LENGTH


class TestRun:
    @pytest.mark.anyio
    async def test_disabled_does_nothing(self, storage):
        _configure(storage, enabled=False)
        analyst, notifier = FakeAnalyst([_fixture()]), FakeNotifier()
        await _run(storage, analyst, notifier)
        assert analyst.fixture_calls == 0
        assert notifier.sent == []

    @pytest.mark.anyio
    async def test_without_api_key_reports_an_error(self, storage):
        _configure(storage, api_key=None)
        await _run(storage, FakeAnalyst([_fixture()]), FakeNotifier())
        assert "API-Key" in darts_tips.get_status(storage)["error"]

    @pytest.mark.anyio
    async def test_analyses_and_pushes_one_digest(self, storage):
        _configure(storage)
        analyst = FakeAnalyst([_fixture(), _fixture("Gerwyn Price", "Max Hopp", hours=11)])
        notifier = FakeNotifier()
        await _run(storage, analyst, notifier)

        matches = storage.get_darts_matches(NOW - timedelta(days=1), NOW + timedelta(days=3))
        assert [(m.tip_p1, m.tip_p2) for m in matches] == [(3, 1), (3, 1)]
        assert len(notifier.sent) == 1
        service, _title, message, url = notifier.sent[0]
        assert service == "notify.mobile_app_iphone"
        assert "Luke Littler \N{EN DASH} Christian Kist 3:1" in message
        assert "Gerwyn Price \N{EN DASH} Max Hopp 3:1" in message
        assert url == "https://www.kicktipp.de/menzing-spickers/tippabgabe"

    @pytest.mark.anyio
    async def test_a_second_run_neither_reanalyses_nor_repushes(self, storage):
        _configure(storage)
        analyst, notifier = FakeAnalyst([_fixture()]), FakeNotifier()
        await _run(storage, analyst, notifier)
        await _run(storage, analyst, notifier, now=NOW + timedelta(minutes=10))
        assert analyst.tip_calls == ["Luke Littler"]
        assert len(notifier.sent) == 1
        # Fixtures are not re-fetched within the interval either.
        assert analyst.fixture_calls == 1

    @pytest.mark.anyio
    async def test_fixtures_refresh_after_the_interval(self, storage):
        _configure(storage)
        analyst = FakeAnalyst([_fixture()])
        await _run(storage, analyst, FakeNotifier())
        later = NOW + timedelta(seconds=darts_tips.FIXTURE_INTERVAL_SECONDS + 1)
        await _run(storage, analyst, FakeNotifier(), now=later)
        assert analyst.fixture_calls == 2

    @pytest.mark.anyio
    async def test_matches_too_far_ahead_wait(self, storage):
        _configure(storage)
        far = _fixture(hours=darts_tips.ANALYSE_AHEAD_HOURS + 5)
        analyst = FakeAnalyst([far])
        await _run(storage, analyst, FakeNotifier())
        assert analyst.tip_calls == []

    @pytest.mark.anyio
    async def test_started_matches_are_never_analysed(self, storage):
        _configure(storage)
        analyst = FakeAnalyst([_fixture(hours=-1)])
        await _run(storage, analyst, FakeNotifier())
        assert analyst.tip_calls == []

    @pytest.mark.anyio
    async def test_a_failed_analysis_does_not_stop_the_others(self, storage):
        _configure(storage)
        analyst = FakeAnalyst(
            [_fixture(), _fixture("Gerwyn Price", "Max Hopp")], fail_tips={"Luke Littler"}
        )
        notifier = FakeNotifier()
        await _run(storage, analyst, notifier)
        tipped = [m for m in storage.get_darts_matches(NOW, NOW + timedelta(days=2)) if m.tip_p1]
        assert [m.player1 for m in tipped] == ["Gerwyn Price"]
        assert len(notifier.sent) == 1
        assert darts_tips.get_status(storage)["error"]

    @pytest.mark.anyio
    async def test_a_failed_fixture_fetch_keeps_the_known_matches(self, storage):
        _configure(storage)
        await _run(storage, FakeAnalyst([_fixture()]), FakeNotifier())

        class Broken(FakeAnalyst):
            async def fixtures_for(self, now):
                raise DartsError("Spielplan nicht lesbar")

        later = NOW + timedelta(seconds=darts_tips.FIXTURE_INTERVAL_SECONDS + 1)
        await _run(storage, Broken([]), FakeNotifier(), now=later)
        assert len(storage.get_darts_matches(NOW, NOW + timedelta(days=2))) == 1
        assert "Spielplan" in darts_tips.get_status(storage)["error"]

    @pytest.mark.anyio
    async def test_an_api_error_message_reaches_the_status(self, storage):
        _configure(storage)

        class ApiError(Exception):
            status_code = 400
            message = "Your credit balance is too low"

        class Broke(FakeAnalyst):
            async def fixtures_for(self, now):
                raise ApiError("x")

        await _run(storage, Broke([]), FakeNotifier())
        assert "credit balance is too low" in darts_tips.get_status(storage)["error"]

    @pytest.mark.anyio
    async def test_a_moved_match_keeps_its_tip(self, storage):
        _configure(storage)
        await _run(storage, FakeAnalyst([_fixture(hours=10)]), FakeNotifier())
        later = NOW + timedelta(seconds=darts_tips.FIXTURE_INTERVAL_SECONDS + 1)
        analyst = FakeAnalyst([_fixture(hours=11)])
        await _run(storage, analyst, FakeNotifier(), now=later)
        (match,) = storage.get_darts_matches(NOW, NOW + timedelta(days=2))
        assert match.start == NOW + timedelta(hours=11)
        assert match.tip_p1 == 3
        assert analyst.tip_calls == []

    @pytest.mark.anyio
    async def test_reminds_once_shortly_before_the_session(self, storage):
        _configure(storage)
        await _run(storage, FakeAnalyst([_fixture(hours=10)]), FakeNotifier())
        notifier = FakeNotifier()
        soon = NOW + timedelta(hours=10) - timedelta(minutes=darts_tips.REMIND_BEFORE_MINUTES - 5)
        await _run(storage, FakeAnalyst([]), notifier, now=soon)
        await _run(storage, FakeAnalyst([]), notifier, now=soon + timedelta(minutes=10))
        assert len(notifier.sent) == 1
        assert "eintragen" in notifier.sent[0][1].lower()

    @pytest.mark.anyio
    async def test_push_failure_is_retried_next_run(self, storage):
        _configure(storage)

        class Failing(FakeNotifier):
            async def __call__(self, *args):
                raise DartsError("HA nicht erreichbar")

        await _run(storage, FakeAnalyst([_fixture()]), Failing())
        notifier = FakeNotifier()
        await _run(storage, FakeAnalyst([]), notifier, now=NOW + timedelta(minutes=10))
        assert len(notifier.sent) == 1


class TestConfig:
    def test_defaults(self, storage):
        cfg = darts_tips.get_config(storage)
        assert cfg["group"] == "menzing-spickers"
        assert cfg["notify_service"] == "notify.mobile_app_iphone"
        assert cfg["enabled"] is True
        assert cfg["api_key_set"] is False

    @pytest.mark.parametrize("group", ["", "Menzing", "a/b", "../x", "x" * 80, "-abc"])
    def test_rejects_bad_groups(self, storage, group):
        with pytest.raises(ValueError):
            darts_tips.set_config(storage, group=group)

    @pytest.mark.parametrize("service", ["iphone", "notify.", "notify.a b", "light.x"])
    def test_rejects_bad_services(self, storage, service):
        with pytest.raises(ValueError):
            darts_tips.set_config(storage, notify_service=service)

    def test_the_key_is_never_part_of_the_public_config(self, storage):
        darts_tips.set_api_key(storage, "sk-ant-secret")
        assert "sk-ant-secret" not in json.dumps(darts_tips.get_config(storage))
        assert darts_tips.get_config(storage)["api_key_set"] is True
        darts_tips.clear_api_key(storage)
        assert darts_tips.get_config(storage)["api_key_set"] is False


class FakeMessages:
    """Records create() calls and replays scripted responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


def _response(text, stop="end_turn"):
    return SimpleNamespace(
        stop_reason=stop,
        content=[SimpleNamespace(type="text", text=text)],
        stop_details=None,
    )


class TestClaudeAnalyst:
    def _analyst(self, responses):
        messages = FakeMessages(responses)
        client = SimpleNamespace(beta=SimpleNamespace(messages=messages))
        return darts_tips.ClaudeAnalyst(client), messages

    @pytest.mark.anyio
    async def test_request_uses_opus_high_effort_and_web_search(self):
        analyst, messages = self._analyst(
            [_response(json.dumps({"winner": 1, "loser_sets": 2, "summary": "Eng."}))]
        )
        match = storage_match()
        tip = await analyst.tip_for(match)
        assert (tip.sets_p1, tip.sets_p2) == (3, 2)
        call = messages.calls[0]
        assert call["model"] == "claude-opus-5-5"
        assert call["output_config"]["effort"] == "high"
        assert any(t["type"].startswith("web_search") for t in call["tools"])
        assert call["fallbacks"] == "default"
        assert "Luke Littler" in call["messages"][0]["content"]

    @pytest.mark.anyio
    async def test_resumes_a_paused_turn(self):
        paused = _response("", stop="pause_turn")
        done = _response(json.dumps({"winner": 2, "loser_sets": 0, "summary": "x"}))
        analyst, messages = self._analyst([paused, done])
        tip = await analyst.tip_for(storage_match())
        assert (tip.sets_p1, tip.sets_p2) == (0, 3)
        second = messages.calls[1]["messages"]
        assert second[-1]["role"] == "assistant"

    @pytest.mark.anyio
    async def test_a_refusal_is_an_error(self):
        analyst, _ = self._analyst([_response("", stop="refusal")])
        with pytest.raises(DartsError):
            await analyst.tip_for(storage_match())

    @pytest.mark.anyio
    async def test_json_after_prose_is_found(self):
        text = 'Analyse ... Fazit:\n{"winner": 1, "loser_sets": 0, "summary": "Klar."}'
        analyst, _ = self._analyst([_response(text)])
        tip = await analyst.tip_for(storage_match())
        assert (tip.sets_p1, tip.sets_p2) == (3, 0)

    @pytest.mark.anyio
    async def test_invalid_json_is_an_error(self):
        analyst, _ = self._analyst([_response("kein json")])
        with pytest.raises(DartsError):
            await analyst.tip_for(storage_match())

    @pytest.mark.anyio
    async def test_fixtures_are_parsed(self):
        payload = {
            "matches": [
                {
                    "start": "2026-12-11T20:00:00+01:00",
                    "round": "1. Runde",
                    "player1": "Luke Littler",
                    "player2": "Christian Kist",
                    "sets_to_win": 3,
                }
            ]
        }
        analyst, _ = self._analyst([_response(json.dumps(payload))])
        fixtures = await analyst.fixtures_for(NOW)
        assert [f.player1 for f in fixtures] == ["Luke Littler"]


def storage_match():
    return darts_tips.DartsMatch(
        key="k",
        start=NOW + timedelta(hours=10),
        round_name="1. Runde",
        player1="Luke Littler",
        player2="Christian Kist",
        sets_to_win=3,
    )


class TestNotify:
    @pytest.mark.anyio
    async def test_posts_to_the_ha_notify_service(self, monkeypatch):
        captured = {}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, path, json):
                captured["path"] = path
                captured["json"] = json
                return SimpleNamespace(status_code=200)

        monkeypatch.setattr(darts_tips, "create_ha_client", FakeClient)
        await darts_tips.ha_notify("notify.mobile_app_iphone", "Titel", "Text", "https://www.kicktipp.de/x/")
        assert captured["path"] == "services/notify/mobile_app_iphone"
        assert captured["json"]["title"] == "Titel"
        assert captured["json"]["data"]["url"] == "https://www.kicktipp.de/x/"

    @pytest.mark.anyio
    async def test_an_http_error_raises(self, monkeypatch):
        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, path, json):
                return SimpleNamespace(status_code=400)

        monkeypatch.setattr(darts_tips, "create_ha_client", FakeClient)
        with pytest.raises(DartsError):
            await darts_tips.ha_notify("notify.mobile_app_iphone", "T", "M", "u")


class TestApi:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from app.main import app

        monkeypatch.setenv("DATA_DIR", str(tmp_path))
        return TestClient(app, client=("127.0.0.1", 50000))

    def test_public_view_lists_matches_and_links(self, client):
        from app.storage import get_storage

        storage = get_storage()
        start = datetime.now(UTC) + timedelta(hours=5)
        storage.upsert_darts_fixtures(
            [darts_tips.DartsMatch("k1", start, "1. Runde", "Luke Littler", "Christian Kist", 3)]
        )
        storage.set_darts_tip("k1", 3, 1, "Favorit.", datetime.now(UTC))
        body = client.get("/api/darts").json()
        assert body["table_url"] == "https://www.kicktipp.de/menzing-spickers/tabellen"
        assert body["matches"][0]["tip"] == "3:1"
        assert "api_key" not in json.dumps(body)

    def test_admin_round_trip_never_returns_the_key(self, client):
        response = client.put(
            "/api/admin/darts",
            json={"group": "andere-runde", "api_key": "sk-ant-geheim", "enabled": False},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["group"] == "andere-runde"
        assert body["api_key_set"] is True
        assert body["enabled"] is False
        assert "sk-ant-geheim" not in response.text
        assert "sk-ant-geheim" not in client.get("/api/admin/darts").text

    def test_empty_key_leaves_the_stored_key(self, client):
        client.put("/api/admin/darts", json={"api_key": "sk-ant-a"})
        client.put("/api/admin/darts", json={"api_key": ""})
        assert client.get("/api/admin/darts").json()["api_key_set"] is True
        client.put("/api/admin/darts", json={"clear_api_key": True})
        assert client.get("/api/admin/darts").json()["api_key_set"] is False

    def test_invalid_group_is_a_400(self, client):
        response = client.put("/api/admin/darts", json={"group": "../evil"})
        assert response.status_code == 400
        assert "Gruppenname" in response.json()["detail"]

    def test_run_is_409_while_running(self, client, monkeypatch):
        monkeypatch.setattr(darts_tips, "RUN_LOCK", _LockedLock())
        assert client.post("/api/admin/darts/run").status_code == 409

    def test_test_push_reports_ha_errors(self, client, monkeypatch):
        async def failing(*args):
            raise DartsError("Home Assistant nicht erreichbar.")

        monkeypatch.setattr(darts_tips, "ha_notify", failing)
        response = client.post("/api/admin/darts/test-push")
        assert response.status_code == 502
        assert "nicht erreichbar" in response.json()["detail"]


class _LockedLock:
    def locked(self):
        return True
