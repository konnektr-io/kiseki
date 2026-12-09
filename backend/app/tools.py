"""Paid agent tools — x402-gated itinerary and trip generation (#477).

Two stateless, markdown-first endpoints for autonomous agents that cannot
sign in the way a human does:

    POST /api/tools/itinerary   cheap: brief -> day-grouped POIs (no dates,
                                no todos, no bookings)
    POST /api/tools/trip        expensive: brief + real dates -> day/block plan
                                plus its markdown rendering

Both are sold per request through x402: the middleware answers ``402`` with a
``PAYMENT-REQUIRED`` challenge, the buyer retries with ``PAYMENT-SIGNATURE`` and
the facilitator verifies/settles. No account, API key or wallet is issued to the
buyer; Kiseki never stores a wallet or runs payment code of its own.

Fail-closed: with ``X402_PAY_TO`` or ``KISEKI_TOOLS_MODEL_KEY`` absent the
routes answer 503 and generate nothing. There is no configuration in which the
same output is reachable for free.

Licence rules (Niko, 2026-11-29 — docs/agent-tools-x402.md):

* Places data may be **written into** the document — a name, an address and a
  coordinate as prose, the way a human writing an itinerary would use them.
* It must not be returned as a **data feed**: no ``place_id``, no
  ``googleMapsUri``, and nothing Places-derived is persisted or cached here
  (``places.search_place``'s own transient display cache aside).
* No provider passthrough is sold: no weather, no HERE routes, no raw Places
  search endpoint. If a provider's terms do not allow the output, it does not
  get a route.

The value of these tools is not the model: it is the grounding (real places,
real coordinates) plus the validator, which rejects invented or non-consecutive
plans. A model is therefore an acceptable generator — it proposes, Kiseki
checks. The default (deepseek-v4.1-flash) is a reasoning model: it needs a large
max_tokens budget or it spends the whole allowance thinking and returns an empty
answer (measured 2026-11-29), which is why the budgets below are generous.

The free lane is gone: ``hy4-flash-free`` answered HTTP 410 ``ModelDeprecated``
on 2026-11-30, so the generator is now a paid model (a few cents per plan).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from . import places
from .config import (
    PUBLIC_BASE_URL,
    TOOLS_LOOKUPS_ITINERARY,
    TOOLS_LOOKUPS_TRIP,
    TOOLS_MAX_PLACE_LOOKUPS,
    TOOLS_MAX_TOKENS_ITINERARY,
    TOOLS_MAX_TOKENS_TRIP,
    TOOLS_MODEL,
    TOOLS_MODEL_KEY,
    TOOLS_MODEL_TIMEOUT,
    TOOLS_MODEL_URL,
    X402_CDP_KEY_FILE,
    X402_CDP_KEY_ID,
    X402_CDP_PRIVATE_KEY,
    X402_FACILITATOR_TOKEN,
    X402_FACILITATOR_URL,
    X402_NETWORK,
    X402_PAY_TO,
    X402_PRICE_ITINERARY,
    X402_PRICE_TRIP,
)
from .ratelimit import allow

#: Route paths, also the keys handed to the x402 middleware (see
#: :func:`install_payment_gate`). They are new paths on purpose: the existing
#: public trip routes must never become the paid artefact.
ROUTE_ITINERARY = "/api/tools/itinerary"
ROUTE_TRIP = "/api/tools/trip"
ROUTE_STATUS = "/api/tools/status"

#: The two free documents a discovery answer points at (both public, keyless).
DOCS_PATH = "/docs"
OPENAPI_PATH = "/openapi.json"

MAX_DAYS_ITINERARY = 14
MAX_DAYS_TRIP = 30
MAX_PLACES_TOTAL = 40
MAX_PROMPT_CHARS = 2_000

ATTRIBUTION = {
    "place_data": "Google Maps Platform",
    "note": (
        "Places were used to author this document; no place identifiers are "
        "returned. Verify opening hours and access before travelling."
    ),
}


def public_resource(path: str) -> str:
    """The absolute URL a buyer sees, advertised in the 402 challenge.

    The request arrives over plain HTTP from Envoy, so deriving the resource
    from ``request.url`` advertises ``http://kiseki.konnektr.io/...`` while the
    buyer called ``https://``. The x402 challenge is signed over these
    requirements, so a wrong scheme is not cosmetic — it is a mismatched offer.
    Pin it to the configured public origin instead (2026-11-29, reported by
    Tallow after reading the live PAYMENT-REQUIRED bytes).
    """
    return f"{PUBLIC_BASE_URL}{path}"


# ---------------------------------------------------------------------------
# Discovery (#483) — a GET on a paid path must not read as a dead URL
# ---------------------------------------------------------------------------
# An agent's only handle on a tool is its resource URL, and the first thing a
# crawler (or a human clicking the link) does is a plain ``GET``. Answered by
# FastAPI alone that was a bare 404 — indistinguishable from a tool that does
# not exist — even though the payment contract was live. So both tool paths are
# registered for ``GET`` as well: the x402 middleware answers an unpaid GET with
# *the same* challenge object a POST gets (same price, network, ``payTo``,
# ``resource`` — one ``RouteConfig`` shared by both verbs, not a copy), plus the
# one-sentence hint below. A GET that arrives *with* a payment is handled by the
# app (``main.tools_itinerary_discovery``) as ``405`` + ``Allow: POST``; the
# middleware cancels settlement on any response ``>= 400``, so a discovery probe
# is never charged.

UNPAID_HINT = (
    "Paid tool: retry this URL as POST with a signed x402 payment "
    "(the PAYMENT-SIGNATURE header). A GET only returns this offer."
)

PAID_GET_HINT = (
    "This paid tool is sold per POST: send the brief as a POST body with the "
    "PAYMENT-SIGNATURE header. A GET produces no document, and was not charged."
)


def discovery_terms(path: str) -> dict[str, Any]:
    """The free pointers every discovery answer carries, from one place."""
    return {
        "resource": public_resource(path),
        "method": "POST",
        "status": ROUTE_STATUS,
        "docs": DOCS_PATH,
        "openapi": OPENAPI_PATH,
    }


@dataclass(frozen=True)
class UnpaidChallenge:
    """Body of the unpaid ``402`` — duck-types the SDK's ``HTTPResponseBody``."""

    content_type: str
    body: dict[str, Any]


def unpaid_challenge(context: Any) -> UnpaidChallenge:
    """The ``402`` body the middleware serves for an unpaid call (#483).

    Called for every unpaid request on a tool path, whatever its verb, so the
    discovery answer and the buyer's offer are one body: the terms themselves
    travel in ``PAYMENT-REQUIRED`` (built by the SDK from the same
    ``RouteConfig``), this only says what to do next.
    """
    path = getattr(context, "path", "") or ""
    return UnpaidChallenge(
        content_type="application/json",
        body={
            "error": "Payment required",
            "hint": UNPAID_HINT,
            **discovery_terms(path),
        },
    )


def method_not_allowed_body(path: str) -> dict[str, Any]:
    """Body for a GET that got *through* the gate: nothing to serve, POST it.

    Only reachable with a verified payment (the middleware answers the unpaid
    case), and the middleware cancels settlement on a ``>= 400`` response, so
    this is the honest answer to a discovery probe that paid by mistake.
    """
    return {
        "detail": "Method Not Allowed",
        "allow": "POST",
        "hint": PAID_GET_HINT,
        **discovery_terms(path),
    }


class ToolsUnavailable(RuntimeError):
    """The tool cannot run in this deployment (missing model or payment config)."""


class GenerationError(RuntimeError):
    """The model produced something the validator refused twice."""


class ModelUnavailable(GenerationError):
    """The provider refused the model itself (retired id, revoked access).

    Retrying is pointless and doubles the outage: the same request fails the same
    way. It is named separately so the operator sees "the model is gone", not a
    generic validation failure.
    """


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class BriefFields(BaseModel):
    """The part both tiers share: what to plan, where, and how hard."""

    prompt: str = Field(min_length=8, max_length=MAX_PROMPT_CHARS)
    region: str | None = Field(default=None, max_length=120)
    interests: list[str] = Field(default_factory=list, max_length=8)
    pace: Literal["slow", "normal", "fast"] = "normal"


class ItineraryBrief(BriefFields):
    """A cheap itinerary ask: what, where, how long — no calendar, no admin."""

    days: int | None = Field(default=None, ge=1, le=MAX_DAYS_ITINERARY)


class TripBrief(BriefFields):
    """A full trip ask: the same brief plus the calendar anchor."""

    start_date: date
    days: int = Field(ge=1, le=MAX_DAYS_TRIP)


# ---------------------------------------------------------------------------
# Discovery surface (#487) — an agent has to be able to find the offer
# ---------------------------------------------------------------------------
# The paid tools were correct at their own URLs and invisible from the front
# door: ``/`` is the human marketing page, ``/llms.txt`` and
# ``/.well-known/x402`` were 404, the OpenAPI operations carried no price, and
# robots.txt answered every AI crawler with ``Disallow: /``. A registry listing
# cannot cure that — it points at a site that never says anything is for sale.
#
# Everything below is generated from the same constants the x402 gate signs, so
# a price change or a new ``payTo`` moves ``/llms.txt``, ``/.well-known/x402``
# and the OpenAPI ``x-payment-info`` with it.

LLMS_PATH = "/llms.txt"
WELL_KNOWN_X402_PATH = "/.well-known/x402"

#: One row per sold tool: the offer text, the example brief and the response
#: shape all live here, so the discovery documents and the gate cannot drift.
TOOL_TIERS: tuple[dict[str, Any], ...] = (
    {
        "name": "itinerary",
        "path": ROUTE_ITINERARY,
        "price": X402_PRICE_ITINERARY,
        "brief": ItineraryBrief,
        "summary": (
            "Cheap tier: a brief -> day-grouped markdown itinerary with real "
            "places, no dates and no todos"
        ),
        "tags": ["travel", "itinerary", "markdown"],
        "example": {
            "prompt": "Four days around Reykjavik, waterfalls and hot springs",
            "region": "Iceland",
            "days": 4,
            "pace": "normal",
        },
        "output_example": {
            "markdown": "## Day 1 — City and coast\n- Hallgrimskirkja ...",
            "title": "Four days in northern Iceland",
        },
    },
    {
        "name": "trip",
        "path": ROUTE_TRIP,
        "price": X402_PRICE_TRIP,
        "brief": TripBrief,
        "summary": (
            "Expensive tier: a dated brief -> day/block plan plus markdown "
            "(dates, places, pre-trip todos)"
        ),
        "tags": ["travel", "trip", "markdown"],
        "example": {
            "prompt": "Ski touring around Rogers Pass with two rest days",
            "region": "British Columbia",
            "start_date": "2027-02-15",
            "days": 10,
            "pace": "normal",
        },
        "output_example": {
            "markdown": "## Day 1 — 15 February\n- Drive to Revelstoke ...",
            "title": "Rogers Pass, ten days",
        },
    },
)


def price_atomic(price: str) -> str:
    """``"$0.50"`` -> ``"500000"``: USDC base units, the units a 402 carries."""
    from decimal import Decimal

    clean = price.strip().lstrip("$").replace(",", "")
    return str(int(Decimal(clean) * Decimal(1_000_000)))


def payment_info(price: str) -> dict[str, Any]:
    """The OpenAPI ``x-payment-info`` block an x402 indexer reads (#487, #489).

    x402scan (docs/DISCOVERY.md) treats OpenAPI as the preferred discovery
    source and needs, per paid operation, a ``402`` response plus this block
    with a fixed USD amount.

    ``protocols`` is a list of **records**, not strings: its validator
    (``@agentcash/discovery``, the tool the index documents for auditing) types
    it as ``record<string, unknown>[]``. A bare ``["x402"]`` fails that schema,
    the whole block then falls back to legacy parsing, and the price is lost
    with it — the route is still "paid" but with no price hint and no protocol,
    i.e. an agent cannot budget. ``[{"x402": {...}}]`` parses as ``0.50 USD
    [x402]``; the scheme/network inside are what a buyer needs next.
    """
    return {
        "price": {
            "mode": "fixed",
            "currency": "USD",
            "amount": price.strip().lstrip("$"),
        },
        "protocols": [
            {"x402": {"scheme": "exact", "network": X402_NETWORK}},
        ],
    }


def payment_info_for(tier_name: str) -> dict[str, Any]:
    """``x-payment-info`` for one tool, by name (see :func:`payment_info`)."""
    tier = next(tier for tier in TOOL_TIERS if tier["name"] == tier_name)
    return payment_info(tier["price"])


def well_known_x402() -> dict[str, Any]:
    """``/.well-known/x402`` — the fan-out list an indexer fetches first.

    Compatibility shape from the x402scan discovery spec (version 1, absolute
    resource URLs); ``ownershipProofs`` is the wallet the payments settle to and
    ``instructions`` says how to actually buy, because the list alone does not.
    """
    return {
        "version": 1,
        "resources": [public_resource(tier["path"]) for tier in TOOL_TIERS],
        "ownershipProofs": [X402_PAY_TO] if X402_PAY_TO else [],
        "instructions": (
            "Each resource is sold per request over x402 v2 (scheme exact, "
            f"{X402_NETWORK}, USDC). An unpaid request returns HTTP 402 with "
            "the terms in the PAYMENT-REQUIRED header; retry the same URL as "
            "POST with a PAYMENT-SIGNATURE header. No account or API key."
        ),
    }


def llms_txt() -> str:
    """``/llms.txt`` — what an agent reads before it crawls a human site."""
    lines = [
        "# Kiseki",
        "",
        "> Trip documents for crews — and paid, per-request trip generation for",
        "> autonomous agents.",
        "",
        "Kiseki is a web app where a crew plans a trip as one living document.",
        "Two stateless tools are sold to agents per request over x402 on Base",
        "mainnet, in USDC. There is no account and no API key: an unpaid request",
        "answers HTTP 402 with the terms in the PAYMENT-REQUIRED header, and the",
        "same URL is retried as POST with a signed PAYMENT-SIGNATURE header.",
        "",
        "## Paid tools",
        "",
    ]
    for tier in TOOL_TIERS:
        lines.append(
            f"- {tier['summary']} — {tier['price']} per request: "
            f"POST {public_resource(tier['path'])}"
        )
    lines += [
        "",
        "## Machine-readable",
        "",
        f"- OpenAPI: {public_resource(OPENAPI_PATH)}",
        f"- x402 discovery: {public_resource(WELL_KNOWN_X402_PATH)}",
        f"- Status, model and prices: {public_resource(ROUTE_STATUS)}",
        "",
        "## Notes",
        "",
        f"- The human site is {PUBLIC_BASE_URL}/.",
        "- Trip links under /t/ are private: not indexed, and disallowed to crawlers.",
        "- Place data authors the document; no place identifiers are returned.",
        "",
    ]
    return "\n".join(lines)


def bazaar_extension(tier: dict[str, Any]) -> dict[str, Any]:
    """The Bazaar discovery extension for one tool (#487).

    An indexer marks a 402 without an input schema as non-invocable, i.e. it
    lists the URL and no buyer can call it. The input schema comes from the
    same pydantic model FastAPI validates against, so it cannot describe a
    different body than the one the route accepts.
    """
    from x402.extensions.bazaar import OutputConfig, declare_discovery_extension

    return declare_discovery_extension(
        input=tier["example"],
        input_schema=tier["brief"].model_json_schema(),
        body_type="json",
        output=OutputConfig(example=tier["output_example"]),
    )


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


#: Set only by :func:`install_payment_gate`. A configured payTo that failed to
#: install (bad facilitator, missing CDP key) must NOT leave the routes free —
#: indistinguishable from "off" is exactly the fail-open this guards against.
_GATE_INSTALLED = False
_GATE_ERROR: str | None = None


def tools_ready() -> bool:
    """True only when the gate is actually installed and a model is configured."""
    return bool(TOOLS_MODEL_KEY and _GATE_INSTALLED)


def _require_ready() -> None:
    if not TOOLS_MODEL_KEY:
        raise ToolsUnavailable("model credential is not configured")
    if not X402_PAY_TO:
        raise ToolsUnavailable("payment gate is not configured")
    if not _GATE_INSTALLED:
        raise ToolsUnavailable(
            "payment gate failed to install" + (f": {_GATE_ERROR}" if _GATE_ERROR else "")
        )


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

_SYSTEM = (
    "You are Kiseki's trip planner. You answer with ONE JSON object and nothing "
    "else — no prose, no markdown fences.\n"
    "Hard rules:\n"
    "- Only real, existing places. Never invent a name, an address or a coordinate.\n"
    "- If you are not confident of a place's coordinates, use null for both lat and lng.\n"
    "- Never output place IDs, URLs, prices, booking references or opening hours.\n"
    "- Keep every text field under 240 characters.\n"
)


def _model_call(user: str, *, max_tokens: int) -> str:
    """One OpenAI-compatible chat completion. Blocking; callers are sync routes."""
    if not TOOLS_MODEL_KEY:
        raise ToolsUnavailable("model credential is not configured")
    payload = {
        "model": TOOLS_MODEL,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {TOOLS_MODEL_KEY}",
        "Content-Type": "application/json",
        # OpenCode routes/sessions are keyed on this; harmless elsewhere.
        "x-opencode-session": "kiseki-tools",
        "User-Agent": "kiseki-tools/1.0",
    }
    try:
        with httpx.Client(timeout=TOOLS_MODEL_TIMEOUT) as client:
            response = client.post(
                f"{TOOLS_MODEL_URL}/chat/completions", json=payload, headers=headers
            )
    except httpx.HTTPError as exc:  # network, timeout, DNS
        raise GenerationError(f"model request failed: {type(exc).__name__}") from exc
    if response.status_code != 200:
        # 404/410 means the provider refused the MODEL, not this plan. hy4-flash-free
        # was retired this way on 2026-11-30 (410 ModelDeprecated, "Use hy4-flash
        # instead"): every call failed identically until the default was changed.
        if response.status_code in (404, 410):
            detail = ""
            try:
                detail = str((response.json().get("error") or {}).get("message") or "")
            except (ValueError, AttributeError, TypeError):
                pass
            raise ModelUnavailable(
                f"model {TOOLS_MODEL!r} is unavailable (HTTP {response.status_code})"
                + (f": {detail[:200]}" if detail else "")
            )
        raise GenerationError(f"model answered {response.status_code}")
    try:
        body = response.json()
        choice = body["choices"][0]
        content = choice["message"].get("content") or ""
        reason = choice.get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise GenerationError("model returned an unreadable body") from exc
    if not content and reason == "length":
        # Measured on OpenCode Go (2026-11-29): hy4-flash-free spends its whole
        # budget on hidden reasoning and returns an EMPTY answer at 2.4k *and*
        # 8k tokens. Name the failure instead of retrying into the same wall.
        raise GenerationError(
            "model budget exhausted by reasoning before any answer "
            "(reasoning-heavy model; use a chat model such as glm-5.3-flash)"
        )
    return content


def _json_object(text: str) -> dict[str, Any]:
    """Extract the first JSON object from a model reply (tolerates fences)."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if start < 0 or end <= start:
        raise GenerationError("model did not return a JSON object")
    try:
        parsed = json.loads(stripped[start : end + 1])
    except ValueError as exc:
        raise GenerationError("model returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise GenerationError("model returned JSON that is not an object")
    return parsed


def _generate(
    user_prompt: str, validate, *, max_tokens: int
) -> tuple[dict[str, Any], list[str]]:
    """Ask, parse, validate — one retry with the validator's complaints appended.

    The retry is the whole reason a free model is acceptable here: the second
    turn sees exactly what was wrong ("day 3 is empty", "dates are not
    consecutive") instead of guessing again from scratch.
    """
    prompt = user_prompt
    problems: list[str] = []
    for _ in range(2):
        try:
            raw = _model_call(prompt, max_tokens=max_tokens)
        except ModelUnavailable:
            # A retired model id fails every call the same way; a retry only doubles
            # the latency before the same 502 reaches the buyer.
            raise
        document = _json_object(raw)
        problems = validate(document)
        if not problems:
            return document, []
        prompt = (
            user_prompt
            + "\n\nYour previous answer was rejected for these reasons:\n- "
            + "\n- ".join(problems[:8])
            + "\nReturn a corrected JSON object only."
        )
    raise GenerationError("plan failed validation twice: " + "; ".join(problems[:4]))


# ---------------------------------------------------------------------------
# Brief rendering
# ---------------------------------------------------------------------------


def _brief_prompt(brief: BriefFields, *, with_dates: bool) -> str:
    parts = [f"Request: {brief.prompt.strip()}"]
    if brief.region:
        parts.append(f"Region: {brief.region.strip()}")
    if brief.days:
        parts.append(f"Days: exactly {brief.days}")
    if brief.interests:
        parts.append("Interests: " + ", ".join(i.strip() for i in brief.interests if i.strip()))
    parts.append(f"Pace: {brief.pace}")
    if with_dates and isinstance(brief, TripBrief):
        last = brief.start_date + timedelta(days=brief.days - 1)
        parts.append(f"Start date: {brief.start_date.isoformat()} (last day {last.isoformat()})")
    return "\n".join(parts)


_ITINERARY_SHAPE = """
Return this JSON shape:
{"title": str, "summary": str,
 "days": [{"label": str, "theme": str,
           "places": [{"name": str, "why": str,
                       "lat": number|null, "lng": number|null,
                       "address": str|null}]}]}
Rules: 3-5 places per day, ordered as they should be visited. Grouping by day
is a visiting order, NOT a calendar: no dates, no times, no bookings.
"""

_TRIP_SHAPE = """
Return this JSON shape:
{"title": str, "summary": str, "start_date": "YYYY-MM-DD", "timezone": str,
 "days": [{"date": "YYYY-MM-DD", "title": str,
           "blocks": [{"kind": "activity"|"drive"|"stay"|"meal",
                       "title": str, "text": str,
                       "place": {"name": str, "lat": number|null,
                                 "lng": number|null, "address": str|null}|null}]}],
 "todos": [{"text": str}]}
Rules: one entry per day, consecutive from start_date. 2-5 blocks per day.
Todos are pre-trip admin only (permits, bookings, gear) — at most 8.
"""


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------

_ALLOWED_KINDS = {"activity", "drive", "stay", "meal"}


def _clean_text(value: Any, limit: int = 400) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _coord(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not (-180.0 <= number <= 180.0):
        return None
    return number


def _place_problems(place: Any, where: str, problems: list[str]) -> None:
    if not isinstance(place, dict):
        problems.append(f"{where}: place is not an object")
        return
    if not _clean_text(place.get("name")):
        problems.append(f"{where}: place has no name")
    lat, lng = _coord(place.get("lat")), _coord(place.get("lng"))
    if (lat is None) != (lng is None):
        problems.append(f"{where}: lat/lng must both be numbers or both null")


def _validate_common(
    document: dict[str, Any],
    *,
    expect_days: int | None,
    max_days: int,
    require_day_places: bool,
) -> list[str]:
    """Checks both shapes share: a day list, a title, real places, no repeats."""
    problems: list[str] = []
    days = document.get("days")
    if not isinstance(days, list) or not days:
        return ["'days' must be a non-empty list"]
    if len(days) > max_days:
        problems.append(f"too many days ({len(days)} > {max_days})")
    if expect_days is not None and len(days) != expect_days:
        problems.append(f"expected exactly {expect_days} days, got {len(days)}")
    if not _clean_text(document.get("title")):
        problems.append("'title' is required")
    if require_day_places:
        for index, day in enumerate(days, start=1):
            if not isinstance(day, dict):
                problems.append(f"day {index} is not an object")
                continue
            items = day.get("places")
            if not isinstance(items, list) or not items:
                problems.append(f"day {index} has no places")
                continue
            for position, entry in enumerate(items, start=1):
                _place_problems(entry, f"day {index} place {position}", problems)
    total = 0
    seen: set[str] = set()
    for entry in _iter_places(document):
        name = _clean_text(entry.get("name"))
        key = name.casefold()
        if key and key in seen:
            problems.append(f"duplicate place '{name}'")
        seen.add(key)
        total += 1
    if total > MAX_PLACES_TOTAL:
        problems.append(f"too many places ({total} > {MAX_PLACES_TOTAL})")
    return problems


def validate_itinerary(document: dict[str, Any], *, expect_days: int | None) -> list[str]:
    """The cheap tier: every day needs at least one real place."""
    return _validate_common(
        document,
        expect_days=expect_days,
        max_days=MAX_DAYS_ITINERARY,
        require_day_places=True,
    )


def validate_trip(document: dict[str, Any], *, brief: TripBrief) -> list[str]:
    """The expensive tier: shared checks plus the calendar and block shape."""
    problems = _validate_common(
        document,
        expect_days=brief.days,
        max_days=MAX_DAYS_TRIP,
        require_day_places=False,
    )
    if problems:
        return problems
    expected = [brief.start_date + timedelta(days=offset) for offset in range(brief.days)]
    got: list[date] = []
    for index, day in enumerate(document.get("days") or [], start=1):
        raw = day.get("date") if isinstance(day, dict) else None
        try:
            got.append(date.fromisoformat(str(raw)))
        except (TypeError, ValueError):
            problems.append(f"day {index} has an invalid date ({raw!r})")
            return problems
        blocks = day.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            problems.append(f"day {index} has no blocks")
            continue
        if len(blocks) > 8:
            problems.append(f"day {index} has too many blocks ({len(blocks)})")
        for position, block in enumerate(blocks, start=1):
            if not isinstance(block, dict):
                problems.append(f"day {index} block {position} is not an object")
                continue
            if _clean_text(block.get("title")) == "":
                problems.append(f"day {index} block {position} has no title")
            if block.get("kind") not in _ALLOWED_KINDS:
                problems.append(f"day {index} block {position} has an unknown kind")
            if block.get("place") is not None:
                _place_problems(block["place"], f"day {index} block {position}", problems)
    if got and got != expected:
        problems.append(
            "dates must be consecutive from "
            f"{brief.start_date.isoformat()}: expected "
            f"{expected[0].isoformat()}..{expected[-1].isoformat()}"
        )
    return problems


# ---------------------------------------------------------------------------
# Grounding
# ---------------------------------------------------------------------------


def _iter_places(document: dict[str, Any]):
    """Yield every place dict in either document shape."""
    for day in document.get("days") or []:
        if not isinstance(day, dict):
            continue
        for entry in day.get("places") or []:
            if isinstance(entry, dict):
                yield entry
        for block in day.get("blocks") or []:
            if isinstance(block, dict) and isinstance(block.get("place"), dict):
                yield block["place"]


def _ground_places(document: dict[str, Any], *, cap: int | None = None) -> int:
    """Fill missing coordinates from Places, capped and never stored.

    Returns the number of lookups actually made. Deliberately keeps only
    ``name``/``address``/``lat``/``lng`` from the provider answer: a place ID
    or Maps URI in a sold artefact turns a document into a data feed, which is
    exactly what the provider terms forbid (docs/agent-tools-x402.md).
    """
    lookups = 0
    resolved: set[str] = set()
    anchor: tuple[float, float] | None = None
    for place in _iter_places(document):
        lat, lng = _coord(place.get("lat")), _coord(place.get("lng"))
        name = _clean_text(place.get("name"), 160)
        key = name.casefold()
        # Resolve even when the model offered coordinates: a model-written pin
        # is plausible prose, not a measurement, and a wrong pin is exactly the
        # defect this tool exists to prevent. The cap bounds provider spend.
        if not name or key in resolved or lookups >= (cap or TOOLS_MAX_PLACE_LOOKUPS):
            if lat is not None and lng is not None:
                anchor = (lat, lng)
            continue
        resolved.add(key)
        lookups += 1
        found = places.search_place(name, near=anchor)
        if not found:
            if lat is not None and lng is not None:
                anchor = (lat, lng)
            continue
        found_lat, found_lng = _coord(found.get("lat")), _coord(found.get("lng"))
        if found_lat is None or found_lng is None:
            continue
        place["lat"], place["lng"] = found_lat, found_lng
        if not _clean_text(place.get("address")) and found.get("address"):
            place["address"] = _clean_text(found["address"], 200)
        anchor = (found_lat, found_lng)
    return lookups


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _pretty_coords(place: dict[str, Any]) -> str:
    lat, lng = _coord(place.get("lat")), _coord(place.get("lng"))
    if lat is None or lng is None:
        return ""
    return f"{lat:.5f}, {lng:.5f}"


def render_itinerary(document: dict[str, Any], *, meta: dict[str, Any]) -> str:
    lines = [f"# {_clean_text(document.get('title'), 160)}", ""]
    summary = _clean_text(document.get("summary"), 600)
    if summary:
        lines += [summary, ""]
    for index, day in enumerate(document.get("days") or [], start=1):
        heading = _clean_text(day.get("label"), 80) or f"Day {index}"
        theme = _clean_text(day.get("theme"), 120)
        lines += [f"## {heading}" + (f" — {theme}" if theme else ""), ""]
        for position, place in enumerate(day.get("places") or [], start=1):
            name = _clean_text(place.get("name"), 160)
            why = _clean_text(place.get("why"), 300)
            lines.append(f"{position}. **{name}**" + (f" — {why}" if why else ""))
            detail = " · ".join(
                part
                for part in (_clean_text(place.get("address"), 200), _pretty_coords(place))
                if part
            )
            if detail:
                lines.append(f"   {detail}")
        lines.append("")
    return "\n".join(lines) + _footer(meta)


def render_trip(document: dict[str, Any], *, meta: dict[str, Any]) -> str:
    lines = [f"# {_clean_text(document.get('title'), 160)}", ""]
    summary = _clean_text(document.get("summary"), 600)
    if summary:
        lines += [summary, ""]
    for day in document.get("days") or []:
        day_date = _clean_text(day.get("date"), 20)
        title = _clean_text(day.get("title"), 120)
        lines += [f"## {day_date}" + (f" — {title}" if title else ""), ""]
        for block in day.get("blocks") or []:
            kind = _clean_text(block.get("kind"), 20) or "activity"
            block_title = _clean_text(block.get("title"), 160)
            text = _clean_text(block.get("text"), 600)
            lines.append(f"- **{block_title}** _({kind})_" + (f" — {text}" if text else ""))
            place = block.get("place")
            if isinstance(place, dict):
                detail = " · ".join(
                    part
                    for part in (
                        _clean_text(place.get("name"), 160),
                        _clean_text(place.get("address"), 200),
                        _pretty_coords(place),
                    )
                    if part
                )
                if detail:
                    lines.append(f"  {detail}")
        lines.append("")
    todos = [item for item in (document.get("todos") or []) if isinstance(item, dict)]
    if todos:
        lines += ["## Before you go", ""]
        for item in todos:
            text = _clean_text(item.get("text"), 200)
            if text:
                lines.append(f"- [ ] {text}")
        lines.append("")
    return "\n".join(lines) + _footer(meta)


def _footer(meta: dict[str, Any]) -> str:
    return (
        "\n---\n"
        f"_Generated by Kiseki ({meta.get('source', 'kiseki.konnektr.io')}) on "
        f"{meta['generated_at']}. Place data: {ATTRIBUTION['place_data']}. "
        "No place identifiers are included; verify access and hours before "
        "travelling._\n"
    )


# ---------------------------------------------------------------------------
# Handlers (wired in main.py)
# ---------------------------------------------------------------------------


def _client_of(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _paywall_meta(tool: str, *, price: str | None) -> dict[str, Any]:
    return {
        "tool": tool,
        "model": TOOLS_MODEL,
        "payment": {
            "scheme": "exact",
            "network": X402_NETWORK,
            "price": price,
        }
        if price
        else None,
    }


def run_itinerary(brief: ItineraryBrief, request: Request) -> dict[str, Any]:
    """Cheap tier: a day-grouped itinerary, no dates and no admin."""
    _require_ready()
    if not allow("tools:itinerary", _client_of(request), limit=6, window=60.0):
        raise HTTPException(status_code=429, detail="Too many requests")
    prompt = _brief_prompt(brief, with_dates=False) + _ITINERARY_SHAPE
    document, _ = _generate(
        prompt,
        lambda doc: validate_itinerary(doc, expect_days=brief.days),
        max_tokens=TOOLS_MAX_TOKENS_ITINERARY,
    )
    lookups = _ground_places(document, cap=TOOLS_LOOKUPS_ITINERARY)
    meta = _paywall_meta("itinerary", price=X402_PRICE_ITINERARY)
    meta.update(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": len(document.get("days") or []),
            "places": sum(1 for _ in _iter_places(document)),
            "place_lookups": lookups,
            "attribution": ATTRIBUTION,
        }
    )
    return {"markdown": render_itinerary(document, meta=meta), "meta": meta}


def run_trip(brief: TripBrief, request: Request) -> dict[str, Any]:
    """Expensive tier: a dated day/block plan plus its markdown rendering."""
    _require_ready()
    if not allow("tools:trip", _client_of(request), limit=2, window=60.0):
        raise HTTPException(status_code=429, detail="Too many requests")
    prompt = _brief_prompt(brief, with_dates=True) + _TRIP_SHAPE
    document, _ = _generate(
        prompt,
        lambda doc: validate_trip(doc, brief=brief),
        max_tokens=TOOLS_MAX_TOKENS_TRIP,
    )
    lookups = _ground_places(document, cap=TOOLS_LOOKUPS_TRIP)
    meta = _paywall_meta("trip", price=X402_PRICE_TRIP)
    meta.update(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "start_date": brief.start_date.isoformat(),
            "days": len(document.get("days") or []),
            "places": sum(1 for _ in _iter_places(document)),
            "place_lookups": lookups,
            "attribution": ATTRIBUTION,
        }
    )
    return {
        "markdown": render_trip(document, meta=meta),
        "plan": document,
        "meta": meta,
    }


# ---------------------------------------------------------------------------
# x402 gate
# ---------------------------------------------------------------------------


def gate_routes() -> dict[str, Any]:
    """The x402 route map — POST sells each tool, GET is its discovery probe.

    One ``RouteConfig`` per path, referenced under both verbs: the offer an
    unpaid GET is answered with is the *same object* the POST challenge is built
    from (price, network, ``payTo``, ``resource``), so the two can never drift
    (#483). Raises ``ImportError`` without the optional x402 extra.
    """
    from x402.http import PaymentOption
    from x402.http.types import RouteConfig

    itinerary = RouteConfig(
        accepts=[
            PaymentOption(
                scheme="exact",
                price=X402_PRICE_ITINERARY,
                network=X402_NETWORK,
                pay_to=X402_PAY_TO,
            )
        ],
        resource=public_resource(ROUTE_ITINERARY),
        description=(
            "Kiseki itinerary: a prompt/region -> markdown itinerary with "
            "real places, no dates and no todos."
        ),
        mime_type="application/json",
        service_name="kiseki-tools",
        tags=["travel", "itinerary", "markdown"],
        unpaid_response_body=unpaid_challenge,
        extensions=bazaar_extension(TOOL_TIERS[0]),
    )
    trip = RouteConfig(
        accepts=[
            PaymentOption(
                scheme="exact",
                price=X402_PRICE_TRIP,
                network=X402_NETWORK,
                pay_to=X402_PAY_TO,
            )
        ],
        resource=public_resource(ROUTE_TRIP),
        description=(
            "Kiseki trip: a brief with dates -> full day/block plan plus "
            "markdown (dates, places, pre-trip todos)."
        ),
        mime_type="application/json",
        service_name="kiseki-tools",
        tags=["travel", "trip", "markdown"],
        unpaid_response_body=unpaid_challenge,
        extensions=bazaar_extension(TOOL_TIERS[1]),
    )
    return {
        f"POST {ROUTE_ITINERARY}": itinerary,
        f"POST {ROUTE_TRIP}": trip,
        f"GET {ROUTE_ITINERARY}": itinerary,
        f"GET {ROUTE_TRIP}": trip,
    }


def install_payment_gate(app) -> bool:
    """Attach the x402 middleware to the two tool routes.

    Returns False (and leaves the app untouched) when ``X402_PAY_TO`` is
    unset — the handlers still refuse to run via :func:`_require_ready`, so an
    unconfigured deployment can never serve the tools for free.

    The import lives here rather than at module scope so a deployment without
    the optional package still boots (and answers 503), instead of failing to
    start the whole app.
    """
    global _GATE_ERROR, _GATE_INSTALLED
    if not X402_PAY_TO:
        return False
    try:
        from x402.http import FacilitatorConfig, HTTPFacilitatorClient
        from x402.http.middleware.fastapi import PaymentMiddlewareASGI
        from x402.mechanisms.evm.exact import ExactEvmServerScheme
        from x402.server import x402ResourceServer

        routes = gate_routes()
    except ImportError:  # pragma: no cover - deployment without the extra
        return False

    # Auth: CDP (default) needs a per-request, path-bound JWT, so it is passed
    # as an AuthProvider rather than a static header. A facilitator that takes a
    # static bearer still works via X402_FACILITATOR_TOKEN.
    import os as _os

    auth_provider = None
    # A default PATH is not a configured key: check that the file is really there.
    has_cdp_key = _os.path.exists(X402_CDP_KEY_FILE) or bool(
        X402_CDP_KEY_ID and X402_CDP_PRIVATE_KEY
    )
    if has_cdp_key:
        try:
            from .cdp_auth import CDPAuthProvider

            auth_provider = CDPAuthProvider()
        except Exception as exc:  # missing/invalid key -> stay closed
            _GATE_ERROR = f"CDP key unusable ({type(exc).__name__})"
            return False
    config = FacilitatorConfig(url=X402_FACILITATOR_URL, auth_provider=auth_provider)
    if auth_provider is None and X402_FACILITATOR_TOKEN:
        token = X402_FACILITATOR_TOKEN
        config = {"url": X402_FACILITATOR_URL,
                  "create_headers": lambda: {"Authorization": f"Bearer {token}"}}
    facilitator = HTTPFacilitatorClient(config)
    server = x402ResourceServer(facilitator)
    server.register(X402_NETWORK, ExactEvmServerScheme())

    try:
        app.add_middleware(PaymentMiddlewareASGI, routes=routes, server=server)
    except Exception as exc:  # pragma: no cover - middleware/SDK failure
        _GATE_ERROR = f"middleware rejected the routes ({type(exc).__name__})"
        return False
    _GATE_INSTALLED = True
    return True


def gate_status() -> dict[str, Any]:
    """Read-only description used by /api/tools/status and the docs."""
    return {
        "ready": tools_ready(),
        "model": TOOLS_MODEL if TOOLS_MODEL_KEY else None,
        "payment": {
            "configured": _GATE_INSTALLED,
            "pay_to_set": bool(X402_PAY_TO),
            "error": _GATE_ERROR,
            "network": X402_NETWORK,
            "facilitator": X402_FACILITATOR_URL,
            "prices": {"itinerary": X402_PRICE_ITINERARY, "trip": X402_PRICE_TRIP},
        },
    }


def reset_rate_limits() -> None:  # pragma: no cover - test seam
    """Clear the in-process limiter (tests only)."""
    from .ratelimit import reset

    reset()
