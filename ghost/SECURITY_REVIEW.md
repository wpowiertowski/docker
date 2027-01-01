# Ghost + Caddy + POSSE Security Review (Caddy exposure + POSSE endpoint handling)

Date: 2026-02-07
Last validated against: Caddyfile and POSSE source on 2026-02-20
Updated 2026-11-01: added the Ghost webhook route (`/webhook/ghost`), checked against POSSE `b037cef`. Other sections were not re-validated.
Updated 2027-01-01: added the writing proof route (`/api/proof/*`) and the `post-saved` webhook, checked against POSSE `daa1697`. Other sections were not re-validated.

## Scope

This review focuses on:

1. Caddy edge configuration in `ghost/Caddyfile`.
2. The set of endpoints exposed from Caddy to POSSE.
3. How those exposed endpoints are handled in POSSE code.

### Important limitation

I could not fetch the external POSSE repository (`https://github.com/wpowiertowski/posse`) from this execution environment (network request to GitHub failed with HTTP 403 via the proxy tunnel). This means POSSE findings below are based on the existing local deployment documentation and configuration, not a fresh source-code audit of the upstream repository.

---

## Caddy exposure analysis

### What is publicly exposed

Caddy is default-deny with explicit route allowlisting. The following routes are exposed to the internet:

- `GET /api/interactions/*`
- `OPTIONS /api/interactions/*`
- `GET /api/webmentions`
- `OPTIONS /api/webmentions`
- `GET /webmention` (reply form)
- `POST /webmention` (W3C receiver, `application/x-www-form-urlencoded` only)
- `OPTIONS /webmention`
- `POST /api/webmention/reply` (`application/json` only)
- `OPTIONS /api/webmention/reply`
- `GET /reply/*`
- `GET /api/proof/*` (writing proof: history summary and signed log of public posts)
- `POST /webhook/ghost` and `/webhook/ghost/*` (Ghost webhook delivery to POSSE: `post-updated`, `post-saved`, `post-deleted`; HMAC-signed)

Global `Link: </webmention>; rel="webmention"` header is set on all responses for W3C webmention endpoint discovery.

All other paths return `404`.

### Existing strong controls

- Global Caddy admin API disabled (`admin off`).
- Read/write/idle/header timeouts are configured.
- A suspicious path regex blocks obvious traversal and poison patterns (`..`, `%2e%2e`, `%00`, `%0a`, `%0d`).
- Response hardening headers are set (frame deny, nosniff, referrer policy, CSP, server header removal).
- Request body limits are present:
  - `1KB` for read-only or preflight endpoints.
  - `16KB` for webmention reply submission.
  - `5MB` for Ghost webhook delivery (payload carries full post content).
- Reverse proxy forwards expected upstream context (`Host`, `X-Forwarded-Proto=https`, Cloudflare IP header mapping).

### Caddy risks and recommendations

#### 1) Medium: OPTIONS routes do not forward standardized forwarding headers

For OPTIONS handlers, Caddy uses `reverse_proxy ghost-posse:5000` without the explicit `header_up` directives used in GET/POST handlers. If POSSE applies origin, scheme, or IP-based decisions for preflight handling, behavior can diverge between OPTIONS and non-OPTIONS requests.

**Recommendation:** Add identical `header_up` settings for OPTIONS handlers to keep request semantics consistent.

#### 2) Medium: Trusting `Cf-Connecting-Ip` without strict provenance validation

Caddy sets `X-Real-IP` and `X-Forwarded-For` from `Cf-Connecting-Ip`. This is correct when all inbound traffic is guaranteed to come from Cloudflare Tunnel. Risk appears if any bypass path to Caddy exists now or later.

**Recommendation:**
- Keep Caddy unreachable except through the tunnel network path.
- Document and periodically test that no host port or alternate ingress path exposes Caddy directly.

#### 3) Low: Legacy header `X-XSS-Protection`

`X-XSS-Protection` is legacy/ignored by modern browsers and can be removed to simplify policy surface.

**Recommendation:** Optional cleanup; keep CSP as the primary browser-side control.

#### 4) Low: Ghost webhook route is public, with a large body limit and lighter proxy settings

Added 2026-11-01. `POST /webhook/ghost` and `/webhook/ghost/*` are exposed so Ghost can deliver post webhooks to POSSE. The handler differs from the other POSSE routes:

- The body limit is `5MB` (vs. 1–16KB elsewhere), because Ghost sends the full post in the payload.
- Only `X-Frame-Options`, `X-Content-Type-Options` and `-Server` are set; there is no CSP or `Referrer-Policy`.
- No `header_up` directives, so POSSE sees the Caddy hop instead of the client IP from `Cf-Connecting-Ip`.

Mitigations (verified against POSSE source at `b037cef`, `src/ghost/ghost.py`):

- Every webhook endpoint requires a valid `X-Ghost-Signature` (HMAC-SHA256 over body + timestamp, compared with `hmac.compare_digest`); invalid or missing signatures get `401`.
- Requests with a timestamp more than 300 seconds from now are rejected (replay window).
- The secret is mounted as the `ghost_webhook_secret` Docker secret. The running container logs `Ghost webhook signature verification enabled` at startup. If the secret is missing, POSSE logs a warning and the endpoints become unauthenticated, so check for that log line after deploys.

**Recommendation:**
- Add the same `header_up` forwarding as the other POSSE routes so per-IP rate limiting and logging see real client IPs.
- Consider pointing the Ghost webhook target at `http://ghost-posse:5000/webhook/ghost` on the internal `ghost` network and removing the public route, if Ghost accepts an internal URL. That would take this endpoint off the internet entirely.

---

## Endpoint-by-endpoint security view

| Endpoint | Method(s) | Exposure purpose | Current safeguards | Residual risk |
|---|---|---|---|---|
| `/api/interactions/*` | GET, OPTIONS | Public interaction lookups | Body limit, CSP, default-deny routing, traversal filter | Upstream handling quality and rate limits define abuse ceiling |
| `/api/webmentions` | GET, OPTIONS | Public webmention query | 1KB body limit, CSP, rate limiting, referrer validation | Query only returns verified webmentions; rate limits bound abuse |
| `/webmention` | GET, POST, OPTIONS | Reply form (GET) + W3C receiver (POST) | 4KB body limit for POST, CSP with Turnstile for GET, rate limiting, SSRF protection | Source URL fetching during async verification; receiver rate-limited per IP |
| `/api/webmention/reply` | POST, OPTIONS | Reply submission | 16KB body cap, security headers, default-deny routing | Abuse pressure depends on POSSE anti-automation (captcha/token/rate limiting) |
| `/reply/*` | GET | Reply resource view | CSP + body cap + traversal filter | Content rendering safety in POSSE determines XSS exposure |
| `/api/proof/*` | GET | Writing proof: `/api/proof/<post id>` (summary for the widget) and `/api/proof/<post id>/log` (full signed history) | 1KB body limit, CSP, per-IP rate limiting, referrer validation on the summary, only published public posts served, only public keys and the latest salt published | The log is deliberately not referrer-restricted (public signed data); each request can trigger a Ghost Content API lookup, bounded by the rate limit and POSSE's live-post cache |
| `/webhook/ghost` | POST | Ghost → POSSE post webhooks (`/webhook/ghost/*` subpaths) | HMAC-SHA256 signature, 5-minute replay window, 5MB body cap, traversal filter | Unauthenticated if the webhook secret is ever missing; large body cap allows bigger payloads before signature check |

---

## POSSE handling review (from local deployment documentation)

Based on the existing local review and deployment context, POSSE is expected to implement:

- Strict input validation (including post-ID shape checks).
- Rate limiting at multiple levels (per-IP and endpoint-specific windows).
- Constant-time token comparison for internal auth (`hmac.compare_digest`).
- Parameterized SQL usage.
- CORS disabled by default unless explicitly allowed.
- Secret loading via Docker secrets, not plaintext environment variables.

Because upstream source code could not be fetched in this environment, treat these as **assumed controls requiring independent verification** against the exact deployed image digest.

---

## Deployment-level observations impacting POSSE security

### 1) Image mutability remains the largest practical supply-chain risk

`ghost-posse` uses `wpowiertowski/posse:latest` with Watchtower updates enabled. This can introduce unreviewed behavior changes in publicly exposed handlers.

**Recommendation (High priority):** Pin POSSE image by immutable digest and promote updates through explicit review.

### 2) Public attack surface is intentionally narrow and generally well constrained

The Caddy policy is close to a strong minimal-exposure model: explicit route allowlist, default 404, tight headers, body limits, and proxy isolation from Ghost/MySQL.

**Recommendation:** Keep this allowlist discipline. Any new endpoint should be threat-reviewed before exposure.

### 3) Cross-network bridge role of POSSE is a critical trust boundary

POSSE is the only service bridging `proxy` and `ghost` networks, making it the primary pivot point if compromised.

**Recommendation:**
- Keep privilege restrictions (`no-new-privileges`, dropped capabilities, read-only root where possible).
- Monitor POSSE logs for anomalous request spikes/path probes.
- Consider adding network egress restrictions if your runtime supports them.

---

## Priority action list

1. **Pin `ghost-posse` image by digest** and avoid `:latest` in production.
2. **Normalize forwarding headers for OPTIONS** handlers in Caddy.
3. **Verify no direct ingress path to Caddy** exists outside Cloudflare Tunnel.
4. **Perform source-level POSSE audit** against the exact deployed commit/image when GitHub access is available.
