"""Deterministic SMS command router.

Handles structured commands (HELP, SHELTER <zip>, FIRE <zip>, STOP, START)
without any LLM, network or Kafka dependency. Anything that is not clearly a
command returns ``None`` so the caller can hand it to the Help Agent.

Safety rules (a free-text emergency must never be swallowed by the router):
  * HELP / STOP / START are commands only when they are the *entire* message
    ("help my house is on fire" is free text).
  * SHELTER / FIRE are commands when followed by exactly one argument, or by
    nothing at all (malformed -> guidance). With two or more words whose first
    argument is not numeric ("fire at my door") the message is free text.
  * Every guidance / error reply reminds the user to call 911 if in danger.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from app.services.shelter_service import shelter_lookup
from app.services.sms.optout import OptOutStore, default_optout_store

COMMUNITIES_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "communities"

SAFETY_SUFFIX = "If in danger call 911."

HELP_TEXT = (
    "FireLink cmds: SHELTER <zip>, FIRE <zip>, STOP, START, HELP. "
    "Or just ask a question. " + SAFETY_SUFFIX
)
UNKNOWN_TEXT = "Unknown command. Reply HELP for commands. " + SAFETY_SUFFIX
STOP_TEXT = "You are unsubscribed from FireLink alerts. Reply START to resubscribe. " + SAFETY_SUFFIX
START_TEXT = "You are subscribed to FireLink alerts. Reply STOP to unsubscribe, HELP for commands."


class Command(str, Enum):
    HELP = "HELP"
    SHELTER = "SHELTER"
    FIRE = "FIRE"
    STOP = "STOP"
    START = "START"


# Carrier-style synonyms, matched only as the whole message.
_STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
_START_WORDS = {"START", "UNSTOP", "SUBSCRIBE"}
_ZIP_COMMANDS = {"SHELTER": Command.SHELTER, "FIRE": Command.FIRE}

_ZIP_RE = re.compile(r"^\d{5}$")
_TRAILING_PUNCT = ".,!?;:"


@dataclass(frozen=True)
class RouteResult:
    """A deterministic reply. ``reply == ""`` means: send nothing."""

    reply: str
    command: Command | None = None
    error: str | None = None  # machine-readable: unknown, malformed, invalid_zip, unsupported_zip


ZipHandler = Callable[[str], str]


def _placeholder(name: str) -> ZipHandler:
    def handler(zip_code: str) -> str:
        return f"{name} lookup for {zip_code} is not available yet. {SAFETY_SUFFIX}"

    return handler


@dataclass
class Handlers:
    """Pluggable lookups. SHELTER is backed by shelter_service (#21); FIRE is
    still a placeholder until #22."""

    shelter: ZipHandler = shelter_lookup
    fire: ZipHandler = _placeholder("FIRE")


def supported_zips() -> frozenset[str]:
    """ZIPs we hold community data for (derived from app/data/communities)."""
    if not COMMUNITIES_DIR.is_dir():
        return frozenset()
    return frozenset(p.stem for p in COMMUNITIES_DIR.glob("*.json") if _ZIP_RE.match(p.stem))


def normalize(text: str) -> str:
    """NFKC, collapse all whitespace to single spaces, strip."""
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


def validate_zip(arg: str) -> bool:
    return bool(_ZIP_RE.match(arg))


def _tokens(text: str) -> list[str]:
    norm = normalize(text)
    if not norm:
        return []
    toks = norm.split(" ")
    # "STOP." / "help!" -> strip punctuation from the last token only
    toks[-1] = toks[-1].rstrip(_TRAILING_PUNCT) or toks[-1]
    toks[0] = toks[0].upper()
    return toks


def route(
    phone: str,
    text: str,
    handlers: Handlers | None = None,
    optout: OptOutStore | None = None,
    zips: frozenset[str] | None = None,
) -> RouteResult | None:
    """Route one inbound SMS.

    Returns a ``RouteResult`` for commands/malformed commands, or ``None`` when
    the message is free text that belongs to the Help Agent.
    """
    handlers = handlers or Handlers()
    optout = optout or default_optout_store
    toks = _tokens(text)
    if not toks:
        return RouteResult(HELP_TEXT, Command.HELP)

    word, rest = toks[0], toks[1:]
    opted_out = optout.is_opted_out(phone)

    # Whole-message keywords
    if not rest:
        if word in _STOP_WORDS:
            optout.opt_out(phone)
            return RouteResult(STOP_TEXT, Command.STOP)
        if word in _START_WORDS:
            optout.opt_in(phone)
            return RouteResult(START_TEXT, Command.START)
        if word == "HELP":
            return RouteResult(HELP_TEXT, Command.HELP)

    # ZIP commands
    if word in _ZIP_COMMANDS:
        command = _ZIP_COMMANDS[word]
        if len(rest) >= 2 and not rest[0][:1].isdigit():
            return None  # "fire at my door" -> free text
        if opted_out:
            return RouteResult("", command)  # informational reply suppressed after STOP
        if not rest:
            return RouteResult(
                f"Missing ZIP. Use: {word} <5-digit ZIP>, e.g. {word} 91001. {SAFETY_SUFFIX}",
                command,
                "malformed",
            )
        if len(rest) > 1:
            return RouteResult(
                f"Too many words. Use: {word} <5-digit ZIP>, e.g. {word} 91001. {SAFETY_SUFFIX}",
                command,
                "malformed",
            )
        zip_code = rest[0]
        if not validate_zip(zip_code):
            return RouteResult(
                f"'{zip_code[:12]}' is not a valid ZIP. Use 5 digits, e.g. {word} 91001. {SAFETY_SUFFIX}",
                command,
                "invalid_zip",
            )
        # SHELTER answers no-result itself (shelters serve areas, so a ZIP without
        # community data can still have shelters). FIRE keeps the gate until #22.
        known = supported_zips() if zips is None else zips
        if command is not Command.SHELTER and zip_code not in known:
            return RouteResult(
                f"No FireLink data for ZIP {zip_code} yet. Check local authorities. {SAFETY_SUFFIX}",
                command,
                "unsupported_zip",
            )
        handler = handlers.shelter if command is Command.SHELTER else handlers.fire
        return RouteResult(handler(zip_code), command)

    # Single unknown word -> safe help response. Multi-word text -> Help Agent.
    if not rest:
        if opted_out:
            return RouteResult("", None, "unknown")
        return RouteResult(UNKNOWN_TEXT, None, "unknown")
    return None
