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
