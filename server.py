#!/usr/bin/env python3
"""
Zoth Hermes Web Console (v2.3.0)
================================
Tailnet-only dual-engine chat console for Hermes Agent CLI and Google Antigravity
CLI (AGY) on this workstation, with live engine switching and per-engine model
selection.

Exposure model: binds the Tailscale interface address ONLY (100.x) by default
(or explicit WEBCHAT_HOST / WEBCHAT_BIND), so it is reachable from the user's
own devices on the tailnet and from nowhere else. Traffic is WireGuard-encrypted
by Tailscale; a fail-closed bearer token stored in an HttpOnly SameSite=Strict
cookie provides a second layer.

Hermes turns execute:
    hermes --continue <session> -z "<prompt>"
    (model switches apply via `hermes --continue <session> -z "/model <id> --provider <slug>"`)

AGY turns execute:
    agy -p "<prompt>" --model <id> [--conversation <id>] --dangerously-skip-permissions --output-format stream-json

Subprocess output is streamed to the browser over SSE as it is produced.
Stdlib only. Zero external dependencies.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2.3.0"
HOME = os.path.expanduser("~")
HERMES_HOME = os.environ.get("HERMES_HOME") or os.path.join(HOME, ".hermes")
HERMES_BIN = os.environ.get(
    "WEBCHAT_HERMES_BIN",
    os.path.join(HERMES_HOME, "hermes-agent", ".hermes", "bin", "hermes"),
)
AGY_BIN = (
    os.environ.get("WEBCHAT_AGY_BIN")
    or shutil.which("agy")
    or os.path.join(HOME, ".local", "bin", "agy")
)
AGY_SETTINGS_PATH = os.path.expanduser(
    os.environ.get("WEBCHAT_AGY_SETTINGS")
    or os.path.join(HOME, ".gemini", "antigravity-cli", "settings.json")
)
AGY_PROXY_URL = os.environ.get(
    "WEBCHAT_AGY_PROXY_URL", "http://127.0.0.1:18000/v1/models"
).strip()
APP_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_DIR = os.path.expanduser(
    os.environ.get("WEBCHAT_HISTORY_DIR") or os.path.join(HERMES_HOME, "webchat")
)
HIST_PATH = os.path.join(HISTORY_DIR, "history.jsonl")
STATE_PATH = os.path.expanduser(
    os.environ.get("WEBCHAT_STATE_FILE") or os.path.join(HISTORY_DIR, "state.json")
)
TOKEN_PATH = os.path.expanduser(
    os.environ.get("WEBCHAT_TOKEN_FILE")
    or os.path.join(HOME, ".config", "zoth-webchat", "token")
)
PORT = int(os.environ.get("WEBCHAT_PORT", "8178"))
TURN_TIMEOUT = int(os.environ.get("WEBCHAT_TIMEOUT", "900"))

MAX_TEXT = 16000
MAX_POST_BYTES = 65536
MAX_HISTORY = 400
MAX_KEEP = 100000
MAX_JOB_CHUNKS = 4096
MAX_JOB_BYTES = 2 * 1024 * 1024  # 2 MiB
SSE_QUEUE_MAX = 256
LOGIN_WINDOW_SECS = 60.0
LOGIN_MAX_FAILURES = 5
CATALOG_TTL_SECS = 60.0
COOKIE = "zc_token"

ENGINE_CHOICES = ("hermes", "agy")
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
CONV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{4,95}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

FALLBACK_AGY_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
    {"id": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini 4 Hydrogen (XHigh)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini 4 Hydrogen (Low)"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    {"id": "gemini-pro-orchestrator-argon", "label": "Orchestrator (Argon)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
    {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
    {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)"},
]

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_file(path: str, text: str, append: bool = False) -> None:
    _ensure_private_dir(os.path.dirname(path) or ".")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _validate_session_name(name: str) -> str | None:
    clean = str(name or "").strip()
    if SESSION_RE.match(clean):
        return clean
    return None


def _validate_engine(engine: str) -> str | None:
    clean = str(engine or "").strip().lower()
    if clean in ENGINE_CHOICES:
        return clean
    return None


def _validate_provider(provider: str) -> str | None:
    clean = str(provider or "").strip()
    if PROVIDER_RE.match(clean):
        return clean
    return None


def _validate_model(model: str) -> str | None:
    clean = str(model or "").strip()
    if MODEL_RE.match(clean):
        return clean
    return None


def _validate_conversation(conv: str) -> str | None:
    clean = str(conv or "").strip()
    if CONV_RE.match(clean):
        return clean
    return None


def _is_loopback_http_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _read_hermes_config_defaults() -> tuple[str, str]:
    """Read default Hermes (provider, model) from ~/.hermes/config.yaml without PyYAML."""
    cfg_path = os.path.join(HERMES_HOME, "config.yaml")
    provider = "nous"
    model = "deepseek/deepseek-v4.1-flash-1017"
    try:
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
            in_model = False
            for raw in fh:
                line = raw.rstrip("\r\n")
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not line.startswith((" ", "\t")):
                    in_model = stripped == "model:"
                    continue
                if in_model:
                    k, sep, v = stripped.partition(":")
                    if not sep:
                        continue
                    key = k.strip()
                    val = v.strip().strip("'\"")
                    if key == "default":
                        vm = _validate_model(val)
                        if vm:
                            model = vm
                    elif key == "provider":
                        vp = _validate_provider(val)
                        if vp:
                            provider = vp
    except OSError:
        pass
    return provider, model


def _read_agy_default_model() -> str:
    """Resolve initial AGY model ID from settings.json or known defaults."""
    fallback = "gemini-4-neon-xhigh"
    try:
        with open(AGY_SETTINGS_PATH, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        raw = str((data or {}).get("model") or "").strip()
        if not raw:
            return fallback
        vm = _validate_model(raw)
        if vm:
            return vm
        # Map human display label like "Gemini 4 Neon (XHigh)" to slug
        low = raw.lower()
        for entry in FALLBACK_AGY_MODELS:
            if entry["label"].lower() == low:
                return entry["id"]
    except (OSError, ValueError):
        pass
    return fallback


def _load_persisted_state() -> dict[str, str]:
    env_sess = _validate_session_name(os.environ.get("WEBCHAT_SESSION", "zoth-webchat"))
    default_sess = env_sess or "zoth-webchat"
    cfg_provider, cfg_model = _read_hermes_config_defaults()
    agy_default = _read_agy_default_model()

    state = {
        "session": default_sess,
        "engine": "hermes",
        "hermes_provider": cfg_provider,
        "hermes_model": cfg_model,
        "agy_model": agy_default,
        "agy_conversation": "",
    }
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            s = _validate_session_name(data.get("session", ""))
            if s:
                state["session"] = s
            eng = _validate_engine(data.get("engine", ""))
            if eng:
                state["engine"] = eng
            hp = _validate_provider(data.get("hermes_provider", ""))
            if hp:
                state["hermes_provider"] = hp
            hm = _validate_model(data.get("hermes_model", ""))
            if hm:
                state["hermes_model"] = hm
            am = _validate_model(data.get("agy_model", ""))
            if am:
                state["agy_model"] = am
            ac = _validate_conversation(data.get("agy_conversation", ""))
            if ac:
                state["agy_conversation"] = ac
    except (OSError, ValueError):
        pass
    return state


def _save_persisted_state(
    session_name: str,
    engine: str,
    hermes_provider: str,
    hermes_model: str,
    agy_model: str,
    agy_conversation: str,
) -> None:
    payload = (
        json.dumps(
            {
                "session": session_name,
                "engine": engine,
                "hermes_provider": hermes_provider,
                "hermes_model": hermes_model,
                "agy_model": agy_model,
                "agy_conversation": agy_conversation,
                "updated_at": time.time(),
            }
        )
        + "\n"
    )
    try:
        _write_private_file(STATE_PATH, payload, append=False)
    except OSError:
        pass


_ensure_private_dir(HISTORY_DIR)
_INIT_STATE = _load_persisted_state()
SESSION = _INIT_STATE["session"]
ENGINE = _INIT_STATE["engine"]
HERMES_PROVIDER = _INIT_STATE["hermes_provider"]
HERMES_MODEL = _INIT_STATE["hermes_model"]
AGY_MODEL = _INIT_STATE["agy_model"]
AGY_CONVERSATION = _INIT_STATE["agy_conversation"]


def _persist_current_state_locked() -> None:
    _save_persisted_state(
        SESSION,
        ENGINE,
        HERMES_PROVIDER,
        HERMES_MODEL,
        AGY_MODEL,
        AGY_CONVERSATION,
    )


# ---------- Model catalog discovery (cached, loopback-only) ----------
_catalog_lock = threading.Lock()
_catalog_cache: dict[str, object] = {"ts": 0.0, "data": None}


def _fetch_loopback_proxy_models() -> list[dict[str, str]]:
    if not _is_loopback_http_url(AGY_PROXY_URL):
        return []
    try:
        req = urllib.request.Request(AGY_PROXY_URL, method="GET")
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            raw = resp.read(262144).decode("utf-8", errors="replace")
        obj = json.loads(raw)
        items = obj.get("data") if isinstance(obj, dict) else None
        if not isinstance(items, list):
            return []
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for entry in items:
            if not isinstance(entry, dict):
                continue
            mid = _validate_model(entry.get("id", ""))
            if not mid or mid in seen:
                continue
            seen.add(mid)
            label = str(entry.get("display_name") or entry.get("name") or mid).strip()
            out.append({"id": mid, "label": label, "tag": "agy-proxy"})
        return out
    except Exception:
        return []


def _discover_hermes_nous_models() -> list[dict[str, str]]:
    cache_dir = os.path.join(HERMES_HOME, "cache")
    live_nous: set[str] = set()
    em_path = os.path.join(cache_dir, "endpoint_model_metadata.json")
    try:
        with open(em_path, "r", encoding="utf-8", errors="replace") as fh:
            em = json.load(fh)
        if isinstance(em, dict):
            for k, v in em.items():
                if "nousresearch" in str(k).lower() and isinstance(v, dict):
                    ms = v.get("models")
                    if isinstance(ms, dict):
                        live_nous.update(str(m) for m in ms.keys())
    except (OSError, ValueError):
        pass

    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(mid: str, label: str = "", tag: str = "") -> None:
        vm = _validate_model(mid)
        if not vm or vm in seen:
            return
        if live_nous and vm not in live_nous:
            return
        seen.add(vm)
        out.append({"id": vm, "label": (label or vm).strip(), "tag": tag})

    # 1. Nous recommended models (free + paid)
    nr_path = os.path.join(cache_dir, "nous_recommended_cache.json")
    try:
        with open(nr_path, "r", encoding="utf-8", errors="replace") as fh:
            nr = json.load(fh)
        if isinstance(nr, dict):
            for entry in nr.values():
                if not isinstance(entry, dict):
                    continue
                d = entry.get("data") or {}
                if not isinstance(d, dict):
                    continue
                for m in d.get("freeRecommendedModels") or []:
                    if isinstance(m, dict) and m.get("modelName"):
                        _add(m["modelName"], m.get("displayName") or m["modelName"], "free")
                for m in d.get("paidRecommendedModels") or []:
                    if isinstance(m, dict) and m.get("modelName"):
                        _add(m["modelName"], m.get("displayName") or m["modelName"], "recommended")
    except (OSError, ValueError):
        pass

    # 2. Curated frontier models verified present on Nous Portal
    oc_path = os.path.join(cache_dir, "openrouter_curated_catalog.json")
    try:
        with open(oc_path, "r", encoding="utf-8", errors="replace") as fh:
            oc = json.load(fh)
        curated = oc.get("curated") if isinstance(oc, dict) else None
        if isinstance(curated, list):
            for pair in curated:
                if isinstance(pair, list) and pair:
                    mid = str(pair[0])
                    tag = str(pair[1]) if len(pair) > 1 and pair[1] else ""
                    _add(mid, mid, tag)
    except (OSError, ValueError):
        pass

    if not out:
        for fallback_id in (
            "deepseek/deepseek-v4.1-flash-1017",
            "anthropic/claude-opus-5.5",
            "anthropic/claude-sonnet-5.5",
            "openai/gpt-6.2-astra",
            "google/gemini-4-neon",
            "x-ai/grok-4.7",
            "z-ai/glm-5.3",
            "upstage/solar-mini-4-5:free",
        ):
            out.append({"id": fallback_id, "label": fallback_id, "tag": ""})
    return out


def _discover_agy_models() -> list[dict[str, str]]:
    env_json = os.environ.get("WEBCHAT_AGY_MODELS_JSON", "").strip()
    if env_json:
        try:
            parsed = json.loads(env_json)
            if isinstance(parsed, list):
                out: list[dict[str, str]] = []
                for item in parsed:
                    if isinstance(item, dict):
                        mid = _validate_model(item.get("id", ""))
                        if mid:
                            out.append({"id": mid, "label": str(item.get("label") or mid)})
                    elif isinstance(item, str):
                        mid = _validate_model(item)
                        if mid:
                            out.append({"id": mid, "label": mid})
                if out:
                    return out
        except ValueError:
            pass

    if AGY_BIN and os.path.isfile(AGY_BIN):
        try:
            proc = subprocess.run(
                [AGY_BIN, "models"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                out = []
                seen: set[str] = set()
                for raw_line in proc.stdout.splitlines():
                    cleaned = ANSI_RE.sub("", raw_line)
                    if "\r" in cleaned:
                        cleaned = cleaned.split("\r")[-1]
                    cleaned = cleaned.strip()
                    if not cleaned:
                        continue
                    parts = re.split(r"\s{2,}", cleaned, maxsplit=1)
                    if len(parts) < 2:
                        continue
                    mid = _validate_model(parts[0])
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    out.append({"id": mid, "label": parts[1].strip()})
                if out:
                    return out
        except (OSError, subprocess.TimeoutExpired):
            pass

    proxy = _fetch_loopback_proxy_models()
    if proxy:
        return [{"id": m["id"], "label": m["label"]} for m in proxy]

    return [dict(m) for m in FALLBACK_AGY_MODELS]


def get_models_catalog(force_refresh: bool = False) -> dict:
    now = time.monotonic()
    with _catalog_lock:
        cached = _catalog_cache.get("data")
        ts = float(_catalog_cache.get("ts") or 0.0)
        if not force_refresh and cached is not None and (now - ts) < CATALOG_TTL_SECS:
            base = cached
        else:
            nous_models = _discover_hermes_nous_models()
            custom_models = _fetch_loopback_proxy_models()
            agy_models = _discover_agy_models()
            base = {
                "nous_models": nous_models,
                "custom_models": custom_models,
                "agy_models": agy_models,
                "refreshed_at": time.time(),
            }
            _catalog_cache["data"] = base
            _catalog_cache["ts"] = now

    with _state_lock:
        cur_engine = ENGINE
        cur_hp = HERMES_PROVIDER
        cur_hm = HERMES_MODEL
        cur_am = AGY_MODEL
        cur_ac = AGY_CONVERSATION
        cur_session = SESSION

    providers: list[dict] = []
    nous_list = list(base["nous_models"])
    if cur_hp == "nous" and cur_hm and not any(m["id"] == cur_hm for m in nous_list):
        nous_list.insert(0, {"id": cur_hm, "label": cur_hm, "tag": "active"})
    providers.append({"id": "nous", "label": "Nous Portal", "models": nous_list})

    custom_list = list(base["custom_models"])
    if cur_hp == "custom" and cur_hm and not any(m["id"] == cur_hm for m in custom_list):
        custom_list.insert(0, {"id": cur_hm, "label": cur_hm, "tag": "active"})
    if custom_list:
        providers.append(
            {"id": "custom", "label": "Custom (AGY Proxy)", "models": custom_list}
        )

    if cur_hp not in ("nous", "custom"):
        providers.append(
            {
                "id": cur_hp,
                "label": cur_hp,
                "models": [{"id": cur_hm, "label": cur_hm, "tag": "active"}],
            }
        )

    agy_list = list(base["agy_models"])
    if cur_am and not any(m["id"] == cur_am for m in agy_list):
        agy_list.insert(0, {"id": cur_am, "label": cur_am})

    return {
        "ok": True,
        "engine": cur_engine,
        "session": cur_session,
        "refreshed_at": base["refreshed_at"],
        "hermes": {
            "available": os.path.isfile(HERMES_BIN),
            "provider": cur_hp,
            "model": cur_hm,
            "providers": providers,
        },
        "agy": {
            "available": bool(AGY_BIN and os.path.isfile(AGY_BIN)),
            "model": cur_am,
            "conversation": cur_ac,
            "models": agy_list,
        },
    }


def _apply_hermes_model_switch(
    session: str, model: str, provider: str | None, persist_global: bool = False
) -> tuple[bool, str]:
    """Apply `/model <model> [--provider <provider>] [--global]` on the active Hermes session."""
    if not os.path.isfile(HERMES_BIN):
        return False, "hermes binary not found on host"

    slash = f"/model {model}"
    if provider:
        slash += f" --provider {provider}"
    if persist_global:
        slash += " --global"

    env = dict(os.environ)
    env["HERMES_HOME"] = HERMES_HOME
    env["PATH"] = env.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"

    def _run(cmd: list[str]) -> tuple[int, str]:
        proc = subprocess.run(
            cmd,
            cwd=HOME,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=25,
            check=False,
        )
        lines = []
        banner = ("\u21aa restored workspace dir:", "[hermes]")
        for ln in (proc.stdout or "").splitlines():
            if ln.strip().startswith(banner) or ln.strip().startswith("session_id:"):
                continue
            lines.append(ln)
        return proc.returncode, "\n".join(lines).strip()

    try:
        rc, out = _run([HERMES_BIN, "--continue", session, "-z", slash])
        if rc != 0 and "No session found matching" in out:
            rc, out = _run(
                [
                    HERMES_BIN,
                    "chat",
                    "--continue",
                    session,
                    "--create-if-missing",
                    "--oneshot",
                    "-Q",
                    "-q",
                    slash,
                ]
            )
    except subprocess.TimeoutExpired:
        return False, "hermes /model switch timed out"
    except OSError as exc:
        return False, f"failed to launch hermes: {exc}"

    low = out.lower()
    if (
        rc != 0
        or low.startswith("error:")
        or "was not found in this provider" in low
        or "isn't available" in low
        or "unknown provider" in low
        or "refusing this startup model override" in low
    ):
        return False, out or f"hermes exited with code {rc}"

    return True, out or f"Model switched to {model}"


# ---------- Token hot-reload (fail-closed) ----------
_token_lock = threading.Lock()
_token_cache = {"mtime_ns": None, "size": None, "value": ""}


def get_token() -> str:
    """Return current bearer token from TOKEN_PATH, hot-reloading on mtime/size change.

    Fail-closed: returns empty string when file is missing, unreadable, or blank.
    """
    with _token_lock:
        try:
            st = os.stat(TOKEN_PATH)
        except OSError:
            _token_cache["mtime_ns"] = None
            _token_cache["size"] = None
            _token_cache["value"] = ""
            return ""
        if (
            _token_cache["mtime_ns"] == st.st_mtime_ns
            and _token_cache["size"] == st.st_size
        ):
            return _token_cache["value"]
        try:
            with open(TOKEN_PATH, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
        except OSError:
            val = ""
        _token_cache["mtime_ns"] = st.st_mtime_ns
        _token_cache["size"] = st.st_size
        _token_cache["value"] = val
        return val


def tailnet_ip(wait_secs: int = 30) -> str:
    """Real tailnet IPv4 address, waiting briefly at boot for tailscaled."""
    deadline = time.time() + max(0, wait_secs)
    while True:
        try:
            out = (
                subprocess.run(
                    ["tailscale", "ip", "-4"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                .stdout.strip()
                .splitlines()
            )
            if out and out[0].strip():
                return out[0].strip()
        except Exception:
            pass
        if time.time() >= deadline:
            return ""
        time.sleep(1)


EXPLICIT_BIND = (
    os.environ.get("WEBCHAT_HOST") or os.environ.get("WEBCHAT_BIND") or ""
).strip()
TAILNET = tailnet_ip(wait_secs=0 if EXPLICIT_BIND else 30)
BIND = EXPLICIT_BIND or TAILNET or "127.0.0.1"
HOSTNAME = socket.gethostname()


def _build_allowed_hosts(bind: str, port: int, tailnet: str) -> set[str]:
    hosts: set[str] = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
    }
    if bind:
        if ":" in bind and not bind.startswith("["):
            hosts.add(f"[{bind}]:{port}")
        else:
            hosts.add(f"{bind}:{port}")
    if tailnet:
        hosts.add(f"{tailnet}:{port}")
    if port == 80:
        hosts.update({"127.0.0.1", "localhost", "[::1]"})
        if bind:
            hosts.add(bind)
        if tailnet:
            hosts.add(tailnet)
    return {h.lower() for h in hosts}


ALLOWED_HOSTS = _build_allowed_hosts(BIND, PORT, TAILNET)

_hist_lock = threading.Lock()
_hist_stats_cache = {"mtime_ns": None, "size": None, "turns": 0, "messages": 0, "last_secs": None}
_state_lock = threading.Lock()
_jobs: dict[str, Job] = {}
_cur: dict[str, Job | None] = {"job": None}
_started = time.time()

# Per-IP login failure sliding window
_rate_lock = threading.Lock()
_login_failures: dict[str, list[float]] = {}


def _check_login_rate_limit(ip: str) -> bool:
    """Return True if request is allowed, False if IP exceeded 5 failures / 60s."""
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECS
    with _rate_lock:
        recent = [ts for ts in _login_failures.get(ip, []) if ts >= cutoff]
        if recent:
            _login_failures[ip] = recent
        else:
            _login_failures.pop(ip, None)
        return len(recent) < LOGIN_MAX_FAILURES


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECS
    with _rate_lock:
        recent = [ts for ts in _login_failures.get(ip, []) if ts >= cutoff]
        recent.append(now)
        _login_failures[ip] = recent


def _clear_login_failures(ip: str) -> None:
    with _rate_lock:
        _login_failures.pop(ip, None)


def append_history(role: str, text: str, **extra) -> None:
    rec = {"role": role, "text": text, "ts": time.time()}
    rec.update(extra)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _hist_lock:
        _write_private_file(HIST_PATH, line, append=True)


def read_history(limit: int = MAX_HISTORY) -> list[dict]:
    if not os.path.exists(HIST_PATH):
        return []
    with _hist_lock:
        try:
            with open(HIST_PATH, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return []
    out: list[dict] = []
    for ln in lines[-limit:]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def get_history_stats() -> tuple[int, int, float | None]:
    """O(1) cached stats keyed by (st_mtime_ns, st_size) of HIST_PATH."""
    with _hist_lock:
        try:
            st = os.stat(HIST_PATH)
        except OSError:
            _hist_stats_cache.update({"mtime_ns": None, "size": None, "turns": 0, "messages": 0, "last_secs": None})
            return 0, 0, None
        if (
            _hist_stats_cache["mtime_ns"] == st.st_mtime_ns
            and _hist_stats_cache["size"] == st.st_size
        ):
            return (
                _hist_stats_cache["turns"],
                _hist_stats_cache["messages"],
                _hist_stats_cache["last_secs"],
            )
        turns = 0
        messages = 0
        last_secs = None
        try:
            with open(HIST_PATH, "r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    turns += 1
                    role = rec.get("role")
                    if role in ("user", "assistant"):
                        messages += 1
                    if role == "assistant" and rec.get("secs") is not None:
                        last_secs = rec.get("secs")
        except OSError:
            pass
        _hist_stats_cache.update(
            {
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "turns": turns,
                "messages": messages,
                "last_secs": last_secs,
            }
        )
        return turns, messages, last_secs


def truncate_history(keep: int = 0) -> int:
    keep = max(0, min(MAX_KEEP, int(keep)))
    with _hist_lock:
        if not os.path.exists(HIST_PATH):
            return 0
        with open(HIST_PATH, "r", encoding="utf-8", errors="replace") as fh:
            lines = [ln for ln in fh.readlines() if ln.strip()]
        kept = lines[-keep:] if keep > 0 else []
        _write_private_file(HIST_PATH, "".join(kept), append=False)
        _hist_stats_cache["mtime_ns"] = None
    return len(kept)


def _kill_process_group(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


class Job:
    def __init__(
        self,
        text: str,
        engine: str = "hermes",
        model: str = "",
        provider: str = "",
        conversation: str = "",
    ):
        self.id = uuid.uuid4().hex[:12]
        self.text = text
        self.engine = engine
        self.model = model
        self.provider = provider
        self.conversation = conversation
        self.chunks: list[str] = []
        self.total_bytes = 0
        self.truncated = False
        self.done = False
        self.rc: int | None = None
        self.t0 = time.time()
        self.t1: float | None = None
        self.clients: list[queue.Queue] = []
        self.proc: subprocess.Popen | None = None
        self.stopped = False
        self.lock = threading.Lock()

    def push(self, s: str) -> None:
        encoded_len = len(s.encode("utf-8", errors="replace"))
        with self.lock:
            to_emit: str | None = s
            if (
                len(self.chunks) >= MAX_JOB_CHUNKS
                or self.total_bytes + encoded_len > MAX_JOB_BYTES
            ):
                if not self.truncated:
                    self.truncated = True
                    to_emit = "\n[console] output truncated at 2 MiB buffer limit.\n"
                    self.chunks.append(to_emit)
                else:
                    to_emit = None
            else:
                self.chunks.append(s)
                self.total_bytes += encoded_len

            if to_emit is None:
                return
            for q in list(self.clients):
                try:
                    q.put_nowait(to_emit)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(to_emit)
                    except Exception:
                        pass
                except Exception:
                    pass

    def finish(self, rc: int) -> None:
        with self.lock:
            self.done = True
            self.rc = rc
            self.t1 = time.time()
            for q in list(self.clients):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(None)
                    except Exception:
                        pass
                except Exception:
                    pass

    @property
    def secs(self) -> float:
        return round((self.t1 or time.time()) - self.t0, 1)

    def body(self) -> str:
        with self.lock:
            return "".join(self.chunks).strip()


def _run_hermes_turn(
    job: Job, text: str, session: str, hermes_model: str, hermes_provider: str
) -> int:
    safe_session = _validate_session_name(session) or "zoth-webchat"
    env = dict(os.environ)
    env["HERMES_HOME"] = HERMES_HOME
    env["PATH"] = env.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"
    banner = ("\u21aa restored workspace dir:", "[hermes]")

    def _exec_hermes(cmd: list[str], stream: bool = True) -> tuple[int, str]:
        proc: subprocess.Popen | None = None
        collected: list[str] = []
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=HOME,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            job.proc = proc

            def watchdog() -> None:
                try:
                    proc.wait(timeout=TURN_TIMEOUT)
                except subprocess.TimeoutExpired:
                    job.push("\n[console] turn exceeded %ds - terminating.\n" % TURN_TIMEOUT)
                    _kill_process_group(proc)
                except Exception:
                    pass

            threading.Thread(target=watchdog, daemon=True).start()
            if proc.stdout is not None:
                for line in proc.stdout:
                    if line.strip().startswith(banner):
                        continue
                    collected.append(line)
                    if stream and not line.strip().startswith("Error: No session found matching"):
                        job.push(line)
            return proc.wait(), "".join(collected)
        finally:
            if proc is not None and proc.poll() is None:
                _kill_process_group(proc)

    cmd = [HERMES_BIN, "--continue", safe_session, "-z", text]
    rc, first_out = _exec_hermes(cmd, stream=True)
    if (
        rc != 0
        and not job.stopped
        and "No session found matching" in first_out
    ):
        # Auto-bootstrap a newly created titled session with the selected model, then run the turn
        boot_model = hermes_model or "deepseek/deepseek-v4.1-flash-1017"
        ok_boot, _ = _apply_hermes_model_switch(safe_session, boot_model, hermes_provider)
        if ok_boot:
            rc, _ = _exec_hermes(cmd, stream=True)
        else:
            rc, _ = _exec_hermes(
                [
                    HERMES_BIN,
                    "chat",
                    "--continue",
                    safe_session,
                    "--create-if-missing",
                    "--oneshot",
                    "-Q",
                    "-q",
                    text,
                ],
                stream=True,
            )
    return rc


def _run_agy_turn(job: Job, text: str, agy_model: str, agy_conversation: str) -> int:
    global AGY_CONVERSATION
    if not AGY_BIN or not os.path.isfile(AGY_BIN):
        job.push("[console] agy binary not found on host.\n")
        return -1

    cmd = [
        AGY_BIN,
        "-p",
        text,
        "--dangerously-skip-permissions",
        "--output-format",
        "stream-json",
    ]
    if agy_model:
        cmd.extend(["--model", agy_model])
    if agy_conversation:
        cmd.extend(["--conversation", agy_conversation])

    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"

    proc: subprocess.Popen | None = None
    emitted_delta = False
    captured_conv = agy_conversation
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=HOME,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        job.proc = proc

        def watchdog() -> None:
            try:
                proc.wait(timeout=TURN_TIMEOUT)
            except subprocess.TimeoutExpired:
                job.push("\n[console] turn exceeded %ds - terminating.\n" % TURN_TIMEOUT)
                _kill_process_group(proc)
            except Exception:
                pass

        threading.Thread(target=watchdog, daemon=True).start()

        if proc.stdout is not None:
            for raw_line in proc.stdout:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        ev = json.loads(stripped)
                    except ValueError:
                        job.push(raw_line)
                        continue
                    if not isinstance(ev, dict):
                        job.push(raw_line)
                        continue
                    ev_type = ev.get("event")
                    cid = ev.get("conversation_id")
                    if not cid and isinstance(ev.get("result"), dict):
                        cid = ev["result"].get("conversation_id")
                    if not cid and isinstance(ev.get("step_update"), dict):
                        cid = ev["step_update"].get("conversation_id")
                    valid_cid = _validate_conversation(cid or "")
                    if valid_cid and valid_cid != captured_conv:
                        captured_conv = valid_cid
                        job.conversation = valid_cid
                        with _state_lock:
                            AGY_CONVERSATION = valid_cid
                            _persist_current_state_locked()

                    if ev_type == "step_update":
                        su = ev.get("step_update") or {}
                        if isinstance(su, dict) and su.get("step_type") == "agent_response":
                            delta = su.get("text_delta")
                            if delta:
                                emitted_delta = True
                                job.push(str(delta))
                    elif ev_type == "result":
                        res = ev.get("result") or {}
                        if isinstance(res, dict):
                            resp_text = res.get("response")
                            if resp_text and not emitted_delta:
                                emitted_delta = True
                                job.push(str(resp_text))
                            err_text = res.get("error")
                            if err_text and res.get("status") != "SUCCESS":
                                job.push(f"\n[agy error] {err_text}\n")
                    elif ev_type == "error":
                        err_msg = ev.get("error") or ev.get("message") or stripped
                        job.push(f"\n[agy error] {err_msg}\n")
                else:
                    job.push(raw_line)

        return proc.wait()
    finally:
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc)


def run_turn(
    job: Job,
    text: str,
    session: str,
    engine: str = "hermes",
    model: str = "",
    provider: str = "",
    agy_conversation: str = "",
) -> None:
    rc = -1
    try:
        if engine == "agy":
            rc = _run_agy_turn(job, text, model, agy_conversation)
        else:
            rc = _run_hermes_turn(job, text, session, model, provider)
    except Exception as exc:
        job.push("\n[console] failed to launch %s: %s\n" % (engine, exc))
        rc = -1
    finally:
        job.finish(rc)
        body = job.body() or "(no output)"
        extra: dict[str, object] = {
            "rc": rc,
            "secs": job.secs,
            "job": job.id,
            "stopped": job.stopped,
            "engine": job.engine,
            "model": job.model,
        }
        if job.engine == "hermes" and job.provider:
            extra["provider"] = job.provider
        if job.engine == "agy" and job.conversation:
            extra["conversation"] = job.conversation
        append_history("assistant", body, **extra)
        with _state_lock:
            if _cur["job"] is job:
                _cur["job"] = None


class WebchatHTTPServer(ThreadingHTTPServer):
    request_queue_size = 32
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    server_version = "ZothConsole/2.3"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def _send_security_headers(self, cache_control: str = "no-store") -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        if cache_control:
            self.send_header("Cache-Control", cache_control)

    def _allowed_hosts(self) -> set[str]:
        return getattr(self.server, "allowed_hosts", ALLOWED_HOSTS)

    def _validate_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in self._allowed_hosts():
            self._json(400, {"error": "invalid host"})
            return False
        return True

    def _is_origin_allowed(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlparse(origin)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        netloc = (parsed.netloc or "").strip().lower()
        return netloc in self._allowed_hosts()

    def _json(
        self,
        code: int,
        obj: dict,
        cookie: str | None = None,
        clear_cookie: bool = False,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._send_security_headers("no-store")
        if clear_cookie:
            self.send_header(
                "Set-Cookie",
                "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" % COOKIE,
            )
        elif cookie is not None:
            self.send_header(
                "Set-Cookie",
                "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
                % (COOKIE, cookie),
            )
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def _file(self, name: str, ctype: str, head_only: bool = False) -> None:
        path = os.path.join(APP_DIR, name)
        if not os.path.isfile(path):
            self._json(404, {"error": "not found"}, head_only=head_only)
            return
        with open(path, "rb") as fh:
            raw = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self._send_security_headers("no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def _health_payload(self) -> dict:
        return {
            "ok": True,
            "service": "hermes-webchat",
            "version": VERSION,
            "auth_required": True,
            "token_configured": bool(get_token()),
            "engines": list(ENGINE_CHOICES),
        }

    def _require_auth(self) -> bool:
        tok = get_token()
        if not tok:
            self._json(503, {"error": "token not configured"})
            return False
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and hmac.compare_digest(v, tok):
                return True
        hdr_tok = self.headers.get("X-Zoth-Token") or ""
        if hdr_tok and hmac.compare_digest(hdr_tok, tok):
            return True
        self._json(401, {"error": "unauthorized"})
        return False

    def log_message(self, fmt: str, *args) -> None:
        return  # quiet; startup banner logged to journal

    def _handle_static_or_health(self, path: str, head_only: bool = False) -> bool:
        if path in ("/health", "/api/health"):
            self._json(200, self._health_payload(), head_only=head_only)
            return True
        if path in ("/", "/index.html"):
            self._file("index.html", "text/html; charset=utf-8", head_only=head_only)
            return True
        if path == "/app.js":
            self._file("app.js", "application/javascript; charset=utf-8", head_only=head_only)
            return True
        if path == "/app.css":
            self._file("app.css", "text/css; charset=utf-8", head_only=head_only)
            return True
        if path == "/favicon.svg":
            self._file("favicon.svg", "image/svg+xml", head_only=head_only)
            return True
        if path == "/robots.txt":
            raw = b"User-agent: *\nDisallow: /\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers("no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
            return True
        return False

    # ---------- OPTIONS ----------
    def do_OPTIONS(self) -> None:
        if not self._validate_host():
            return
        if not self._is_origin_allowed():
            self._json(403, {"error": "cross-origin blocked"})
            return
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self._send_security_headers("no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    # ---------- HEAD ----------
    def do_HEAD(self) -> None:
        if not self._validate_host():
            return
        path, _, qs = self.path.partition("?")
        if path in ("/", "/index.html") and qs:
            params = urllib.parse.parse_qs(qs, keep_blank_values=True)
            if "token" in params:
                self._json(
                    400,
                    {"error": "query token login disabled; use POST /api/login"},
                    head_only=True,
                )
                return
        if self._handle_static_or_health(path, head_only=True):
            return
        self._json(404, {"error": "not found"}, head_only=True)

    # ---------- GET ----------
    def do_GET(self) -> None:
        if not self._validate_host():
            return
        path, _, qs = self.path.partition("?")
        params = urllib.parse.parse_qs(qs, keep_blank_values=True) if qs else {}

        # Reject query-string token login so secrets never enter browser history or Referer logs
        if path in ("/", "/index.html") and "token" in params:
            self._json(
                400,
                {"error": "query token login disabled; use POST /api/login"},
            )
            return

        if self._handle_static_or_health(path, head_only=False):
            return

        if path == "/api/status":
            if not self._require_auth():
                return
            with _state_lock:
                job = _cur["job"]
                cur_session = SESSION
                cur_engine = ENGINE
                cur_hp = HERMES_PROVIDER
                cur_hm = HERMES_MODEL
                cur_am = AGY_MODEL
                cur_ac = AGY_CONVERSATION
            turns, messages, last_secs = get_history_stats()
            self._json(
                200,
                {
                    "ok": True,
                    "version": VERSION,
                    "host": HOSTNAME,
                    "tailnet": TAILNET,
                    "bind": BIND,
                    "port": getattr(self.server, "server_port", PORT),
                    "engine": cur_engine,
                    "session": cur_session,
                    "hermes_provider": cur_hp,
                    "hermes_model": cur_hm,
                    "agy_model": cur_am,
                    "agy_conversation": cur_ac,
                    "busy": bool(job and not job.done),
                    "job": job.id if job else None,
                    "job_engine": job.engine if job else None,
                    "job_model": job.model if job else None,
                    "hermes_bin": os.path.isfile(HERMES_BIN),
                    "agy_bin": bool(AGY_BIN and os.path.isfile(AGY_BIN)),
                    "uptime": int(time.time() - _started),
                    "turns": turns,
                    "messages": messages,
                    "last_secs": last_secs,
                    "auth_required": True,
                },
            )
        elif path == "/api/models":
            if not self._require_auth():
                return
            refresh_flag = (params.get("refresh") or [""])[0].strip().lower() in (
                "1",
                "true",
                "yes",
            )
            self._json(200, get_models_catalog(force_refresh=refresh_flag))
        elif path == "/api/history":
            if not self._require_auth():
                return
            self._json(200, {"messages": read_history()})
        elif path == "/api/stream":
            if not self._require_auth():
                return
            job_id = (params.get("job") or [""])[0]
            with _state_lock:
                job = _jobs.get(job_id)
            if not job:
                self._json(404, {"error": "unknown job"})
                return
            self._stream(job)
        else:
            self._json(404, {"error": "not found"})

    def _sse(self, event: str, data: dict) -> None:
        self.wfile.write(
            ("event: %s\ndata: %s\n\n" % (event, json.dumps(data))).encode("utf-8")
        )
        self.wfile.flush()

    def _stream(self, job: Job) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self._send_security_headers("no-store, no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        q: queue.Queue = queue.Queue(maxsize=SSE_QUEUE_MAX)
        try:
            with job.lock:
                for chunk in job.chunks:
                    self._sse("chunk", {"t": chunk})
                if job.done:
                    self._sse(
                        "done",
                        {
                            "rc": job.rc,
                            "secs": job.secs,
                            "stopped": job.stopped,
                            "engine": job.engine,
                            "model": job.model,
                            "provider": job.provider,
                            "conversation": job.conversation,
                        },
                    )
                    return
                job.clients.append(q)
            while True:
                try:
                    item = q.get(timeout=20)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    self._sse(
                        "done",
                        {
                            "rc": job.rc,
                            "secs": job.secs,
                            "stopped": job.stopped,
                            "engine": job.engine,
                            "model": job.model,
                            "provider": job.provider,
                            "conversation": job.conversation,
                        },
                    )
                    return
                self._sse("chunk", {"t": item})
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with job.lock:
                try:
                    job.clients.remove(q)
                except ValueError:
                    pass

    # ---------- POST ----------
    def _read_json_body(self) -> dict | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._json(400, {"error": "invalid content-length"})
            return None
        raw_len_s = raw_len.strip()
        if not raw_len_s or not raw_len_s.isdigit():
            self._json(400, {"error": "invalid content-length"})
            return None
        length = int(raw_len_s)
        if length < 0:
            self._json(400, {"error": "invalid content-length"})
            return None
        if length > MAX_POST_BYTES:
            self._json(413, {"error": "payload too large"})
            return None
        try:
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw or "{}")
        except Exception:
            self._json(400, {"error": "bad json"})
            return None
        if not isinstance(body, dict):
            self._json(400, {"error": "bad json"})
            return None
        return body

    def do_POST(self) -> None:
        global SESSION, ENGINE, HERMES_PROVIDER, HERMES_MODEL, AGY_MODEL, AGY_CONVERSATION
        if not self._validate_host():
            return
        if not self._is_origin_allowed():
            self._json(403, {"error": "cross-origin blocked"})
            return

        path, _, _qs = self.path.partition("?")
        body = self._read_json_body()
        if body is None:
            return

        if path == "/api/logout":
            self._json(200, {"ok": True}, clear_cookie=True)
            return

        if path == "/api/login":
            tok = get_token()
            if not tok:
                self._json(503, {"error": "token not configured"})
                return
            client_ip = (self.client_address[0] if self.client_address else "") or "unknown"
            if not _check_login_rate_limit(client_ip):
                self._json(
                    429,
                    {"error": "too many attempts"},
                    extra_headers={"Retry-After": str(int(LOGIN_WINDOW_SECS))},
                )
                return
            given = str(body.get("token") or "").strip()
            if given and hmac.compare_digest(given, tok):
                _clear_login_failures(client_ip)
                self._json(200, {"ok": True}, cookie=tok)
            else:
                _record_login_failure(client_ip)
                time.sleep(0.15)
                self._json(403, {"error": "invalid token"})
            return

        if not self._require_auth():
            return

        if path == "/api/engine":
            next_eng = _validate_engine(body.get("engine", ""))
            if not next_eng:
                self._json(400, {"error": "invalid engine (must be 'hermes' or 'agy')"})
                return
            if next_eng == "agy" and not (AGY_BIN and os.path.isfile(AGY_BIN)):
                self._json(400, {"error": "agy CLI binary not installed on host"})
                return
            if next_eng == "hermes" and not os.path.isfile(HERMES_BIN):
                self._json(400, {"error": "hermes CLI binary not installed on host"})
                return
            with _state_lock:
                job = _cur["job"]
                if job and not job.done:
                    self._json(409, {"error": "busy", "job": job.id})
                    return
                ENGINE = next_eng
                _persist_current_state_locked()
                cur_hp = HERMES_PROVIDER
                cur_hm = HERMES_MODEL
                cur_am = AGY_MODEL
                cur_ac = AGY_CONVERSATION
                cur_session = SESSION
            active_model = cur_am if next_eng == "agy" else cur_hm
            label = (
                f"engine -> AGY ({cur_am})"
                if next_eng == "agy"
                else f"engine -> Hermes ({cur_hm} · {cur_hp})"
            )
            append_history("system", label, engine=next_eng, model=active_model)
            self._json(
                200,
                {
                    "ok": True,
                    "engine": next_eng,
                    "session": cur_session,
                    "hermes_provider": cur_hp,
                    "hermes_model": cur_hm,
                    "agy_model": cur_am,
                    "agy_conversation": cur_ac,
                    "message": label,
                },
            )

        elif path == "/api/model":
            raw_eng = body.get("engine")
            with _state_lock:
                job = _cur["job"]
                if job and not job.done:
                    self._json(409, {"error": "busy", "job": job.id})
                    return
                target_eng = _validate_engine(raw_eng) if raw_eng is not None and str(raw_eng).strip() else ENGINE
                cur_session = SESSION
                cur_hp = HERMES_PROVIDER
            if not target_eng:
                self._json(400, {"error": "invalid engine (must be 'hermes' or 'agy')"})
                return

            model_id = _validate_model(body.get("model", ""))
            if not model_id:
                self._json(
                    400,
                    {"error": "invalid model name (must match ^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$)"},
                )
                return

            if target_eng == "agy":
                with _state_lock:
                    AGY_MODEL = model_id
                    _persist_current_state_locked()
                    cur_ac = AGY_CONVERSATION
                msg = f"AGY model -> {model_id}"
                append_history("system", msg, engine="agy", model=model_id)
                self._json(
                    200,
                    {
                        "ok": True,
                        "engine": "agy",
                        "model": model_id,
                        "agy_model": model_id,
                        "agy_conversation": cur_ac,
                        "message": msg,
                    },
                )
                return

            # Hermes model switch
            raw_prov = body.get("provider")
            if raw_prov is not None and str(raw_prov).strip() != "":
                prov_id = _validate_provider(raw_prov)
                if not prov_id:
                    self._json(400, {"error": "invalid provider slug"})
                    return
            else:
                prov_id = cur_hp

            persist_global = bool(body.get("persist_global", False))
            ok, detail = _apply_hermes_model_switch(
                cur_session, model_id, prov_id, persist_global=persist_global
            )
            if not ok:
                self._json(400, {"error": detail})
                return

            with _state_lock:
                HERMES_MODEL = model_id
                if prov_id:
                    HERMES_PROVIDER = prov_id
                _persist_current_state_locked()
                final_prov = HERMES_PROVIDER

            msg = f"Hermes model -> {model_id}" + (f" ({final_prov})" if final_prov else "")
            append_history("system", msg, engine="hermes", model=model_id, provider=final_prov)
            self._json(
                200,
                {
                    "ok": True,
                    "engine": "hermes",
                    "model": model_id,
                    "provider": final_prov,
                    "hermes_model": model_id,
                    "hermes_provider": final_prov,
                    "message": detail,
                },
            )

        elif path == "/api/send":
            text = str(body.get("text") or "").strip()
            if not text:
                self._json(400, {"error": "text required"})
                return
            if len(text) > MAX_TEXT:
                self._json(400, {"error": "text too long (max %d)" % MAX_TEXT})
                return

            raw_eng = body.get("engine")
            override_eng: str | None = None
            if raw_eng is not None and str(raw_eng).strip() != "":
                override_eng = _validate_engine(raw_eng)
                if not override_eng:
                    self._json(400, {"error": "invalid engine"})
                    return

            with _state_lock:
                job = _cur["job"]
                if job and not job.done:
                    self._json(409, {"error": "busy", "job": job.id})
                    return
                active_engine = override_eng or ENGINE
                cur_session = SESSION
                active_model = AGY_MODEL if active_engine == "agy" else HERMES_MODEL
                active_provider = "" if active_engine == "agy" else HERMES_PROVIDER
                active_conv = AGY_CONVERSATION if active_engine == "agy" else ""

                new = Job(
                    text,
                    engine=active_engine,
                    model=active_model,
                    provider=active_provider,
                    conversation=active_conv,
                )
                _jobs[new.id] = new
                if len(_jobs) > 60:
                    for k in list(_jobs)[:-30]:
                        _jobs.pop(k, None)
                _cur["job"] = new

            user_extra: dict[str, object] = {
                "job": new.id,
                "engine": active_engine,
                "model": active_model,
            }
            if active_provider:
                user_extra["provider"] = active_provider
            append_history("user", text, **user_extra)
            threading.Thread(
                target=run_turn,
                args=(
                    new,
                    text,
                    cur_session,
                    active_engine,
                    active_model,
                    active_provider,
                    active_conv,
                ),
                daemon=True,
            ).start()
            self._json(
                200,
                {
                    "job": new.id,
                    "session": cur_session,
                    "engine": active_engine,
                    "model": active_model,
                    "provider": active_provider,
                },
            )

        elif path == "/api/stop":
            with _state_lock:
                job = _cur["job"]
            if job and not job.done and job.proc:
                job.stopped = True
                _kill_process_group(job.proc)
                self._json(200, {"stopped": job.id})
            else:
                self._json(200, {"stopped": None})

        elif path == "/api/history/clear":
            raw_keep = body.get("keep", 0)
            try:
                if isinstance(raw_keep, bool):
                    raise ValueError("bool not int")
                keep_val = int(raw_keep)
            except (TypeError, ValueError):
                self._json(400, {"error": "invalid keep value"})
                return
            kept = truncate_history(keep_val)
            self._json(200, {"kept": kept})

        elif path == "/api/session/new":
            raw_eng = body.get("engine")
            with _state_lock:
                target_eng = (
                    _validate_engine(raw_eng)
                    if raw_eng is not None and str(raw_eng).strip() != ""
                    else ENGINE
                )
            if not target_eng:
                self._json(400, {"error": "invalid engine"})
                return

            if target_eng == "agy":
                with _state_lock:
                    AGY_CONVERSATION = ""
                    _persist_current_state_locked()
                    cur_session = SESSION
                    cur_am = AGY_MODEL
                append_history("system", f"new AGY conversation started (model {cur_am})", engine="agy", model=cur_am)
                self._json(
                    200,
                    {
                        "ok": True,
                        "engine": "agy",
                        "session": cur_session,
                        "agy_conversation": "",
                    },
                )
                return

            raw_sess = body.get("session")
            if raw_sess is not None and str(raw_sess).strip() != "":
                validated = _validate_session_name(str(raw_sess))
                if not validated:
                    self._json(
                        400,
                        {"error": "invalid session name (must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$)"},
                    )
                    return
                next_session = validated
            else:
                next_session = "zoth-webchat-%d" % int(time.time())
            with _state_lock:
                SESSION = next_session
                _persist_current_state_locked()
            append_history("system", "new agent session: %s" % next_session, engine="hermes")
            self._json(200, {"session": next_session, "engine": "hermes"})

        else:
            self._json(404, {"error": "not found"})


def main() -> None:
    httpd = WebchatHTTPServer((BIND, PORT), Handler)
    actual_port = httpd.server_address[1]
    httpd.allowed_hosts = _build_allowed_hosts(BIND, actual_port, TAILNET)
    tok_state = "token" if get_token() else "fail-closed(no-token)"
    print(
        "Zoth Dual-Engine Web Console v%s -> http://%s:%d  (engine=%s, session=%s, hermes=%s/%s, agy=%s, auth=%s, tailnet=%s)"
        % (
            VERSION,
            BIND,
            actual_port,
            ENGINE,
            SESSION,
            HERMES_PROVIDER,
            HERMES_MODEL,
            AGY_MODEL,
            tok_state,
            TAILNET or "down",
        ),
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
