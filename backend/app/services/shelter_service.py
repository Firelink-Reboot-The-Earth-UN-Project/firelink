"""Deterministic shelter lookup by ZIP for the SMS ``SHELTER <zip>`` command.

Pure Python (json/pathlib/datetime only) so it works with the LLM, Kafka and
Pinecone unavailable. Rules (issue #21):
  * Only stored records are reported; nothing is inferred from missing data.
  * Missing ``open`` -> "status unknown"; missing/null ``capacity`` -> "capacity
    unknown"; missing/unparseable ``verified_at`` -> "NOT VERIFIED".
  * Records older than the staleness threshold are labelled STALE.
  * Simulated demo records are labelled as such.
  * Replies fit two SMS segments and always say to confirm before travel.
  * Never raises: a missing/corrupt data file yields the safe no-result reply.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SHELTERS_PATH = Path(__file__).resolve().parent.parent / "data" / "shelters.json"

MAX_SMS_CHARS = 320  # two 160-char GSM segments
MAX_SHELTERS = 2
DEFAULT_STALE_AFTER_HOURS = 6.0

CONFIRM_LINE = "Confirm before travel. Call 211; 911 if in danger."
NO_RESULT_TEMPLATE = (
    "No verified shelter on file for ZIP {zip}. "
    "Call 211 or your county OES for open shelters. If in danger call 911."
)


def load_shelters(path: Path | None = None) -> list[dict]:
    """Read shelter records; any failure yields an empty list (logged)."""
    path = path or SHELTERS_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning("shelter data unavailable: %s", e)
        return []
    return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def reference_time() -> datetime:
    """Wall clock, or FIRELINK_AS_OF (ISO 8601) to pin 'now' for replay demos."""
    pinned = _parse_ts(os.getenv("FIRELINK_AS_OF"))
    return pinned or datetime.now(timezone.utc)


def stale_after() -> timedelta:
    try:
        hours = float(os.getenv("SHELTER_STALE_AFTER_HOURS", DEFAULT_STALE_AFTER_HOURS))
    except ValueError:
        hours = DEFAULT_STALE_AFTER_HOURS
    return timedelta(hours=hours)


def freshness(record: dict, now: datetime, threshold: timedelta | None = None) -> str:
    """'fresh' | 'stale' | 'unverified'."""
    ts = _parse_ts(record.get("verified_at"))
    if ts is None:
        return "unverified"
    return "stale" if now - ts > (threshold or stale_after()) else "fresh"


def find_by_zip(zip_code: str, shelters: list[dict]) -> list[dict]:
    """Records serving the ZIP; OPEN first, then unknown status, then CLOSED."""
    matches = [
        s for s in shelters
        if zip_code in [str(z) for z in (s.get("serves_zips") or [])]
    ]
    rank = {True: 0, None: 1, False: 2}
    return sorted(matches, key=lambda s: rank.get(s.get("open") if isinstance(s.get("open"), bool) else None, 1))


def _describe(index: int, s: dict, now: datetime, threshold: timedelta) -> str:
    name = str(s.get("name") or "Unnamed shelter")
    addr = str(s.get("address") or "address unknown")
    opened = s.get("open")
    status = "OPEN" if opened is True else "CLOSED" if opened is False else "status unknown"
    cap = s.get("capacity")
    cap_txt = f"capacity {cap}" if isinstance(cap, int) and not isinstance(cap, bool) else "capacity unknown"
    fresh = freshness(s, now, threshold)
    ts = _parse_ts(s.get("verified_at"))
    if fresh == "unverified":
        ver = "NOT VERIFIED"
    else:
        ver = f"Verified {ts.astimezone(timezone.utc):%Y-%m-%d %H:%MZ}" + (" (STALE)" if fresh == "stale" else "")
    return f"{index}) {name}, {addr}. {status}, {cap_txt}. {ver}."


def format_sms(
    zip_code: str,
    records: list[dict],
    now: datetime,
    threshold: timedelta | None = None,
    limit: int = MAX_SMS_CHARS,
) -> str:
    if not records:
        return NO_RESULT_TEMPLATE.format(zip=zip_code)

    threshold = threshold or stale_after()
    simulated = any(s.get("simulated") for s in records[:MAX_SHELTERS])
    head = ("SIMULATED DATA. " if simulated else "") + f"Shelters for {zip_code}:"
    parts: list[str] = []
    for i, s in enumerate(records[:MAX_SHELTERS], 1):
        candidate = " ".join([head, *parts, _describe(i, s, now, threshold), CONFIRM_LINE])
        if len(candidate) > limit and parts:
            break  # keep what fits; always keep at least one shelter
        parts.append(_describe(i, s, now, threshold))
    text = " ".join([head, *parts, CONFIRM_LINE])
    hidden = len(records) - len(parts)
    if hidden > 0:
        with_hint = " ".join([head, *parts, f"+{hidden} more not shown.", CONFIRM_LINE])
        if len(with_hint) <= limit:
            text = with_hint
    if len(text) > limit:
        # A single oversize record: shorten address, then name — never the
        # status / capacity / verification labels, which are the safety info.
        over = len(text) - limit
        s = dict(records[0])
        addr = str(s.get("address") or "address unknown")
        cut = min(over + 1, max(len(addr) - 8, 0))
        if cut:
            s["address"] = addr[: len(addr) - cut].rstrip() + "…"
            over -= cut - 1
        if over > 0:
            name = str(s.get("name") or "Unnamed shelter")
            s["name"] = name[: max(len(name) - over - 1, 8)].rstrip() + "…"
        text = " ".join([head, _describe(1, s, now, threshold), CONFIRM_LINE])
    return text


def shelter_lookup(zip_code: str, now: datetime | None = None) -> str:
    """Handler for ``SHELTER <zip>`` (plugged into the router's Handlers)."""
    records = find_by_zip(zip_code, load_shelters())
    return format_sms(zip_code, records, now or reference_time())
