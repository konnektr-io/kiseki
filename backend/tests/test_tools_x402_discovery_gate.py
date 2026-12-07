"""Gate-level proof for #483/#484: one offer for both verbs, and a GET is never charged.

The unit tests in ``test_tools_x402.py`` prove the route map and the no-gate
handler. This one proves the *wired* behaviour end to end: the real app with the
x402 middleware installed against a facilitator stub, measuring

* the app's own route table (both tool paths carry GET and POST),
* the PAYMENT-REQUIRED bytes of an unpaid GET vs an unpaid POST (md5 equality —
  the anti-drift guarantee, one ``RouteConfig`` per path),
* ``resource.url`` scheme (https) and the offer terms,
* a GET that arrives WITH a verified payment -> 405 + ``Allow: POST``,
* the facilitator's settle counter stays 0 (a discovery probe is never charged),

The app reads its payment config at import time, so the probe runs in a fresh
subprocess rather than fighting the module cache.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("x402", reason="the gate needs the paid-tools extra installed")

BACKEND = Path(__file__).resolve().parents[1]

HARNESS = textwrap.dedent(
    '''
    import base64, hashlib, json, os, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    CALLS = {"supported": 0, "verify": 0, "settle": 0}
    PAY_TO = "0x663952620CEeF96C9Ebe9B5002Cc5910A7CD8FFd"


    class Stub(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/supported"):
                CALLS["supported"] += 1
                self._json({"kinds": [{"x402Version": 2, "scheme": "exact",
                                       "network": "eip155:8453"}]})
            else:
                self.send_response(404); self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            if self.path.startswith("/verify"):
                CALLS["verify"] += 1
                self._json({"isValid": True, "payer": "0x" + "ab" * 20})
            elif self.path.startswith("/settle"):
                CALLS["settle"] += 1
                self._json({"success": True, "transaction": "0x" + "cd" * 32,
                            "network": "eip155:8453", "payer": "0x" + "ab" * 20})
            else:
                self.send_response(404); self.end_headers()


    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    os.environ.update({
        "X402_PAY_TO": PAY_TO,
        "X402_NETWORK": "eip155:8453",
        "X402_FACILITATOR_URL": f"http://127.0.0.1:{port}",
        "X402_CDP_KEY_FILE": "/nonexistent/cdp-key.json",
        "KISEKI_TOOLS_MODEL_KEY": "unused-dummy-key",
    })

    from fastapi.testclient import TestClient
    from app import tools
    from app.main import app

    client = TestClient(app)
    out = {"gate_installed": bool(tools._GATE_INSTALLED), "paths": {}, "calls": CALLS}

    for route in app.routes:
        p = getattr(route, "path", "")
        if p.startswith("/api/tools"):
            out.setdefault("routes", {}).setdefault(p, [])
            out["routes"][p] = sorted(set(out["routes"][p]) | set(route.methods or []))

    for path in (tools.ROUTE_ITINERARY, tools.ROUTE_TRIP):
        g = client.get(path)
        po = client.post(path, json={})
        gh = g.headers.get("payment-required", "")
        ph = po.headers.get("payment-required", "")
        offer = json.loads(base64.b64decode(gh)) if gh else {}
        acc = (offer.get("accepts") or [{}])[0]
        entry = {
            "get_status": g.status_code,
            "post_status": po.status_code,
            "get_md5": hashlib.md5(gh.encode()).hexdigest(),
            "post_md5": hashlib.md5(ph.encode()).hexdigest(),
            "headers_identical": bool(gh) and gh == ph,
            "resource_url": (offer.get("resource") or {}).get("url"),
            "body": g.json(),
            "scheme": acc.get("scheme"),
            "network": acc.get("network"),
            "amount": acc.get("amount"),
            "extensions": sorted((offer.get("extensions") or {}).keys()),
            "bazaar_method": (
                ((offer.get("extensions") or {}).get("bazaar") or {})
                .get("info", {})
                .get("input", {})
                .get("method")
            ),
        }
        payload = {
            "x402Version": 2,
            "payload": {"signature": "0x" + "11" * 65,
                        "authorization": {"from": "0x" + "ef" * 20,
                                          "to": acc.get("payTo"),
                                          "value": acc.get("amount"),
                                          "validAfter": "0",
                                          "validBefore": "9999999999",
                                          "nonce": "0x" + "22" * 32}},
            "accepted": acc,
        }
        before = dict(CALLS)
        paid = client.get(path, headers={
            "PAYMENT-SIGNATURE": base64.b64encode(json.dumps(payload).encode()).decode()})
        entry["paid_get_status"] = paid.status_code
        entry["paid_get_allow"] = paid.headers.get("allow")
        entry["paid_get_settle_delta"] = CALLS["settle"] - before["settle"]
        entry["paid_get_verify_delta"] = CALLS["verify"] - before["verify"]
        out["paths"][path] = entry

    out["browser_get"] = {
        "status": client.get(tools.ROUTE_ITINERARY, headers={
            "User-Agent": "Mozilla/5.0", "Accept": "text/html"}).status_code,
    }
    srv.shutdown()
    print("RESULT " + json.dumps(out))
    '''
)


def _probe() -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", HARNESS],
        cwd=str(BACKEND),
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")][-1]
    return json.loads(line[len("RESULT "):])


def test_paid_paths_are_discoverable_and_a_paid_get_is_never_settled():
    out = _probe()
    assert out["gate_installed"] is True

    # 1. every paid path answers GET as well as POST; status stays GET-only
    assert out["routes"]["/api/tools/itinerary"] == ["GET", "POST"]
    assert out["routes"]["/api/tools/trip"] == ["GET", "POST"]
    assert out["routes"]["/api/tools/status"] == ["GET"]

    for path in ("/api/tools/itinerary", "/api/tools/trip"):
        entry = out["paths"][path]

        # 2. the unpaid GET is the offer, and it is the SAME offer the POST gets
        assert entry["get_status"] == 402
        assert entry["post_status"] == 402
        assert entry["headers_identical"], "GET and POST challenges drifted"
        assert entry["get_md5"] == entry["post_md5"]
        assert entry["body"]["method"] == "POST"
        assert "PAYMENT-SIGNATURE" in entry["body"]["hint"]

        # 3. the advertised resource is the https public URL, not the request's
        assert entry["resource_url"] == f"https://kiseki.konnektr.io{path}"
        assert entry["scheme"] == "exact"
        assert entry["network"] == "eip155:8453"
        assert entry["amount"] in ("500000", "2000000")

        # 3b. the challenge advertises HOW to call the tool, not just its price:
        # an indexer marks a 402 without an input schema as non-invocable (#487).
        assert entry["extensions"] == ["bazaar"]
        assert entry["bazaar_method"] == "POST"

        # 4. a GET that pays anyway is refused honestly — and never settled
        assert entry["paid_get_status"] == 405
        assert entry["paid_get_allow"] == "POST"
        assert entry["paid_get_verify_delta"] == 1
        assert entry["paid_get_settle_delta"] == 0, "a discovery GET was charged"

    assert out["calls"]["settle"] == 0
    assert out["browser_get"]["status"] == 402
