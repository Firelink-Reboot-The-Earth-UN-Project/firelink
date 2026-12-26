"""Unit tests for app/services/shelter_service.py (issue #21).

No network, LLM, Kafka or API keys. Run from backend/:
    python -m pytest test/test_shelter_service.py -v
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services import shelter_service as ss

NOW = datetime(2025, 1, 8, 20, 0, tzinfo=timezone.utc)
H6 = timedelta(hours=6)


def rec(**kw):
    base = {
        "id": "s1",
        "name": "Test Hall",
        "address": "1 Main St, Pasadena, CA 91101",
        "capacity": 100,
        "open": True,
        "serves_zips": ["91001"],
        "verified_at": "2025-01-08T19:00:00Z",
        "simulated": False,
    }
    base.update(kw)
    return base


# ── freshness ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ts,expected",
    [
        ("2025-01-08T19:00:00Z", "fresh"),
        ("2025-01-08T14:00:00Z", "fresh"),  # exactly 6h
        ("2025-01-08T13:59:00Z", "stale"),
        ("2024-01-01T00:00:00Z", "stale"),
        (None, "unverified"),
        ("", "unverified"),
        ("not-a-date", "unverified"),
        (12345, "unverified"),
    ],
)
def test_freshness(ts, expected):
    assert ss.freshness(rec(verified_at=ts), NOW, H6) == expected


def test_naive_timestamp_treated_as_utc():
    assert ss.freshness(rec(verified_at="2025-01-08T19:00:00"), NOW, H6) == "fresh"


# ── find_by_zip ─────────────────────────────────────────────────────────


def test_find_by_zip_uses_serves_zips_not_address():
    r1 = rec(id="a", serves_zips=["91001"], address="x, CA 99999")
    r2 = rec(id="b", serves_zips=["92105"])
    assert [s["id"] for s in ss.find_by_zip("91001", [r1, r2])] == ["a"]
    assert ss.find_by_zip("91101", [r1, r2]) == []  # address ZIP is not a match


def test_find_by_zip_handles_missing_serves_zips():
    assert ss.find_by_zip("91001", [{"name": "x"}, rec(serves_zips=None)]) == []


def test_open_first_then_unknown_then_closed():
    a = rec(id="closed", open=False)
    b = rec(id="open", open=True)
    c = rec(id="unk")
    del c["open"]
    assert [s["id"] for s in ss.find_by_zip("91001", [a, c, b])] == ["open", "unk", "closed"]


# ── formatting rules ────────────────────────────────────────────────────


def fmt(records, **kw):
    return ss.format_sms("91001", records, NOW, H6, **kw)


def test_fresh_open_shelter_with_capacity():
    out = fmt([rec()])
    assert "Test Hall" in out and "1 Main St" in out
    assert "OPEN" in out and "capacity 100" in out
    assert "Verified 2025-01-08 19:00Z" in out
    assert "STALE" not in out and "SIMULATED" not in out
    assert "Confirm before travel" in out


def test_stale_record_is_labelled():
    out = fmt([rec(verified_at="2025-01-07T00:00:00Z")])
    assert "(STALE)" in out


def test_unverified_record_is_labelled():
    out = fmt([rec(verified_at=None)])
    assert "NOT VERIFIED" in out


@pytest.mark.parametrize("cap", [None, "lots", True, -1.5])
def test_unknown_capacity_is_never_shown_as_available(cap):
    out = fmt([rec(capacity=cap)])
    assert "capacity unknown" in out
    assert "available" not in out.lower()


def test_missing_capacity_key():
    r = rec()
    del r["capacity"]
    assert "capacity unknown" in fmt([r])


def test_missing_open_is_status_unknown_not_open():
    r = rec()
    del r["open"]
    out = fmt([r])
    assert "status unknown" in out and "OPEN" not in out


def test_closed_is_labelled():
    assert "CLOSED" in fmt([rec(open=False)])


def test_simulated_label():
    assert fmt([rec(simulated=True)]).startswith("SIMULATED DATA.")


def test_no_result_is_safe_alternative():
    out = fmt([])
    assert "No verified shelter" in out and "91001" in out
    assert "211" in out and "911" in out


def test_always_has_confirm_line_when_results():
    assert ss.CONFIRM_LINE in fmt([rec(), rec(id="b", name="Other")])


def test_limited_to_two_shelters():
    out = fmt([rec(id=str(i), name=f"Hall{i}") for i in range(5)])
    assert "Hall0" in out and "Hall1" in out and "Hall2" not in out


@pytest.mark.parametrize("n", [1, 2, 5])
def test_length_cap(n):
    long = "X" * 120
    recs = [rec(id=str(i), name=long, address=long) for i in range(n)]
    out = fmt(recs)
    assert len(out) <= ss.MAX_SMS_CHARS
    assert "Confirm before travel" in out
    assert "OPEN" in out and "Verified" in out  # labels survive truncation


def test_second_shelter_dropped_when_it_does_not_fit():
    big = rec(id="b", name="B" * 150, address="A" * 100)
    out = fmt([rec(), big])
    assert len(out) <= ss.MAX_SMS_CHARS
    assert "Test Hall" in out


# ── data loading ────────────────────────────────────────────────────────


def test_missing_file_gives_empty(tmp_path):
    assert ss.load_shelters(tmp_path / "nope.json") == []


def test_corrupt_file_gives_empty(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{not json")
    assert ss.load_shelters(p) == []


def test_non_list_file_gives_empty(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"a": 1}))
    assert ss.load_shelters(p) == []


def test_lookup_never_raises_without_data(monkeypatch, tmp_path):
    monkeypatch.setattr(ss, "SHELTERS_PATH", tmp_path / "nope.json")
    out = ss.shelter_lookup("91001", now=NOW)
    assert "No verified shelter" in out


# ── shipped demo data ───────────────────────────────────────────────────


def test_shelter_91001_returns_stored_shelters():
    out = ss.shelter_lookup("91001", now=datetime(2025, 1, 8, 19, 0, tzinfo=timezone.utc))
    assert out.startswith("SIMULATED DATA.")
    assert "Pasadena Civic Auditorium" in out
    assert "Confirm before travel" in out
    assert len(out) <= ss.MAX_SMS_CHARS


def test_shelter_92105_has_safe_no_result():
    out = ss.shelter_lookup("92105", now=NOW)
    assert "No verified shelter" in out and "211" in out


def test_demo_data_is_well_formed():
    data = ss.load_shelters()
    assert data
    for s in data:
        assert s["serves_zips"] and all(len(z) == 5 and z.isdigit() for z in s["serves_zips"])
        assert ss._parse_ts(s["verified_at"]) is not None
        assert s["simulated"] is True and s["source"]
    assert any(s["capacity"] is None for s in data)  # exercises "capacity unknown"


def test_demo_data_is_stale_against_wall_clock_without_override():
    # Replayed Jan-2025 data must not look fresh today unless FIRELINK_AS_OF pins it.
    out = ss.shelter_lookup("91001")
    assert "(STALE)" in out


# ── reference time / env ────────────────────────────────────────────────


def test_firelink_as_of_pins_now(monkeypatch):
    monkeypatch.setenv("FIRELINK_AS_OF", "2025-01-08T19:00:00Z")
    assert ss.reference_time() == datetime(2025, 1, 8, 19, 0, tzinfo=timezone.utc)
    assert "(STALE)" not in ss.shelter_lookup("91001")  # Pasadena verified 18:00Z, 1h old


def test_bad_as_of_falls_back_to_wall_clock(monkeypatch):
    monkeypatch.setenv("FIRELINK_AS_OF", "garbage")
    assert ss.reference_time().year >= 2026


def test_stale_threshold_env(monkeypatch):
    monkeypatch.setenv("SHELTER_STALE_AFTER_HOURS", "1")
    assert ss.stale_after() == timedelta(hours=1)
    monkeypatch.setenv("SHELTER_STALE_AFTER_HOURS", "abc")
    assert ss.stale_after() == timedelta(hours=ss.DEFAULT_STALE_AFTER_HOURS)


# ── end to end through the SMS endpoint (no LLM) ────────────────────────


def test_endpoint_shelter_command_does_not_call_help_agent(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routes import sms as sms_route
    from app.services.sms.optout import default_optout_store

    default_optout_store.clear()

    async def boom(phone, message):
        raise AssertionError("Help Agent must not be called for SHELTER")

    monkeypatch.setattr(sms_route, "_help_agent", boom)
    app = FastAPI()
    app.include_router(sms_route.router)
    c = TestClient(app)

    ok = c.post("/sms/inbound", json={"phone": "+16195550001", "message": " shelter   91001 "})
    assert ok.status_code == 200
    assert "Pasadena Civic Auditorium" in ok.json()["reply"]

    none = c.post("/sms/inbound", json={"phone": "+16195550001", "message": "SHELTER 92105"})
    assert "No verified shelter" in none.json()["reply"]

    bad = c.post("/sms/inbound", json={"phone": "+16195550001", "message": "SHELTER 123"})
    assert "not a valid ZIP" in bad.json()["reply"]


def test_hidden_count_hint_when_room():
    recs = [rec(id=str(i), name=f"H{i}") for i in range(4)]
    out = fmt(recs)
    assert "+2 more not shown." in out
    assert len(out) <= ss.MAX_SMS_CHARS
