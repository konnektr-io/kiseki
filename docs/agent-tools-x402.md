# Paid agent tools (x402) — `POST /api/tools/itinerary` and `/api/tools/trip`

Status: **enabled in production** — `payTo` and the model credential are configured and
both routes answer `402` with a payable offer. Verify keylessly, never from this page:
`GET /api/tools/status` returns readiness, network and the live prices.
[#477](https://github.com/konnektr-io/kiseki/issues/477) is history (the build), not status.

Kiseki already has an agent surface for *humans* ([#421](https://github.com/konnektr-io/kiseki/issues/421):
MCP, the human's own credential). These two routes are the other front door: for
autonomous agents that cannot sign in as a user. They are sold **per request** with
[x402](https://x402.org) — no account, no API key, no wallet is issued to the buyer.

They are a different product from [#307](https://github.com/konnektr-io/kiseki/issues/307)
(print-on-demand booklets), and adjacent to it: the same trip content, sold as a
document instead of paper.

## Two tiers

| | `POST /api/tools/itinerary` | `POST /api/tools/trip` |
|---|---|---|
| Price (default) | `$0.50` | `$2.00` |
| Output | markdown: places grouped per day, in visiting order | markdown + `plan` (dated day/block structure) |
| Calendar | none — grouping only | consecutive dates from `start_date` |
| Admin | none | `todos` (pre-trip: permits, bookings, gear; ≤ 8) |
| Model calls | 1 (+1 retry) | 1 (+1 retry) |
| Places lookups | ≤ 8 | ≤ 12 |

Cheap tier request:

```json
{"prompt": "Four days in northern Iceland in February, waterfalls and hot springs",
 "region": "Iceland", "days": 4,
 "interests": ["waterfalls", "hot springs"], "pace": "normal"}
```

Expensive tier request: the same plus `"start_date": "2027-02-15"` (`days` required).

Cheap tier response (`$0.50`, place lookups capped at 8; this is a real run, compared field by field in `tests/test_tools_x402.py`):

```json
{
  "markdown": "# Four days in northern Iceland\n...",
  "meta": {
    "tool": "itinerary",
    "model": "deepseek-v4.1-flash",
    "payment": {"scheme": "exact", "network": "eip155:8453", "price": "$0.50"},
    "generated_at": "2026-11-29T18:00:00+00:00",
    "days": 4,
    "places": 14,
    "place_lookups": 8,
    "attribution": {
      "place_data": "Google Maps Platform",
      "note": "Places were used to author this document; no place identifiers are returned. Verify opening hours and access before travelling."
    }
  }
}
```

The expensive tier returns the same `meta` shape with `"tool": "trip"`, `"price": "$2.00"`,
`"place_lookups"` up to 12, an extra `"start_date"`, and a top-level `plan`.

> This page is the explanation; `GET /api/tools/status` is authoritative. The network,
> the `payTo` and the prices are whatever the live challenge advertises (`PAYMENT-REQUIRED`
> on an unpaid `POST`). The JSON above is a real response from this code — the tests
> regenerate it and compare it field by field — but the offer is what the challenge says,
> so copy the offer, not the example.

`/api/tools/trip` additionally returns `plan` (title, summary, start_date, timezone,
days[date, title, blocks[kind, title, text, place]], todos). `plan` is **not** a
persisted Kiseki trip: nothing is written, no account is created, no claim token is
minted.

`GET /api/tools/status` is free and read-only: readiness, network, facilitator and
prices. It never exposes the credential.

## Discovery: a `GET` on either tool URL shows the offer

The resource URL is the only handle an agent has on a tool, and the first thing a
crawler — or a human clicking the link — sends is a plain `GET`. That used to answer
`404 {"detail": "Not Found"}`, which is indistinguishable from a tool that does not
exist, and kept the route out of catalogue indexing ([#483](https://github.com/konnektr-io/kiseki/issues/483)).
Both tool paths are now registered for `GET` as well:

| Request | Answer |
|---|---|
| `GET` (no payment, non-browser) | `402` + the **same** `PAYMENT-REQUIRED` challenge a `POST` gets, plus a JSON body naming the `POST` + `PAYMENT-SIGNATURE` retry and linking `/docs`, `/openapi.json`, `/api/tools/status` |
| `GET` from a browser (`text/html` + `Mozilla`) | `402` + the x402 paywall page, so a human who opens the link sees a price, not a dead end |
| `GET` **with** a signed payment | `405` + `Allow: POST` — a GET produces no document |
| `POST` | unchanged: `402`, then the sold document |

The offer is not a second implementation: the `GET` and the `POST` are two keys over
**one** `RouteConfig`, so the challenge bytes are identical (verified by comparing the
`PAYMENT-REQUIRED` header of both verbs). And a discovery probe is never charged — the
middleware cancels settlement on any response `>= 400`, so the `405` of a paid `GET`
settles nothing (measured against a facilitator stub: `verify` 1, `settle` 0).
`GET /api/tools/status` stays free.

The `resource.url` in the challenge is pinned to `PUBLIC_BASE_URL` rather than derived
from the request: behind Envoy the request arrives as plain HTTP, and a challenge that
advertises `http://` while the buyer called `https://` is a mismatched offer (reported by
Tallow 2026-11-29 from the live `PAYMENT-REQUIRED` bytes).

## Discovery beyond the endpoint: the site now tells an agent what is for sale

An endpoint-level `402` is necessary but not sufficient. Measured against production on
2026-12-07: `/` is the human marketing page (18,307 bytes, **zero** occurrences of `agent`,
`x402`, `USDC` or a price), `/llms.txt` and `/.well-known/x402` answered `404`, the OpenAPI
operations declared neither a `402` nor a price, and `robots.txt` answered GPTBot, ClaudeBot,
PerplexityBot and friends with `Disallow: /`. An agent that started at the front door — or a
registry that listed the root — learned nothing about the tools.

| Surface | Now answers |
|---|---|
| `GET /llms.txt` | what Kiseki is, both tiers, prices, how to pay, and links to the machine-readable docs |
| `GET /.well-known/x402` | `{"version":1,"resources":[both tool URLs],"ownershipProofs":[payTo]}` |
| `/openapi.json` (paid ops) | declared `402` + `x-payment-info` (fixed USD amount, `protocols: [{"x402": {"scheme": "exact", "network": …}}]`) + `security: []` on the paid POSTs; the free GETs say `security: []` explicitly |
| `PAYMENT-REQUIRED` | additionally carries the **Bazaar** discovery extension: input method/body type plus the JSON Schema generated from the same pydantic model the route validates |
| `GET /robots.txt` | AI crawlers may read the public site; `/t/`, `/api/` and `/media/` stay closed |

Every value is generated from `X402_PRICE_ITINERARY` / `X402_PRICE_TRIP`, `X402_PAY_TO`,
`X402_NETWORK` and `PUBLIC_BASE_URL`; `tests/test_agent_discovery_surface.py` fails if a
surface drifts from the gate.

`x-payment-info.protocols` is a list of **records**, not strings. The audit tool the index documents
(`@agentcash/discovery`) types it as `record<string, unknown>[]`; a bare `["x402"]` fails that
schema, the block silently falls back to legacy parsing, and the price is lost with it — the route
reads as paid with no price hint. Verified against a fixture spec before and after the fix.

The Bazaar extension is not decoration: indexes that follow the x402scan discovery spec mark a
`402` without an input schema as non-invocable — the URL is listed and skipped as a purchasable
route. The extension is what makes the endpoint *callable* rather than merely *discovered*.
`x402[extensions]` (jsonschema + idna) is therefore a runtime extra of the existing dependency.

## Payment flow

1. Buyer `POST`s the brief without payment → `402` + `PAYMENT-REQUIRED` header
   (base64 JSON, x402 v2) describing the exact amount, asset, network and `payTo`.
   A `GET` on the same URL answers the same challenge (discovery — see above).
2. Buyer signs the payment and retries with `PAYMENT-SIGNATURE`.
3. The x402 middleware asks the facilitator to `verify`, runs the handler, then asks
   it to `settle`; the response carries `PAYMENT-RESPONSE`.

Nothing about the wallet or settlement lives in Kiseki beyond the facilitator client
(in the middleware). Kiseki's own code never receives a private key.

Config (all optional; **absent = closed**):

| Variable | Default | Notes |
|---|---|---|
| `X402_PAY_TO` | *(unset)* | Unset ⇒ gate not installed and both routes answer 503 |
| `X402_NETWORK` | `eip155:8453` | Base mainnet |
| `X402_FACILITATOR_URL` | `https://facilitator.payai.network` | Public, no credential, verifies+settles on `eip155:8453`. CDP is the opt-in alternative (indexes Bazaar) and needs the key below |
| `X402_CDP_KEY_FILE` | `/var/run/secrets/kiseki/cdp-key.json` | Mounted CDP Secret key; absent ⇒ CDP not used. Never committed |
| `X402_PRICE_ITINERARY` / `X402_PRICE_TRIP` | `$0.50` / `$2.00` | x402 money strings |
| `KISEKI_TOOLS_MODEL_KEY` | *(unset)* | Unset ⇒ 503 (no free path) |
| `KISEKI_TOOLS_MODEL` | `deepseek-v4.1-flash` | Paid reasoning model — large budget required (below) |
| `KISEKI_TOOLS_MODEL_URL` | `https://opencode.ai/zen/go/v1` | OpenAI-compatible |
| `KISEKI_TOOLS_LOOKUPS_ITINERARY` / `_TRIP` | `8` / `12` | Hard caps — these are the cost ceiling |

**Fail-closed is the whole security model.** The routes are new paths; the existing
public trip routes stay anonymous and free. If either the model credential or
`X402_PAY_TO` is missing the handlers answer `503` before generating anything, so
there is no configuration in which the same output is reachable without paying.

## Model choice — measured, not assumed

Measured on OpenCode Go against this exact prompt (2026-11-29):

| Model | Result |
|---|---|
| `hy4-flash-free` @ 2 400 / 8 000 max_tokens | **empty answer** — the whole budget went to hidden reasoning, `finish_reason=length` |
| `hy4-flash-free` @ 16 000 | works: 2 442 chars, 8 663 reasoning tokens, ~50 s |
| `hy4-flash-free` @ 24 000 | works: full plan, ~72 s, 9–10k reasoning tokens |
| `deepseek-v4.1-flash` @ 4 000 | truncated (309 chars, 3 930 reasoning tokens) |
| `glm-5.3-flash` @ 4 000 | works, no reasoning, 18.5 s — but bills the plan |

The free lane did not survive: on **2026-11-30** `hy4-flash-free` answered
**HTTP 410 `ModelDeprecated`** ("Model hy4-flash-free has been deprecated. Use
hy4-flash instead") on every call, with or without a session header. A
deployment still pointing at it answers `502` to paying buyers, so the default
is now **`deepseek-v4.1-flash`** — paid, but ~$0.12 / $0.48 per 1M in/out
tokens, i.e. a few cents for a whole plan.

`deepseek-v4.1-flash` is still a reasoning model and spends 4–10k tokens
thinking before it writes; at a small `max_tokens` the answer is silently
truncated or empty. Budgets are therefore 24 000 (itinerary) and 40 000 (trip),
with a 180 s read timeout, and `_generate` retries once on a validation failure.
A retired model id is **not** retried: `_model_call` raises `ModelUnavailable`
on 404/410 and the route fails once instead of calling twice. The value is
Kiseki's validator, not the model's deliberation; the model id is configuration.

## Licence rules (why the output looks like this)

Decided 2026-11-29. The output is a **document**, not a data feed:

* Places content may be written into the document — name, address, coordinate as
  prose, the way a human writing an itinerary would use it. Attribution is rendered
  in the footer.
* No `place_id`, no `googleMapsUri`, no provider URLs in the response or the
  markdown. Those are the fields that would turn a document into a resale of the
  Places API (EEA ToS 3.3.1(b) "sell, resell, sublicense, transfer, or distribute";
  3.3.2(a) "pre-fetch, index, store, reshare, or rehost").
* Nothing Places-derived is persisted or cached by these tools.
* Lookups are capped (12/call, deduped by name) — one trip, not a geocoding grid.
* No provider passthrough is sold here: no weather endpoint, no HERE routes, no raw
  place search. Weather would need a commercial Open-Meteo subscription; HERE grants
  no resale right; the public Nominatim forbids reselling geocoding results.

Coordinates are **always re-resolved** through Places rather than trusted from the
model: a model-written pin is plausible prose, and a wrong pin is exactly the defect
this tool exists to prevent. If the lookup fails, the model's coordinates are kept
and the failure is silent — the document is still a document.

## Cost and price

Marginal cost is one model call plus the Places lookups:

* model: `deepseek-v4.1-flash` at $0.12 / $0.48 per 1M in/out tokens — a full
  itinerary is **≈$0.005** in answer tokens plus reasoning, a trip well under
  **$0.03**
* Places API Text Search (Pro), which is the SKU this field mask bills:
  **$32.00 / 1 000 requests = $0.032 each** (5 000 free per month)
* worst case per call: itinerary 8 × $0.032 = **$0.256**, trip 12 × $0.032 = **$0.384**

Prices are set above that ceiling, not at it: **$0.50** (≈2× the itinerary worst
case) and **$2.00** (≈5× the trip worst case). The rest is pod time and the risk
that a provider price rises; neither tier can lose money on a settled call. A
full Kiseki *agent* run (the profile, 91–453 model calls) costs roughly $0.50–2.00
in tokens and is deliberately NOT what these endpoints run — they call one cheap
model, not the chat relay.

## Not in this change

* Persisting a generated trip, claim tokens, or any per-buyer record.
* A discovery/listing entry (x402 Bazaar metadata) beyond the route descriptions.

(Selling the tools *is* live — the `402`/`PAYMENT-REQUIRED` offer is what a buyer sees on
`kiseki.konnektr.io` today; only the two items above remain out of scope.)
