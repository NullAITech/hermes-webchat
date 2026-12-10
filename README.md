# Hermes WebChat (`Zoth Console` v2.3.0)

Private tailnet-only **dual-engine** web console for invoking both the local **Hermes Agent CLI** and **Google Antigravity CLI (`agy`)**, with one-tap engine switching, per-engine live model selection, fail-closed bearer authentication, real-time Server-Sent Events (SSE) streaming, and dual Light / Dark themes.

## What It Does
- **Dual-Engine Switching (`Hermes` <-> `AGY`)**: Switch between Hermes (`hermes --continue <session> -z "<prompt>"`) and Antigravity (`agy -p "<prompt>" --model <id> --output-format stream-json`) from the top control strip or via `/hermes` and `/agy` slash commands.
- **Live Model & Provider Selection**:
  - **Hermes Models**: Browse verified **Nous Portal (`--provider nous`)** models and local **Custom AGY Proxy (`--provider custom`, `:18000`)** models, or enter any custom model ID. Switching applies `/model <id> --provider <slug>` directly to the pinned Hermes session (auto-bootstrapping newly created sessions when missing).
  - **AGY Models**: Browse all live models discovered from `agy models` (Gemini 4 Neon / Carbon / Hydrogen, Orchestrator, Claude Opus 5.5, Claude Sonnet 5.5) and switch models mid-conversation while preserving the pinned AGY `conversation_id`.
- **Pinned Session Execution**: Runs every Hermes prompt against a persisted named session (`zoth-webchat` by default) and pins AGY turns to a persisted `conversation_id` so interactive terminal sessions are never hijacked.
- **Live SSE Streaming**: Streams Hermes stdout and AGY `stream-json` `text_delta` chunks directly to the browser over `/api/stream?job=<id>` with 20-second keepalives, bounded `2 MiB` / `4096`-chunk buffers, and process-group termination (`os.killpg`) on Stop or timeout.
- **Dual-Theme Workstation**: Supports both Editorial Ivory Light Mode (`#FAF8F3` paper / `#181612` ink) and Obsidian Dark Mode (`#06070a` / `#e8edf4`), with distinct Hermes emerald and AGY gold engine accents.

## How It Works
- `server.py` — Stdlib-only `ThreadingHTTPServer` (`request_queue_size = 32`) listening on the Tailscale IPv4 address (`100.x:8178`) or explicit `WEBCHAT_HOST` / `WEBCHAT_BIND`. Uses `os.path.expanduser("~")` (zero hardcoded user paths), hot-reloads the bearer token file on `mtime` change, persists active engine/session/model/conversation state in `state.json` (`0600`), discovers Hermes & AGY models with 60s caching, and caches `history.jsonl` message counts by `(st_mtime_ns, st_size)` for `O(1)` status polling.
- `index.html`, `app.js`, `app.css`, `favicon.svg` — Zero-dependency single-page console with strict `HttpOnly; SameSite=Strict` cookie authentication (no `localStorage` token mirroring), tokenized Markdown rendering (no nested links inside code spans), pure-DOM model selector construction (zero new `innerHTML` sinks), `>= 44 px` mobile tap targets, and full ARIA landmarks.
- `bin/hermes-webchat` — Portable read-only-safe CLI wrapper (`--help`, `status --json`, `health --json`, `url`, `token-init`) installed identically across `/usr/local/bin/hermes-webchat`, `~/.local/bin/hermes-webchat`, and ZothOS chroot.

## Threat Model & Private `robots.txt` Rationale
- **Network Boundary**: Binds strictly to the private WireGuard-encrypted Tailscale IPv4 address (`100.x`) or `127.0.0.1` — never `0.0.0.0`.
- **Fail-Closed Authentication**: If `~/.config/zoth-webchat/token` is missing, unreadable, or empty, all `/api/*` endpoints (except `/api/health`) fail closed with `503 {"error":"token not configured"}`. Query-string `/?token=` login is rejected (`400`) so tokens never enter browser history or `Referer` logs.
- **DNS-Rebinding & CSRF Defenses**: Every request validates `Host` against an explicit allowlist (`<bind>:<port>`, `127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>` -> `400` on untrusted hosts). All `POST` routes enforce `Origin` and `Sec-Fetch-Site` checks (`403` on cross-origin), strict `64 KiB` body cap (`413`), and malformed/negative `Content-Length` rejection (`400`).
- **Response Hardening**: Emits `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, strict `Content-Security-Policy`, `Cache-Control: no-store`, and suppresses Python version strings (`Server: ZothConsole/2.3`).
- **Rate Limiting & Injection Guards**: `/api/login` enforces a per-IP sliding window (`5` failures / `60s` -> `429`). Session names (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`), provider slugs (`^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$`), and model IDs (`^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$`) strictly block leading `-` CLI flag injection. Loopback-only guard enforced on `WEBCHAT_AGY_PROXY_URL`.
- **Private `robots.txt` Rationale**: Unlike public web apps, `hermes-webchat` is a private tailnet operator console, so `robots.txt` intentionally serves `Disallow: /` and `index.html` declares `<meta name="robots" content="noindex, nofollow">`.

## Configuration (Environment Variables)
| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `WEBCHAT_HOST` / `WEBCHAT_BIND` | Tailscale IPv4 / `127.0.0.1` | Bind address |
| `WEBCHAT_PORT` | `8178` | HTTP listen port |
| `WEBCHAT_SESSION` | `zoth-webchat` | Initial pinned Hermes session name |
| `WEBCHAT_TOKEN_FILE` | `~/.config/zoth-webchat/token` | Bearer token file (`0600`) |
| `WEBCHAT_HISTORY_DIR` | `~/.hermes/webchat` | Directory for `history.jsonl` & `state.json` (`0700`) |
| `WEBCHAT_STATE_FILE` | `<WEBCHAT_HISTORY_DIR>/state.json` | Persisted active engine/session/model state (`0600`) |
| `WEBCHAT_HERMES_BIN` | `~/.hermes/hermes-agent/.hermes/bin/hermes` | Hermes CLI binary path |
| `WEBCHAT_AGY_BIN` | `which agy` / `~/.local/bin/agy` | Antigravity (`agy`) CLI binary path |
| `WEBCHAT_AGY_PROXY_URL` | `http://127.0.0.1:18000/v1/models` | Loopback-only custom AGY proxy model catalog endpoint |
| `WEBCHAT_TIMEOUT` | `900` | Per-turn subprocess timeout (seconds) |

## HTTP & SSE API Reference
| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET`/`HEAD /health`, `/api/health` | Public | Minimal liveness JSON (`ok`, `service`, `version`, `auth_required`, `token_configured`, `engines`) |
| `OPTIONS *` | Public | `204 No Content` for same-origin / no-origin; `403` for cross-origin |
| `POST /api/login` | Public | Verifies bearer token (`hmac.compare_digest`), sets `zc_token` `HttpOnly; SameSite=Strict` cookie; `429` after 5 failures / 60s |
| `POST /api/logout` | Public | Clears `zc_token` cookie (`Max-Age=0`) |
| `GET /api/status` | Cookie / Header | Returns host, endpoint, active engine, Hermes model/provider, AGY model/conversation, session, busy state, `O(1)` counts, and uptime |
| `GET /api/models[?refresh=1]` | Cookie / Header | Returns live/cached Hermes provider catalogs (Nous Portal + Custom AGY Proxy) and AGY CLI models |
| `POST /api/engine` | Cookie / Header | Switches active engine between `hermes` and `agy` and persists to `state.json`; `409` if busy |
| `POST /api/model` | Cookie / Header | Switches Hermes model/provider (via real `/model` slash command) or AGY model and persists to `state.json`; `409` if busy |
| `GET /api/history` | Cookie / Header | Returns up to last `400` messages from `history.jsonl` (tagged with engine & model) |
| `GET /api/stream?job=<id>` | Cookie / Header | SSE stream (`event: chunk`, `event: done`, `: keepalive` every 20s) |
| `POST /api/send` | Cookie / Header | Launches active engine (`hermes` or `agy`) under `_state_lock`; `409` if busy |
| `POST /api/stop` | Cookie / Header | Terminates active turn process group via `os.killpg(..., SIGKILL)` |
| `POST /api/history/clear` | Cookie / Header | Truncates `history.jsonl`, clamping `keep` to `[0, 100000]` |
| `POST /api/session/new` | Cookie / Header | Starts fresh pinned Hermes session or resets pinned AGY conversation |

## ZothOS CLI (`hermes-webchat`)
```bash
hermes-webchat --help          # Usage overview
hermes-webchat status --json   # Read-only systemd + listener + engine/model + permission telemetry (0 /home/ leaks)
hermes-webchat health --json   # Probes live /api/health or reports daemon state
hermes-webchat url             # Prints active tailnet/loopback URL
hermes-webchat token-init      # Creates 0700 dir & 0600 32-byte token (never overwrites without --force)
```

## Troubleshooting (`100.x` vs `127.0.0.1`)
Because `zoth-webchat.service` binds strictly to the Tailscale IPv4 address (`100.x:8178`) when Tailscale is up, `http://127.0.0.1:8178/` will return connection refused unless `WEBCHAT_HOST=127.0.0.1` is explicitly configured. Use `hermes-webchat url` to print the active listener address.

---

Engineered by Neal Frazier Tech ([@1nc0gn30](https://github.com/1nc0gn30)) • [NullAI Platform](https://nullai.tech)  
☕ [Buy Us a Coffee](https://buy.stripe.com/3cIfZg27PdKo2D64Ocfw40X) • Solana Tip: `GG2eQbVh8ut1BK6j1A2tz7pSySdLpD38BgyEhGcxdXoK`
