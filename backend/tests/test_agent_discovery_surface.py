"""Discovery surface (#487) — the paid offer must be findable by an agent.

Before this, ``/`` was a human marketing page with zero mentions of the tools,
``/llms.txt`` and ``/.well-known/x402`` were 404, the OpenAPI operations carried
no price, and robots.txt told every AI crawler ``Disallow: /``. These tests pin
the surface *and* its single source of truth: every price and URL in the
machine-readable documents comes from the same constants the x402 gate signs.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app import tools
from app.main import app

client = TestClient(app)


def _openapi() -> dict:
    return client.get("/openapi.json").json()


def test_llms_txt_is_served_and_names_both_tiers():
    response = client.get("/llms.txt")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for tier in tools.TOOL_TIERS:
        assert tools.public_resource(tier["path"]) in body
        assert tier["price"] in body, f"llms.txt omits the {tier['name']} price"
    assert tools.public_resource(tools.OPENAPI_PATH) in body
    assert tools.public_resource(tools.WELL_KNOWN_X402_PATH) in body
    # An agent should never be sent to plain HTTP: the offer is signed over https.
    assert "http://" not in body


def test_well_known_x402_lists_the_sold_resources():
    response = client.get(tools.WELL_KNOWN_X402_PATH)

    assert response.status_code == 200
    payload = response.json()
    assert payload["version"] == 1
    assert payload["resources"] == [
        tools.public_resource(tier["path"]) for tier in tools.TOOL_TIERS
    ]
    assert all(url.startswith("https://") for url in payload["resources"])
    # The settlement wallet is the ownership proof an indexer checks.
    assert isinstance(payload["ownershipProofs"], list)
    if tools.X402_PAY_TO:
        assert tools.X402_PAY_TO in payload["ownershipProofs"]
    else:
        assert payload["ownershipProofs"] == []


def test_openapi_paid_operations_carry_price_and_a_402():
    """x402scan's discovery spec: 402 response + x-payment-info per paid op."""
    schema = _openapi()

    for tier in tools.TOOL_TIERS:
        operation = schema["paths"][tier["path"]]["post"]
        assert "402" in operation["responses"], f"{tier['path']} declares no 402"

        info = operation["x-payment-info"]
        assert info["protocols"] == [
            {"x402": {"scheme": "exact", "network": tools.X402_NETWORK}}
        ]
        assert info["price"] == {
            "mode": "fixed",
            "currency": "USD",
            "amount": tier["price"].lstrip("$"),
        }
        # No credential is required: the payment is the credential.
        assert operation["security"] == []


def test_protocols_are_records_not_strings():
    """The index validator types ``protocols`` as ``record<string, unknown>[]``.

    A bare ``["x402"]`` fails that schema, the block falls back to legacy parsing
    and the price disappears with it — the route reads as paid with no price
    hint. Pin the shape the validator accepts, not the one the prose suggests.
    """
    info = tools.payment_info("$0.50")

    assert isinstance(info["protocols"], list) and info["protocols"]
    for protocol in info["protocols"]:
        assert isinstance(protocol, dict) and protocol, "a protocol must be a record"
    assert list(info["protocols"][0]) == ["x402"]
    assert info["price"] == {"mode": "fixed", "currency": "USD", "amount": "0.50"}


def test_free_tool_routes_declare_public_security():
    """Free routes say ``security: []``; an omission reads as an unfinished spec."""
    schema = _openapi()

    for path in ("/api/tools/status", "/api/tools/itinerary", "/api/tools/trip"):
        assert schema["paths"][path]["get"]["security"] == [], path


def test_price_atomic_matches_the_usdc_units():
    assert tools.price_atomic("$0.50") == "500000"
    assert tools.price_atomic("$2.00") == "2000000"
    assert tools.price_atomic("0.01") == "10000"


def test_robots_no_longer_hides_the_site_from_ai_crawlers():
    body = client.get("/robots.txt").text

    assert "User-agent: *" in body
    assert "Disallow: /t/" in body
    assert "Disallow: /api/" in body
    assert "Disallow: /media/" in body
    # A bare "Disallow: /" under any agent is the regression this test exists for.
    for line in body.splitlines():
        assert line.strip() != "Disallow: /", "an agent is still locked out entirely"
    assert "/llms.txt" in body  # the comment tells a reader where to start


def test_discovery_documents_do_not_drift_from_the_gate():
    """A price change must move llms.txt, well-known and OpenAPI together."""
    body = client.get("/llms.txt").text
    payload = client.get(tools.WELL_KNOWN_X402_PATH).json()
    schema = _openapi()

    for tier in tools.TOOL_TIERS:
        assert tier["price"] in body
        assert tools.public_resource(tier["path"]) in payload["resources"]
        documented = schema["paths"][tier["path"]]["post"]["x-payment-info"]["price"]
        assert documented["amount"] == tier["price"].lstrip("$")


def test_bazaar_extension_uses_the_route_model():
    """The advertised input schema must be the body the route validates."""
    extension = tools.bazaar_extension(tools.TOOL_TIERS[0])
    assert "bazaar" in extension
    assert extension["bazaar"]["schema"] is not None
    info = extension["bazaar"]["info"]
    assert info["input"]["bodyType"] == "json"
    assert "prompt" in json.dumps(info["input"]["body"])


def test_gate_route_map_carries_the_bazaar_extension():
    """Both verbs share one RouteConfig, and it advertises the input schema."""
    import pytest

    pytest.importorskip("x402", reason="the gate needs the paid-tools extra")
    routes = tools.gate_routes()

    assert set(routes) == {
        f"POST {tools.ROUTE_ITINERARY}",
        f"POST {tools.ROUTE_TRIP}",
        f"GET {tools.ROUTE_ITINERARY}",
        f"GET {tools.ROUTE_TRIP}",
    }
    assert routes[f"POST {tools.ROUTE_ITINERARY}"] is routes[f"GET {tools.ROUTE_ITINERARY}"]
    for route in routes.values():
        assert route.extensions and "bazaar" in route.extensions
