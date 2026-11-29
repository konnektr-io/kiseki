"""Kiseki backend configuration.

All paths are overridable via env vars so the container can point at a
PVC-mounted data dir while local dev uses the repo's `backend/data`.
"""

import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent

# Legacy scratch path for local authoring scripts (trip_to_graph.py,
# seed_graph.py, migrate_assets_to_s3.py). Not used by the app runtime —
# the graph is the only store. These files are git-ignored.
TRIPS_DIR = Path(os.environ.get("KISEKI_TRIPS_DIR", BACKEND_DIR / "data" / "trips"))

# Trip media (covers, gallery images), served under /media/<trip>/<file>.
# P0 legacy local assets dir (dev / old checkouts); repo assets removed (#47).
# The local store only activates when this dir exists AND S3 env is unset.
ASSETS_DIR = Path(os.environ.get("KISEKI_ASSETS_DIR", BACKEND_DIR / "data" / "assets"))

# P1 media backend — S3-compatible Garage object storage (issue #47).
# When all four are set, /media/<trip>/<file> streams from the bucket instead
# of the (now-removed) local assets dir. Bucket is private; this proxy is the
# only reader, so media inherits trip-level ACL (enforced here, expanded in #64).
# Mirrored into the pod via a Kubernetes Secret named `kiseki-s3` (home-k8s).
KISEKI_S3_ENDPOINT = os.environ.get("KISEKI_S3_ENDPOINT", "")
KISEKI_S3_BUCKET = os.environ.get("KISEKI_S3_BUCKET", "")
KISEKI_S3_ACCESS_KEY = os.environ.get("KISEKI_S3_ACCESS_KEY", "")
KISEKI_S3_SECRET_KEY = os.environ.get("KISEKI_S3_SECRET_KEY", "")
KISEKI_S3_REGION = os.environ.get("KISEKI_S3_REGION", "us-east-1")

# Built SPA (frontend/dist copied here by the Dockerfile or manually).
STATIC_DIR = Path(os.environ.get("KISEKI_STATIC_DIR", Path(__file__).resolve().parent / "static"))

# HERE Location Services — Routing v8 (server-side geometry + live drive time,
# issue #15, 2026-09: replaces Google Directions — MapLibre is HERE-official and
# HERE has no non-Google-map restriction; creds set in the container via the
# kiseki-here secret; absent → routes simply don't render).
HERE_ACCESS_KEY_ID = os.environ.get("HERE_ACCESS_KEY_ID", "")
HERE_ACCESS_KEY_SECRET = os.environ.get("HERE_ACCESS_KEY_SECRET", "")
HERE_TOKEN_ENDPOINT_URL = os.environ.get(
    "HERE_TOKEN_ENDPOINT_URL", "https://account.api.here.com/oauth2/token"
)
HERE_ROUTES_URL = os.environ.get(
    "HERE_ROUTES_URL", "https://router.hereapi.com/v8/routes"
)

# Google Places API (New) — live web-only overlay (rating / review snippets /
# photos, issue #95). The key stays server-side (kiseki-maps secret); the
# browser talks to /api/places/* proxies only. Nothing Google-derived is ever
# persisted (references/google-places-compliance.md — place_id is the only
# storable field); the caches here are transient display caches, not storage.
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
GOOGLE_PLACES_URL = os.environ.get(
    "GOOGLE_PLACES_URL", "https://places.googleapis.com/v1"
)

# Port the app listens on (used to build the base URL for Playwright).
# NOTE: deliberately NOT named KISEKI_PORT — Kubernetes injects
# <SERVICE_NAME>_PORT (e.g. KISEKI_PORT=tcp://10.x.x.x:8000) into pods for a
# Service named "kiseki", which collides with a plain-number env var.
LISTEN_PORT = int(os.environ.get("KISEKI_LISTEN_PORT", "8000"))

# Canonical public origin (link previews, issue #313) — the absolute base
# that Open Graph tags are built on. Crawlers never send a useful Host for
# this (and behind Envoy the Host header is internal), so it is configured,
# not derived per request.
PUBLIC_BASE_URL = os.environ.get("KISEKI_PUBLIC_BASE_URL", "https://kiseki.konnektr.io").rstrip("/")

# Auth0 — SPA access-token validation for /api/auth/me + ACLs (#5).
# Domain + client id are public (the SPA ships them); bake defaults like the
# frontend, override via env.
#
# AUTH0_AUDIENCE is REQUIRED for real use: Auth0 issues JWE-ENCRYPTED access
# tokens (alg: dir / A256GCM) to SPA clients when no audience is requested,
# and a JWE cannot be verified by the backend. The audience must match an API
# created in the tenant (identifier https://kiseki.konnektr.io/api) and the
# SPA's authorizationParams.audience (frontend/src/lib/auth.ts).
# The tenant's CUSTOM domain, not the raw `*.eu.auth0.com` host: every token
# the SPA obtains carries `iss: https://<custom-domain>/` and the validator
# below builds the expected issuer from this value. Keep it in lockstep with
# the frontend's baked default (frontend/src/lib/auth.ts).
AUTH0_DOMAIN = os.environ.get("AUTH0_DOMAIN", "auth.konnektr.io")
AUTH0_CLIENT_ID = os.environ.get("AUTH0_CLIENT_ID", "jbMyX3scNHkECOF1lNJTOovXe8fOBmiq")
AUTH0_AUDIENCE = os.environ.get(
    "AUTH0_AUDIENCE", "https://kiseki.konnektr.io"
)

# Konnektr Graph (P1 source of truth, issue #4). The graph is the ONLY
# store for trips — there is no file fallback. The backend serves
# trips from the graph; without KISEKI_GRAPH_URL/KISEKI_GRAPH_TOKEN the
# read path returns 404/empty (tests inject a fake client). Point these
# at the in-cluster `graph-cluster-api` service.
KISEKI_GRAPH_URL = os.environ.get("KISEKI_GRAPH_URL", "")
KISEKI_GRAPH_TOKEN = os.environ.get("KISEKI_GRAPH_TOKEN", "")

# The sanctioned agent M2M client (issue #46 identity model). When set, a
# client_credentials token from this client resolves to an agent ACTOR:
#   - with KISEKI_AGENT_ACT_AS set (this Niko profile only — never the
#     dedicated end-user profile), the actor IS that user: ACL + x-user-id
#     are the user's own (their real crew role, never widened);
#   - without it, the actor is an OWNER-level service principal for
#     unattended changes that cannot be linked to a user.
# Either way NOTHING is provisioned in the graph — no User twin, no edge.
# TEMPORARY fallback (Niko, 2026-09-09): KISEKI_AGENT_ACT_AS is an interim
# single-user pin only. Target identity is per-request: the caller presents
# the END USER's token (mode 1) or the M2M token + a request-scoped act-as
# sub (validated against the user's real crew role). When #9's chat UI
# ships, this static pin is removed — a static env var must never become
# multi-user identity plumbing. Tracked in #9 (identity) / #142 (list gap).
KISEKI_AGENT_CLIENT_ID = os.environ.get("KISEKI_AGENT_CLIENT_ID", "")
KISEKI_AGENT_ACT_AS = os.environ.get("KISEKI_AGENT_ACT_AS", "")

# Admin API key(s) for agents (issue #324) — the quota-independent credential.
# Auth0 meters EVERY client_credentials grant tenant-wide (~1 000/month), and
# a spent quota kills every agent path until the reset. API keys bypass Auth0
# entirely: `name:sha256hex` pairs, comma-separated so rotation overlaps
# (old + new live together until the old is removed). ONLY the sha256 of each
# key lives here — the plaintext exists in the two agent profile .envs and
# nowhere else. Presented as the `X-API-Key` header; authenticates as a
# service identity with act-as-anyone via `X-Act-As-Sub` (1:1 the power the
# sanctioned M2M client has today), and refused on identity-provisioning
# routes exactly like M2M. Empty = no API-key auth.
KISEKI_API_KEYS = os.environ.get("KISEKI_API_KEYS", "")

# Kiseki chat (issue #9 / M3): where the kiseki content agent's Hermes API
# server lives. The app pod relays /api/chat to this URL — the in-cluster
# hermes gateway's API server (http://hermes.hermes.svc.cluster.local:8642)
# with the /p/kiseki profile prefix (gateway.multiplex_profiles) so the turn
# runs on the kiseki profile's own home/secrets. The key is the gateway's
# shared API_SERVER_KEY (secret kiseki-hermes). Absent → /api/chat 503s.
KISEKI_HERMES_URL = os.environ.get(
    "KISEKI_HERMES_URL",
    "http://hermes.hermes.svc.cluster.local:8642/p/kiseki",
)
KISEKI_HERMES_KEY = os.environ.get("KISEKI_HERMES_KEY", "")
#: Base URL of the API server that OWNS persisted sessions — the profile's
#: multiplexed api server (``http://hermes.hermes.svc.cluster.local:8642/p/kiseki``).
#: KISEKI_HERMES_URL above is the surface that runs TURNS (in production the
#: kiseki platform adapter on :8643), and that adapter serves the runs API only:
#: ``GET /api/sessions`` there is a 404, which is what made the conversation
#: picker fail live in v0.104.2. Empty → the history reads fall back to
#: KISEKI_HERMES_URL (single-URL deployments keep working).
KISEKI_HERMES_SESSIONS_URL = os.environ.get("KISEKI_HERMES_SESSIONS_URL", "")

# TriCount (bunq) expense integration (issue #111). Tricount device
# credentials are NOT secrets (anonymous installation registration: an app
# GUID + an RSA *public* key — the private key never leaves the generator),
# so the service self-generates them per process. Point
# KISEKI_TRICOUNT_CREDS_FILE at a JSON file ({"app_id", "public_key_pem"})
# to pin a stable installation across restarts; snapshot reads are cached
# for KISEKI_TRICOUNT_TTL seconds to stay friendly to the bunq API.
KISEKI_TRICOUNT_CREDS_FILE = os.environ.get("KISEKI_TRICOUNT_CREDS_FILE", "")
KISEKI_TRICOUNT_TTL = int(os.environ.get("KISEKI_TRICOUNT_TTL", "600"))

# Strava import (#449) — PULL-ONLY, nothing stored server-side. The client
# id/secret are service-level (a `kiseki-strava` Secret, one app for every
# athlete of this deployment); an athlete's refresh token lives in an HttpOnly
# cookie scoped to /api/integrations/strava and is never persisted here — which
# is also why erasure needs no new code path. Absent pair → the Strava surfaces
# report "not configured" instead of failing at the first click.
STRAVA_CLIENT_ID = os.environ.get("STRAVA_CLIENT_ID", "")
STRAVA_CLIENT_SECRET = os.environ.get("STRAVA_CLIENT_SECRET", "")
# Must be inside the application's Authorization Callback Domain. Defaults to
# this deployment's own callback, which Strava accepts because the app's
# registered domain is kiseki.konnektr.io (localhost stays white-listed for dev).
STRAVA_REDIRECT_URI = os.environ.get(
    "STRAVA_REDIRECT_URI", f"{PUBLIC_BASE_URL}/api/integrations/strava/callback"
)
# Signs the session cookie: integrity (a forged cookie must not redirect the
# per-athlete refresh lock or swap a token in), not secrecy. Falls back to the
# client secret so a deployment only has to provide the one pair.
STRAVA_COOKIE_SECRET = os.environ.get("STRAVA_COOKIE_SECRET", "")

# ---------------------------------------------------------------------------
# Paid agent tools (#477) — x402-gated itinerary/trip generation.
#
# Two stateless markdown-first endpoints for autonomous agents that cannot
# sign in (POST /api/tools/itinerary, POST /api/tools/trip). They are sold per
# request: the x402 middleware answers 402 + PAYMENT-REQUIRED, the buyer retries
# with PAYMENT-SIGNATURE, and the facilitator verifies/settles. No account, no
# API key and no wallet is issued to the buyer, and neither the wallet nor any
# payment code lives in Kiseki beyond the facilitator client.
#
# Fail-closed by design: with X402_PAY_TO or KISEKI_TOOLS_MODEL_KEY absent the
# routes answer 503 and generate nothing — there is no unconfigured path that
# serves the same output for free.
TOOLS_MODEL_URL = os.environ.get(
    "KISEKI_TOOLS_MODEL_URL", "https://opencode.ai/zen/go/v1"
).rstrip("/")
# A cheap in-plan model is deliberate (Niko, 2026-11-29): the value of these
# tools is Kiseki's grounding + validation, not the model. Keep it in config so
# the model can be swapped without touching code.
#
# Measured on OpenCode Go (2026-11-29, this exact prompt): hy4-flash-free spends
# its entire max_tokens budget on hidden reasoning and returns EMPTY content at
# 2 400 and at 8 000 tokens; deepseek-v4.1-flash truncated at 4 000. glm-5.3-flash
# answers in ~19 s with 0 reasoning tokens — hence the default. Do not "fix" an
# empty answer by raising max_tokens on a reasoning model.
TOOLS_MODEL = os.environ.get("KISEKI_TOOLS_MODEL", "hy4-flash-free")
# Budgets, not style: hy4-flash-free is a REASONING model that spends ~7-8k
# tokens thinking before it writes the answer. Measured 2026-11-29: at 2 400
# max_tokens the answer is EMPTY (the whole budget went to reasoning); at
# 16 000 it returns the full ~3.5k-char plan in ~50 s. Never lower these.
# 24k/40k rather than the observed 9-10k: one measured run at a 16k budget
# burned the whole allowance on reasoning and returned nothing, so the budget
# carries headroom for a bad roll. The model is free on this plan, so the only
# cost of that headroom is latency, and the retry covers the rare empty answer.
TOOLS_MAX_TOKENS_ITINERARY = int(os.environ.get("KISEKI_TOOLS_MAX_TOKENS_ITINERARY", "24000"))
TOOLS_MAX_TOKENS_TRIP = int(os.environ.get("KISEKI_TOOLS_MAX_TOKENS_TRIP", "40000"))
TOOLS_MODEL_KEY = os.environ.get("KISEKI_TOOLS_MODEL_KEY", "")
# A reasoning model at a 24k budget can think for well over a minute; a short
# read timeout turns a slow-but-valid run into a 502.
TOOLS_MODEL_TIMEOUT = float(os.environ.get("KISEKI_TOOLS_MODEL_TIMEOUT", "180"))
# Hard caps on Places lookups per call: one document, not a geocoding feed.
# Text Search (Pro) is $0.032/request (5 000 free/month), so these caps ARE the
# cost ceiling that the prices below have to cover with margin.
TOOLS_MAX_PLACE_LOOKUPS = int(os.environ.get("KISEKI_TOOLS_MAX_PLACE_LOOKUPS", "12"))
TOOLS_LOOKUPS_ITINERARY = int(os.environ.get("KISEKI_TOOLS_LOOKUPS_ITINERARY", "8"))
TOOLS_LOOKUPS_TRIP = int(os.environ.get("KISEKI_TOOLS_LOOKUPS_TRIP", "12"))

# x402 (https://x402.org). Defaults are the CDP facilitator on Base mainnet,
# because that is what the paid surface actually runs on; set
# X402_FACILITATOR_URL=https://x402.org/facilitator + X402_NETWORK=eip155:84532
# for testnet. With X402_PAY_TO unset the whole gate stays closed (503).
X402_PAY_TO = os.environ.get("X402_PAY_TO", "")
X402_NETWORK = os.environ.get("X402_NETWORK", "eip155:8453")
# PayAI is the default because it verifies and settles on Base mainnet with no
# credential at all (its /supported advertises x402 v2 exact on eip155:8453 with
# the canonical USDC). CDP is the opt-in alternative: it also indexes Bazaar, but
# every call needs a path-bound EdDSA JWT, i.e. the key file below.
X402_FACILITATOR_URL = os.environ.get(
    "X402_FACILITATOR_URL", "https://facilitator.payai.network"
)
# CDP auth: the key is Ed25519 and each request gets its own short-lived JWT
# (see app/cdp_auth.py). The mounted Secret path is the deployment path; the
# two env vars are the fallback for a bare checkout.
X402_CDP_KEY_FILE = os.environ.get("X402_CDP_KEY_FILE", "/var/run/secrets/kiseki/cdp-key.json")
X402_CDP_KEY_ID = os.environ.get("X402_CDP_KEY_ID", "")
X402_CDP_PRIVATE_KEY = os.environ.get("X402_CDP_PRIVATE_KEY", "")
# Optional static bearer for a facilitator that accepts one. Never logged.
X402_FACILITATOR_TOKEN = os.environ.get("X402_FACILITATOR_TOKEN", "")
# Price strings are x402 "Money" values ("$0.50" = 0.50 USDC, 6 decimals).
# Priced above the worst-case provider cost, not at it: 8 lookups x $0.032 =
# $0.256, 12 x $0.032 = $0.384, plus a free model and pod time.
X402_PRICE_ITINERARY = os.environ.get("X402_PRICE_ITINERARY", "$0.50")
X402_PRICE_TRIP = os.environ.get("X402_PRICE_TRIP", "$2.00")
