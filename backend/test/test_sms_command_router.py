"""Unit tests for the deterministic SMS command router (issue #20).

No network, LLM, Kafka or API keys required. Run from backend/:
    python -m pytest test/test_sms_command_router.py -v
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.sms import command_router as cr
from app.services.sms.command_router import Command, Handlers, normalize, route
from app.services.sms.optout import InMemoryOptOutStore

PHONE = "+16195550001"
ZIPS = frozenset({"91001", "92105"})


@pytest.fixture
def store():
    return InMemoryOptOutStore()


def r(text, store, handlers=None, phone=PHONE):
    return route(phone, text, handlers=handlers, optout=store, zips=ZIPS)


# ── normalization ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("  help  ", "help"),
        ("SHELTER\t 91001\n", "SHELTER 91001"),
        ("shelter    91001", "shelter 91001"),
        ("ＳＨＥＬＴＥＲ　９１００１", "SHELTER 91001"),  # full-width chars
        ("", ""),
        (None, ""),
    ],
)
def test_normalize(raw, expected):
    assert normalize(raw) == expected


# ── HELP ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["HELP", "help", "  Help  ", "help!", "HeLp."])
def test_help(text, store):
    res = r(text, store)
    assert res.command is Command.HELP
    assert res.reply == cr.HELP_TEXT
    assert "911" in res.reply


def test_empty_message_gets_help(store):
    assert r("   ", store).reply == cr.HELP_TEXT


# ── SHELTER / FIRE ──────────────────────────────────────────────────────


@pytest.mark.parametrize("cmd", ["SHELTER", "FIRE"])
@pytest.mark.parametrize("fmt", ["{c} 91001", "{l} 91001", "  {c}   91001  ", "{c}\t91001", "{c} 91001."])
def test_zip_commands_dispatch_to_handler(cmd, fmt, store):
    calls = []
    h = Handlers(shelter=lambda z: calls.append(("s", z)) or "S-OK", fire=lambda z: calls.append(("f", z)) or "F-OK")
    res = r(fmt.format(c=cmd, l=cmd.lower()), store, h)
    assert res.command is Command[cmd]
    assert res.error is None
    assert res.reply == ("S-OK" if cmd == "SHELTER" else "F-OK")
    assert calls == [("s" if cmd == "SHELTER" else "f", "91001")]


def test_fire_default_handler_is_honest_placeholder(store):
    res = r("FIRE 91001", store)
    assert "not available yet" in res.reply
    assert "911" in res.reply


def test_shelter_default_handler_is_real_lookup(store):
    res = r("SHELTER 91001", store)
    assert res.error is None
    assert "not available yet" not in res.reply
    assert "Confirm before travel" in res.reply


@pytest.mark.parametrize("cmd", ["SHELTER", "FIRE"])
def test_missing_zip_is_malformed(cmd, store):
    res = r(cmd, store)
    assert res.error == "malformed"
    assert "5-digit ZIP" in res.reply


@pytest.mark.parametrize("cmd", ["SHELTER", "FIRE"])
@pytest.mark.parametrize("bad", ["9100", "910011", "abcde", "9100a", "91001-1234", "9 1001"])
def test_invalid_zip_rejected_clearly(cmd, bad, store):
    called = []
    h = Handlers(shelter=lambda z: called.append(z) or "x", fire=lambda z: called.append(z) or "x")
    res = r(f"{cmd} {bad}", store, h)
    assert res.error in ("invalid_zip", "malformed")
    assert "ZIP" in res.reply and "91001" in res.reply
    assert called == []


def test_too_many_args_is_malformed(store):
    res = r("SHELTER 91001 92105", store)
    assert res.error == "malformed"


def test_fire_unsupported_but_wellformed_zip(store):
    called = []
    h = Handlers(fire=lambda z: called.append(z) or "x")
    res = r("FIRE 10001", store, h)
    assert res.error == "unsupported_zip"
    assert "10001" in res.reply and "911" in res.reply
    assert called == []


def test_shelter_reaches_handler_for_zip_without_community_data(store):
    called = []
    h = Handlers(shelter=lambda z: called.append(z) or "S-OK")
    res = r("SHELTER 10001", store, h)
    assert res.error is None and res.reply == "S-OK"
    assert called == ["10001"]


# ── unknown / free text ─────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["hello", "foo", "SHELTERS", "thanks!"])
def test_unknown_single_word_gets_safe_help(text, store):
    res = r(text, store)
    assert res.error == "unknown"
    assert res.reply == cr.UNKNOWN_TEXT
    assert "HELP" in res.reply and "911" in res.reply


@pytest.mark.parametrize(
    "text",
    [
        "Where is the nearest open shelter that takes pets?",
        "help my house is on fire",
        "stop the car, there is smoke",
        "fire at my door!",
        "fire in the hills near me",
        "shelter for my dog please",
        "There's smoke coming under my door, what do I do?",
        "¿Dónde está el refugio más cercano?",
    ],
)
def test_free_text_and_emergencies_pass_through(text, store):
    assert r(text, store) is None


# ── STOP / START ────────────────────────────────────────────────────────


@pytest.mark.parametrize("word", ["STOP", "stop", " Stop. ", "UNSUBSCRIBE", "cancel", "END", "QUIT", "STOPALL"])
def test_stop_opts_out(word, store):
    res = r(word, store)
    assert res.command is Command.STOP
    assert "START" in res.reply
    assert store.is_opted_out(PHONE)


@pytest.mark.parametrize("word", ["START", "start", "UNSTOP", "subscribe"])
def test_start_opts_in(word, store):
    store.opt_out(PHONE)
    res = r(word, store)
    assert res.command is Command.START
    assert not store.is_opted_out(PHONE)


def test_stop_is_per_phone(store):
    r("STOP", store)
    assert store.is_opted_out(PHONE)
    assert not store.is_opted_out("+16195550002")


def test_after_stop_informational_commands_send_nothing(store):
    r("STOP", store)
    for text in ["SHELTER 91001", "FIRE 91001", "SHELTER", "FIRE abc", "hello"]:
        res = r(text, store)
        assert res is not None and res.reply == "", text


def test_after_stop_help_and_start_still_work(store):
    r("STOP", store)
    assert r("HELP", store).reply == cr.HELP_TEXT
    assert r("START", store).command is Command.START
    assert r("SHELTER 91001", store).reply != ""


def test_after_stop_free_text_emergency_still_reaches_agent(store):
    r("STOP", store)
    assert r("I'm trapped, fire at my door", store) is None


def test_may_send_nonessential_gate(store):
    from app.services.sms.optout import may_send_nonessential

    assert may_send_nonessential(PHONE, store)
    r("STOP", store)
    assert not may_send_nonessential(PHONE, store)
    r("START", store)
    assert may_send_nonessential(PHONE, store)


def test_store_clear_deletes_state(store):
    store.opt_out(PHONE)
    store.clear()
    assert not store.is_opted_out(PHONE)


# ── SMS length ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["HELP", "STOP", "START", "foo", "SHELTER", "FIRE abc", "SHELTER 10001"])
def test_replies_fit_two_sms_segments(text, store):
    assert len(r(text, store).reply) <= 160 * 2


def test_help_text_fits_one_segment():
    assert len(cr.HELP_TEXT) <= 160


# ── supported ZIPs come from data dir ───────────────────────────────────


def test_supported_zips_from_data_dir():
    assert {"91001", "92105"} <= cr.supported_zips()


# ── isolation: router must not pull in AI / Kafka deps ──────────────────


def test_router_imports_without_ai_or_kafka_deps():
    backend = Path(__file__).resolve().parents[1]
    code = textwrap.dedent(
        """
        import sys
        class Block:
            def find_spec(self, name, path=None, target=None):
                if name.split('.')[0] in {'openai', 'pinecone', 'aiokafka', 'langchain', 'sqlalchemy'}:
                    raise ImportError('blocked: ' + name)
        sys.meta_path.insert(0, Block())
        from app.services.sms.command_router import route
        assert route('+1', 'HELP') is not None
        """
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=backend, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


# ── endpoint: commands never reach the Help Agent / LLM ─────────────────


@pytest.fixture
def client(monkeypatch):
    from app.routes import sms as sms_route
    from app.services.sms.optout import default_optout_store

    default_optout_store.clear()
    agent_calls = []

    async def fake_agent(phone, message):
        agent_calls.append((phone, message))
        return {"reply": "agent reply", "is_emergency": False, "dispatch": None}

    monkeypatch.setattr(sms_route, "_help_agent", fake_agent)
    app = FastAPI()
    app.include_router(sms_route.router)
    c = TestClient(app)
    c.agent_calls = agent_calls
    yield c
    default_optout_store.clear()


def post(client, msg, phone=PHONE):
    return client.post("/sms/inbound", json={"phone": phone, "message": msg})


def test_endpoint_commands_do_not_call_agent(client):
    for msg in ["help", "SHELTER 91001", "fire 91001", "SHELTER abc", "STOP", "START", "hello"]:
        resp = post(client, msg)
        assert resp.status_code == 200, msg
        assert resp.json()["is_emergency"] is False
    assert client.agent_calls == []


def test_endpoint_free_text_goes_to_agent(client):
    resp = post(client, "Where is the nearest shelter that takes pets?")
    assert resp.json()["reply"] == "agent reply"
    assert len(client.agent_calls) == 1


def test_endpoint_works_when_agent_unavailable(client, monkeypatch):
    from app.routes import sms as sms_route

    async def boom(phone, message):
        raise RuntimeError("LLM disabled")

    monkeypatch.setattr(sms_route, "_help_agent", boom)
    assert post(client, "HELP").status_code == 200
    assert post(client, "free text question").status_code == 502


def test_endpoint_stop_then_fire_is_silent(client):
    assert "unsubscribed" in post(client, "STOP").json()["reply"]
    assert post(client, "FIRE 91001").json()["reply"] == ""
    assert "subscribed" in post(client, "START").json()["reply"]
    assert post(client, "FIRE 91001").json()["reply"] != ""
