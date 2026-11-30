"""Paid agent tools (#477) — generation, validation, grounding and fail-closed.

The endpoints are deliberately unit-tested with a stubbed model: no test calls
a real provider or Places. What IS pinned here is the behaviour that makes the
tools sellable:

* an unconfigured deployment answers 503 and generates nothing (fail-closed —
  there is no free path to the same output);
* a model answer that fails validation is retried once, then refused with 502 —
  never shipped as-is;
* the sold artefact carries no place identifiers (no ``placeId`` /
  ``googleMapsUri``), only names, addresses and coordinates as prose;
* Places lookups are capped per call (a document, not a geocoding feed);
* dates must be consecutive from the brief's ``start_date``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import places as places_mod
from app import tools
from app.main import app
from app.ratelimit import reset as reset_rate_limits

client = TestClient(app)

BRIEF = {"prompt": "Plan three days around Reykjavik", "region": "Iceland", "days": 3}

ITINERARY = {
    "title": "Reykjavik and the south coast",
    "summary": "Waterfalls, black sand and a hot spring, in visiting order.",
    "days": [
        {
            "label": "Day 1",
            "theme": "City and coast",
            "places": [
                {"name": "Hallgrimskirkja", "why": "Start with the tower view",
                 "lat": 64.1417, "lng": -21.9266, "address": "Hallgrimstorg 1"},
                {"name": "Harpa", "why": "Concert hall on the harbour",
                 "lat": 64.1505, "lng": -21.9326, "address": "Austurbakki 2"},
            ],
        },
        {
            "label": "Day 2",
            "theme": "Golden Circle",
            "places": [
                {"name": "Thingvellir", "why": "Rift valley walk",
                 "lat": 64.2559, "lng": -21.1300, "address": None},
                {"name": "Geysir", "why": "Strokkur erupts every few minutes",
                 "lat": 64.3104, "lng": -20.3024, "address": None},
            ],
        },
        {
            "label": "Day 3",
            "theme": "South coast",
            "places": [
                {"name": "Seljalandsfoss", "why": "Walk behind the water",
                 "lat": 63.6156, "lng": -19.9887, "address": None},
            ],
        },
    ],
}


def _trip_from(itinerary: dict) -> dict:
    """Wrap the itinerary places into a dated day/block plan."""
    days = []
    for index, day in enumerate(itinerary["days"]):
        days.append(
            {
                "date": f"2027-02-{15 + index:02d}",
                "title": day["theme"],
                "blocks": [
                    {
                        "kind": "activity",
                        "title": place["name"],
                        "text": place["why"],
                        "place": place,
                    }
                    for place in day["places"]
                ],
            }
        )
    return {
        "title": itinerary["title"],
        "summary": itinerary["summary"],
        "start_date": "2027-02-15",
        "timezone": "Atlantic/Reykjavik",
        "days": days,
        "todos": [{"text": "Book a rental car with winter tyres"}],
    }


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_rate_limits()
    tools.reset_rate_limits()
    # Ready by default for these tests; individual tests opt out.
    monkeypatch.setattr(tools, "TOOLS_MODEL_KEY", "test-key", raising=True)
    monkeypatch.setattr(tools, "X402_PAY_TO", "0x0000000000000000000000000000000000000001")
    # The middleware is installed at import time (env is unset in CI), so the
    # installed flag is what the handlers actually check.
    monkeypatch.setattr(tools, "_GATE_INSTALLED", True)
    monkeypatch.setattr(tools, "_GATE_ERROR", None)
    yield


def _stub_model(monkeypatch, document: dict) -> None:
    monkeypatch.setattr(tools, "_model_call", lambda *a, **k: json.dumps(document))


def test_public_resource_is_https():
    """The challenge must advertise the public origin, not the internal scheme."""
    assert tools.public_resource(tools.ROUTE_ITINERARY).startswith("https://")
    assert tools.public_resource(tools.ROUTE_TRIP) == tools.PUBLIC_BASE_URL + tools.ROUTE_TRIP
    assert "http://" not in tools.public_resource(tools.ROUTE_TRIP).replace("https://", "")


def test_status_reports_readiness():
    body = client.get("/api/tools/status").json()
    assert body["ready"] is True
    assert body["payment"]["configured"] is True
    assert body["payment"]["prices"]["itinerary"].startswith("$")


def test_unconfigured_model_is_closed(monkeypatch):
    monkeypatch.setattr(tools, "TOOLS_MODEL_KEY", "")
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 503
    assert "model" in response.json()["detail"]


def test_configured_payto_without_installed_gate_is_closed(monkeypatch):
    """A payTo that did not produce a working middleware must NOT serve free."""
    monkeypatch.setattr(tools, "_GATE_INSTALLED", False)
    monkeypatch.setattr(tools, "_GATE_ERROR", "CDP key unusable (CDPKeyError)")
    _stub_model(monkeypatch, ITINERARY)
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 503
    assert "failed to install" in response.json()["detail"]
    assert client.get("/api/tools/status").json()["ready"] is False


def test_unconfigured_payment_is_closed(monkeypatch):
    monkeypatch.setattr(tools, "X402_PAY_TO", "")
    _stub_model(monkeypatch, ITINERARY)
    assert client.post("/api/tools/itinerary", json=BRIEF).status_code == 503
    assert client.post("/api/tools/trip", json={**BRIEF, "start_date": "2027-02-15"}).status_code == 503


def test_itinerary_markdown(monkeypatch):
    _stub_model(monkeypatch, ITINERARY)
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 200, response.text
    body = response.json()
    markdown = body["markdown"]
    assert markdown.startswith("# Reykjavik and the south coast")
    assert "## Day 1 — City and coast" in markdown
    assert "Hallgrimskirkja" in markdown
    assert "Google Maps Platform" in markdown
    assert body["meta"]["days"] == 3
    assert body["meta"]["places"] == 5
    # No calendar and no admin in the cheap tier.
    assert "2027-" not in markdown
    assert "[ ]" not in markdown


def test_sold_artefact_has_no_place_identifiers(monkeypatch):
    document = json.loads(json.dumps(ITINERARY))
    document["days"][0]["places"][0].update(
        {"placeId": "ChIJabc123", "googleMapsUri": "https://maps.google.com/?cid=1"}
    )
    _stub_model(monkeypatch, document)
    body = client.post("/api/tools/itinerary", json=BRIEF).json()
    assert "ChIJabc123" not in json.dumps(body)
    assert "googleMapsUri" not in body["markdown"]
    assert "maps.google.com" not in body["markdown"]


def test_invalid_answer_is_retried_then_refused(monkeypatch):
    calls = {"n": 0}

    def always_invalid(*_args, **_kwargs):
        calls["n"] += 1
        return json.dumps({"title": "x", "days": []})

    monkeypatch.setattr(tools, "_model_call", always_invalid)
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 502
    assert calls["n"] == 2  # one retry, then refuse — never shipped as-is


def test_retry_recovers(monkeypatch):
    answers = [json.dumps({"title": "x", "days": []}), json.dumps(ITINERARY)]

    def first_bad_then_good(*_args, **_kwargs):
        return answers.pop(0)

    monkeypatch.setattr(tools, "_model_call", first_bad_then_good)
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 200
    assert "Day 3" in response.json()["markdown"]


def test_retired_model_is_not_retried(monkeypatch):
    """A provider-side 410 means the model id is gone: one call, then a 502.

    hy4-flash-free answered exactly this on 2026-11-30. Retrying spends the same
    minute twice and still fails, so the retired model must surface immediately.
    """
    calls = {"n": 0}

    def retired(*_args, **_kwargs):
        calls["n"] += 1
        raise tools.ModelUnavailable("model 'hy4-flash-free' is unavailable (HTTP 410)")

    monkeypatch.setattr(tools, "_model_call", retired)
    response = client.post("/api/tools/itinerary", json=BRIEF)
    assert response.status_code == 502
    assert calls["n"] == 1


def test_deprecated_model_body_is_named(monkeypatch):
    """410 carries the provider's reason; the operator must see it, not "answered 410"."""

    class _Response:
        status_code = 410

        def json(self):
            return {
                "error": {
                    "type": "ModelDeprecated",
                    "message": "Model hy4-flash-free has been deprecated. Use hy4-flash instead.",
                }
            }

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, *_args, **_kwargs):
            return _Response()

    monkeypatch.setattr(tools, "TOOLS_MODEL_KEY", "test-key")
    monkeypatch.setattr(tools, "TOOLS_MODEL", "hy4-flash-free")
    monkeypatch.setattr(tools.httpx, "Client", lambda *_a, **_k: _Client())

    with pytest.raises(tools.ModelUnavailable) as caught:
        tools._model_call("plan something", max_tokens=64)
    message = str(caught.value)
    assert "hy4-flash-free" in message
    assert "deprecated" in message


def test_place_lookups_are_capped(monkeypatch):
    lookups = {"n": 0}

    def fake_search(name, *, near=None, radius_m=None):
        lookups["n"] += 1
        return {"name": name, "address": "Somewhere", "lat": 1.0, "lng": 2.0}

    monkeypatch.setattr(places_mod, "search_place", fake_search)
    document = json.loads(json.dumps(ITINERARY))
    # Every place loses its coordinates, and there are more places than the cap.
    for day in document["days"]:
        day["places"] = [
            {"name": f"Place {day['label']} {i}", "why": "x", "lat": None, "lng": None}
            for i in range(1, 11)
        ]
    _stub_model(monkeypatch, document)
    reset_rate_limits()
    body = client.post("/api/tools/itinerary", json=BRIEF).json()
    assert lookups["n"] == tools.TOOLS_LOOKUPS_ITINERARY
    assert body["meta"]["place_lookups"] == tools.TOOLS_LOOKUPS_ITINERARY


def test_trip_markdown_and_consecutive_dates(monkeypatch):
    _stub_model(monkeypatch, _trip_from(ITINERARY))
    response = client.post(
        "/api/tools/trip", json={**BRIEF, "start_date": "2027-02-15"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "## 2027-02-15 — City and coast" in body["markdown"]
    assert "- [ ] Book a rental car with winter tyres" in body["markdown"]
    assert body["plan"]["start_date"] == "2027-02-15"
    assert body["meta"]["days"] == 3


def test_trip_rejects_non_consecutive_dates(monkeypatch):
    broken = _trip_from(ITINERARY)
    broken["days"][1]["date"] = "2027-02-20"  # gap
    _stub_model(monkeypatch, broken)
    response = client.post("/api/tools/trip", json={**BRIEF, "start_date": "2027-02-15"})
    assert response.status_code == 502
    assert "consecutive" in response.json()["detail"]


def test_trip_rejects_wrong_day_count(monkeypatch):
    _stub_model(monkeypatch, _trip_from(ITINERARY))
    response = client.post(
        "/api/tools/trip", json={**BRIEF, "days": 5, "start_date": "2027-02-15"}
    )
    assert response.status_code == 502


def test_rate_limit_is_enforced(monkeypatch):
    _stub_model(monkeypatch, ITINERARY)
    for _ in range(6):
        assert client.post("/api/tools/itinerary", json=BRIEF).status_code == 200
    assert client.post("/api/tools/itinerary", json=BRIEF).status_code == 429


def test_brief_is_validated():
    assert client.post("/api/tools/itinerary", json={"prompt": "x"}).status_code == 422
    assert (
        client.post("/api/tools/itinerary", json={**BRIEF, "days": 99}).status_code == 422
    )


def test_doc_offers_the_configured_network_and_prices():
    """`docs/agent-tools-x402.md` must not drift from the constants the gate uses (#480).

    The page is what a buyer copies, so a stale ``network`` or ``price`` inside its
    example is worse than stale prose: it produces a payment offer for the wrong chain
    at the wrong amount. Pin the doc to the same constants the challenge is built from,
    and keep the retired values out.
    """
    doc = (
        Path(__file__).resolve().parent.parent.parent / "docs" / "agent-tools-x402.md"
    ).read_text(encoding="utf-8")

    assert tools.X402_NETWORK in doc, f"doc omits the configured network {tools.X402_NETWORK}"
    assert tools.X402_PRICE_ITINERARY in doc, "doc omits the configured itinerary price"
    assert tools.X402_PRICE_TRIP in doc, "doc omits the configured trip price"

    # Retired values: Base Sepolia and the pre-launch $0.10 itinerary price.
    assert "84532" not in doc, "doc still advertises Base Sepolia"
    assert "$0.10" not in doc, "doc still advertises the retired $0.10 price"


# ---------------------------------------------------------------------------
# The published example must be a real generation (#480 follow-up)
# ---------------------------------------------------------------------------

DOC_PATH = Path(__file__).resolve().parent.parent.parent / "docs" / "agent-tools-x402.md"


def _doc_json_blocks() -> list[dict]:
    import re

    text = DOC_PATH.read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)```", text, re.S)
    return [json.loads(block) for block in blocks]


def _fake_request():
    """A request with a real client header, so the per-client limiter is exercised."""

    class _Req:
        headers = {"x-forwarded-for": "203.0.113.7"}
        client = None

    return _Req()


def _itinerary_document(days: int = 4, per_day: tuple[int, ...] = (4, 4, 3, 3)) -> dict:
    """A document with exactly ``sum(per_day)`` distinct places — the doc example's shape."""
    document_days = []
    for day_index in range(days):
        count = per_day[day_index]
        document_days.append(
            {
                "label": f"Day {day_index + 1}",
                "theme": "Coast and hot springs",
                "places": [
                    {
                        "name": f"Place {day_index + 1}-{position + 1}",
                        "why": "Because it is worth the detour.",
                        "lat": None,
                        "lng": None,
                        "address": None,
                    }
                    for position in range(count)
                ],
            }
        )
    return {
        "title": "Four days in northern Iceland",
        "summary": "Waterfalls and hot springs, in visiting order.",
        "days": document_days,
    }


def _trip_document(days: int = 3, blocks_per_day: int = 5) -> dict:
    from datetime import date, timedelta

    start = date(2027, 2, 15)
    out_days = []
    for day_index in range(days):
        blocks = [
            {
                "kind": "activity",
                "title": f"Stop {day_index + 1}-{position + 1}",
                "text": "A short walk from the car park.",
                "place": {
                    "name": f"Trip place {day_index + 1}-{position + 1}",
                    "lat": None,
                    "lng": None,
                    "address": None,
                },
            }
            for position in range(blocks_per_day)
        ]
        out_days.append(
            {
                "date": (start + timedelta(days=day_index)).isoformat(),
                "title": f"Day {day_index + 1}",
                "blocks": blocks,
            }
        )
    return {
        "title": "Three days in northern Iceland",
        "summary": "Waterfalls and hot springs.",
        "start_date": start.isoformat(),
        "timezone": "Atlantic/Reykjavik",
        "days": out_days,
        "todos": [{"text": "Book a car with winter tyres"}],
    }


def test_doc_itinerary_example_is_a_real_generation(monkeypatch):
    """The cheap-tier example in the docs must be what the code actually returns.

    #480 was a doc promising Base Sepolia at $0.10 while the service sold 8453 at
    $0.50, and its example also carried the trip tier's lookup cap. Pinning the
    prose to the constants was not enough: the JSON block a buyer copies has to be
    reproducible. This runs the real handler with a stubbed model and Places and
    compares the result to the published example, field by field.
    """
    example = next(block for block in _doc_json_blocks() if "meta" in block)

    document = _itinerary_document()
    monkeypatch.setattr(tools, "_model_call", lambda *a, **k: json.dumps(document))

    looked_up: list[str] = []

    def _search(name: str, near=None):
        looked_up.append(name)
        return {"lat": 65.0 + len(looked_up) / 1000, "lng": -18.0, "address": "Iceland"}

    monkeypatch.setattr(tools.places, "search_place", _search)

    brief = tools.ItineraryBrief(
        prompt="Four days in northern Iceland in February, waterfalls and hot springs",
        region="Iceland",
        days=4,
        interests=["waterfalls", "hot springs"],
        pace="normal",
    )
    result = tools.run_itinerary(brief, _fake_request())

    assert set(result) == set(example), "the example advertises fields the response does not have"
    assert set(result["meta"]) == set(example["meta"]), "meta shape drifted from the example"

    # The numbers a buyer reasons about: the counts, the cap, the offer.
    assert result["meta"]["days"] == example["meta"]["days"] == 4
    assert result["meta"]["places"] == example["meta"]["places"] == 14
    assert result["meta"]["place_lookups"] == example["meta"]["place_lookups"]
    assert result["meta"]["place_lookups"] == tools.TOOLS_LOOKUPS_ITINERARY
    assert len(looked_up) == result["meta"]["place_lookups"], "the cap is not what was spent"

    assert result["meta"]["tool"] == example["meta"]["tool"] == "itinerary"
    assert result["meta"]["payment"]["scheme"] == example["meta"]["payment"]["scheme"]
    assert result["meta"]["payment"]["network"] == example["meta"]["payment"]["network"]
    assert result["meta"]["payment"]["network"] == tools.X402_NETWORK
    assert result["meta"]["payment"]["price"] == example["meta"]["payment"]["price"]
    assert result["meta"]["payment"]["price"] == tools.X402_PRICE_ITINERARY
    assert result["meta"]["model"] == example["meta"]["model"] == tools.TOOLS_MODEL
    assert set(result["meta"]["attribution"]) == set(example["meta"]["attribution"])

    # The sold artefact is a document, not a feed: no provider identifiers.
    body = json.dumps(result)
    assert "placeId" not in body and "place_id" not in body
    assert "googleMapsUri" not in body


def test_doc_trip_example_is_a_real_generation(monkeypatch):
    """The expensive tier must match how the doc describes it: plan + one extra meta key."""
    example = next(block for block in _doc_json_blocks() if "meta" in block)

    document = _trip_document()
    monkeypatch.setattr(tools, "_model_call", lambda *a, **k: json.dumps(document))

    looked_up: list[str] = []

    def _search(name: str, near=None):
        looked_up.append(name)
        return {"lat": 65.0 + len(looked_up) / 1000, "lng": -18.0, "address": "Iceland"}

    monkeypatch.setattr(tools.places, "search_place", _search)

    brief = tools.TripBrief(
        prompt="Three days in northern Iceland in February",
        region="Iceland",
        days=3,
        start_date="2027-02-15",
        interests=["waterfalls"],
        pace="normal",
    )
    result = tools.run_trip(brief, _fake_request())

    assert "plan" in result, "the doc promises a top-level plan"
    # ``plan`` is the validated document with Places coordinates filled in — the
    # model's own pins are re-resolved, so compare structure and grounding.
    assert result["plan"]["title"] == document["title"]
    assert len(result["plan"]["days"]) == len(document["days"])
    assert result["plan"]["days"][0]["blocks"][0]["place"]["lat"] is not None
    assert result["meta"]["tool"] == "trip"
    assert result["meta"]["payment"]["price"] == tools.X402_PRICE_TRIP
    assert result["meta"]["payment"]["network"] == tools.X402_NETWORK
    assert len(looked_up) == result["meta"]["place_lookups"]
    assert result["meta"]["place_lookups"] == tools.TOOLS_LOOKUPS_TRIP
    assert result["meta"]["place_lookups"] > example["meta"]["place_lookups"], (
        "the doc promises the trip tier a larger lookup budget than the cheap tier"
    )

    # "the same meta shape ... an extra start_date"
    assert set(result["meta"]) - set(example["meta"]) == {"start_date"}
    assert result["meta"]["start_date"] == "2027-02-15"


# ---------------------------------------------------------------------------
# Discovery (#483) — GET on a paid path must not read as a dead URL
# ---------------------------------------------------------------------------


def _gate_is_installed() -> bool:
    """Is the x402 middleware on this import of the app?

    The gate is installed at import time from the environment, so CI (unset)
    has no middleware and a developer shell that exports ``X402_PAY_TO`` does.
    A GET must be discoverable either way — only the status code differs.
    """
    return any(
        getattr(getattr(item, "cls", None), "__name__", "") == "PaymentMiddlewareASGI"
        for item in app.user_middleware
    )


def test_get_on_a_paid_path_is_discovery_not_404():
    """A crawler's plain GET must not read as a tool that does not exist."""
    for path in (tools.ROUTE_ITINERARY, tools.ROUTE_TRIP):
        response = client.get(path)
        if _gate_is_installed():
            # The middleware answers the unpaid GET with the same offer a POST
            # gets — the resource is discoverable exactly where people look.
            assert response.status_code == 402, response.text
            assert response.headers.get("payment-required"), "challenge header missing"
            assert response.json()["method"] == "POST"
            continue
        # No middleware (the suite's own configuration): the app must still
        # answer the GET honestly instead of letting the SPA catch-all 404 it.
        assert response.status_code == 405, response.text
        assert response.headers["allow"] == "POST"
        body = response.json()
        assert body["detail"] == "Method Not Allowed"
        assert body["method"] == "POST"
        assert body["resource"] == tools.public_resource(path)
        assert body["status"] == tools.ROUTE_STATUS
        assert body["docs"] == tools.DOCS_PATH
        assert body["openapi"] == tools.OPENAPI_PATH
        assert "POST" in body["hint"]


def test_status_stays_free_and_readable():
    """The discovery GET must not turn the one free route into a paid one."""
    response = client.get(tools.ROUTE_STATUS)
    assert response.status_code == 200
    assert response.json()["ready"] is True


def test_openapi_documents_the_discovery_get():
    """`/openapi.json` is one of the two links the 405 body points at."""
    schema = client.get("/openapi.json").json()
    for path in (tools.ROUTE_ITINERARY, tools.ROUTE_TRIP):
        operations = schema["paths"][path]
        assert {"get", "post"} <= set(operations), operations
        assert {"402", "405"} <= set(operations["get"]["responses"])


def test_gate_registers_get_with_the_same_offer_as_post():
    """One ``RouteConfig`` per path serves both verbs — the offer cannot drift."""
    pytest.importorskip("x402")
    routes = tools.gate_routes()
    assert set(routes) == {
        f"POST {tools.ROUTE_ITINERARY}",
        f"POST {tools.ROUTE_TRIP}",
        f"GET {tools.ROUTE_ITINERARY}",
        f"GET {tools.ROUTE_TRIP}",
    }
    for path in (tools.ROUTE_ITINERARY, tools.ROUTE_TRIP):
        assert routes[f"GET {path}"] is routes[f"POST {path}"], (
            "the discovery GET must reuse the POST's offer, not a copy of it"
        )
        config = routes[f"POST {path}"]
        assert config.resource == tools.public_resource(path)
        assert config.unpaid_response_body is tools.unpaid_challenge


def test_discovery_bodies_point_at_post_and_the_free_documents():
    class _UnpaidContext:
        path = tools.ROUTE_TRIP
        method = "GET"

    unpaid = tools.unpaid_challenge(_UnpaidContext())
    assert unpaid.content_type == "application/json"
    assert unpaid.body["error"] == "Payment required"
    assert unpaid.body["method"] == "POST"
    assert unpaid.body["resource"] == tools.public_resource(tools.ROUTE_TRIP)
    assert tools.ROUTE_STATUS in unpaid.body.values()
    assert "PAYMENT-SIGNATURE" in unpaid.body["hint"]

    paid = tools.method_not_allowed_body(tools.ROUTE_TRIP)
    assert paid["allow"] == "POST"
    assert paid["docs"] == tools.DOCS_PATH
    assert paid["openapi"] == tools.OPENAPI_PATH
    assert "not charged" in paid["hint"]
