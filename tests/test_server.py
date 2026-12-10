#!/usr/bin/env python3
"""Isolated automated security & functional test suite for hermes-webchat v2.3.0.

Runs exclusively on ephemeral loopback ports (127.0.0.1:<free-port>) with
temporary token files, temporary history directories, and mock hermes + agy
binaries. Never touches live zoth-webchat.service (:8178) or ~/.config/zoth-webchat/token.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "server.py"
CLI_BIN = REPO_ROOT / "bin" / "hermes-webchat"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_mock_hermes(tmp_path: Path, mode: str = "fast") -> Path:
    script = tmp_path / "mock-hermes"
    if mode == "fast":
        body = (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "if '-z' in args:\n"
            "    idx = args.index('-z')\n"
            "    prompt = args[idx + 1] if idx + 1 < len(args) else ''\n"
            "    if prompt.startswith('/model '):\n"
            "        if 'nonexistent-bad-model' in prompt:\n"
            "            print('Error: Model `nonexistent-bad-model` was not found in this provider\\'s model listing.', flush=True)\n"
            "            sys.exit(0)\n"
            "        print('Model switched to `' + prompt.split()[1] + '`', flush=True)\n"
            "        sys.exit(0)\n"
            "print('echo:', ' '.join(args), flush=True)\n"
        )
    elif mode == "slow_child":
        # Spawns a grandchild sleep process to verify process-group killpg cleanup
        body = (
            "#!/usr/bin/env python3\n"
            "import os, subprocess, sys, time\n"
            "pid_file = os.environ.get('MOCK_CHILD_PID_FILE')\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "if pid_file:\n"
            "    open(pid_file, 'w').write(str(child.pid))\n"
            "print('started', flush=True)\n"
            "time.sleep(30)\n"
        )
    else:
        raise ValueError(mode)
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _make_mock_agy(tmp_path: Path) -> Path:
    script = tmp_path / "mock-agy"
    body = (
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'models':\n"
        "    print('gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)', flush=True)\n"
        "    print('gemini-4-carbon-high           Gemini 4 Carbon (High)', flush=True)\n"
        "    print('claude-opus-5-5-high           Claude Opus 5.5 (High)', flush=True)\n"
        "    sys.exit(0)\n"
        "model = ''\n"
        "conv = ''\n"
        "prompt = ''\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    if args[i] == '--model' and i + 1 < len(args):\n"
        "        model = args[i + 1]; i += 2\n"
        "    elif args[i] == '--conversation' and i + 1 < len(args):\n"
        "        conv = args[i + 1]; i += 2\n"
        "    elif args[i] == '-p' and i + 1 < len(args):\n"
        "        prompt = args[i + 1]; i += 2\n"
        "    else:\n"
        "        i += 1\n"
        "cid = conv or 'mock-agy-conv-12345678'\n"
        "print(json.dumps({'event': 'init', 'conversation_id': cid, 'init': {'model': model}}), flush=True)\n"
        "delta = f'AGY[{model}|conv={conv or \"new\"}]: {prompt}'\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': cid, 'step_type': 'agent_response', 'text_delta': delta}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': cid, 'status': 'SUCCESS', 'response': delta}}), flush=True)\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


class RunningServer:
    def __init__(self, tmp_path: Path, token: str | None = "test-secret-token-046", mock_mode: str = "fast"):
        self.tmp_path = tmp_path
        self.port = _free_port()
        self.hist_dir = tmp_path / "webchat_hist"
        self.state_file = self.hist_dir / "state.json"
        self.token_file = tmp_path / "token"
        if token is not None:
            self.token_file.write_text(token + "\n", encoding="utf-8")
            self.token_file.chmod(0o600)
        self.mock_bin = _make_mock_hermes(tmp_path, mode=mock_mode)
        self.mock_agy = _make_mock_agy(tmp_path)
        self.child_pid_file = tmp_path / "child.pid"
        self.proc: subprocess.Popen | None = None

    def start(self) -> "RunningServer":
        env = dict(os.environ)
        env.update(
            {
                "WEBCHAT_HOST": "127.0.0.1",
                "WEBCHAT_PORT": str(self.port),
                "WEBCHAT_TOKEN_FILE": str(self.token_file),
                "WEBCHAT_HISTORY_DIR": str(self.hist_dir),
                "WEBCHAT_STATE_FILE": str(self.state_file),
                "WEBCHAT_SESSION": "test-session",
                "WEBCHAT_HERMES_BIN": str(self.mock_bin),
                "WEBCHAT_AGY_BIN": str(self.mock_agy),
                "WEBCHAT_AGY_PROXY_URL": "",
                "WEBCHAT_TIMEOUT": "30",
                "MOCK_CHILD_PID_FILE": str(self.child_pid_file),
            }
        )
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER_PY)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                status, _, _ = self.request("GET", "/health")
                if status == 200:
                    return self
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("Isolated test server failed to start")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        hdrs = dict(headers or {})
        hdrs.setdefault("Host", f"127.0.0.1:{self.port}")
        if isinstance(body, str):
            body_bytes = body.encode("utf-8")
        else:
            body_bytes = body
        if body_bytes is not None and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(body_bytes))
        try:
            conn.request(method, path, body=body_bytes, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_hdrs, data
        finally:
            conn.close()

    def raw_request(self, raw_http: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_http)
            chunks = []
            while True:
                buf = sock.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
            return b"".join(chunks)


@pytest.fixture
def srv(tmp_path: Path):
    s = RunningServer(tmp_path).start()
    try:
        yield s
    finally:
        s.stop()


def test_fail_closed_when_token_missing(tmp_path: Path):
    s = RunningServer(tmp_path, token=None).start()
    try:
        st, hdrs, data = s.request("GET", "/api/health")
        assert st == 200
        j = json.loads(data)
        assert j["ok"] is True
        assert j["token_configured"] is False
        assert j["auth_required"] is True
        assert j["engines"] == ["hermes", "agy"]
        assert "/home/" not in data.decode()

        st2, _, d2 = s.request("GET", "/api/status")
        assert st2 == 503
        assert json.loads(d2)["error"] == "token not configured"

        st3, _, _ = s.request("POST", "/api/login", headers={"Content-Type": "application/json"}, body='{"token":"x"}')
        assert st3 == 503

        # Hot-reload: creating the token file activates auth without restarting
        s.token_file.write_text("hot-reloaded-token\n", encoding="utf-8")
        s.token_file.chmod(0o600)
        st4, _, d4 = s.request("GET", "/api/health")
        assert st4 == 200 and json.loads(d4)["token_configured"] is True
        st5, _, _ = s.request("GET", "/api/status", headers={"X-Zoth-Token": "hot-reloaded-token"})
        assert st5 == 200
    finally:
        s.stop()


def test_security_headers_csp_no_python_version_and_static_allowlist(srv: RunningServer):
    for path in ("/", "/app.js", "/app.css", "/favicon.svg", "/robots.txt", "/health", "/api/health"):
        st, hdrs, data = srv.request("GET", path)
        assert st == 200, f"{path} returned {st}"
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("x-frame-options") == "DENY"
        assert hdrs.get("referrer-policy") == "no-referrer"
        assert "default-src 'self'" in hdrs.get("content-security-policy", "")
        assert "frame-ancestors 'none'" in hdrs.get("content-security-policy", "")
        assert "Python" not in hdrs.get("server", "")
        assert hdrs.get("server", "").startswith("ZothConsole/2.")

        # HEAD returns 200 with 0 body
        st_h, hdrs_h, data_h = srv.request("HEAD", path)
        assert st_h == 200
        assert data_h == b""
        assert hdrs_h.get("x-content-type-options") == "nosniff"

    # Static allowlist blocks source disclosure & traversal
    for blocked in ("/server.py", "/README.md", "/../etc/passwd", "/LICENSE"):
        st, _, _ = srv.request("GET", blocked)
        assert st == 404, f"{blocked} unexpectedly returned {st}"

    # Query-string token login is rejected (400)
    st_q, _, d_q = srv.request("GET", "/?token=test-secret-token-046")
    assert st_q == 400
    assert "disabled" in json.loads(d_q)["error"]


def test_host_origin_options_and_body_limits(srv: RunningServer):
    # DNS rebinding Host rejected (400)
    st, _, d = srv.request("GET", "/", headers={"Host": "evil.example.invalid"})
    assert st == 400 and json.loads(d)["error"] == "invalid host"

    st_h, _, _ = srv.request("HEAD", "/health", headers={"Host": "evil.example.invalid"})
    assert st_h == 400

    # OPTIONS same-origin / no-origin -> 204; cross-origin -> 403
    st_opt, hdrs_opt, _ = srv.request("OPTIONS", "/api/status")
    assert st_opt == 204
    assert "POST" in hdrs_opt.get("allow", "")

    st_opt_bad, _, _ = srv.request("OPTIONS", "/api/status", headers={"Origin": "https://evil.example.invalid"})
    assert st_opt_bad == 403

    # Cross-origin POST blocked (403) via Origin or Sec-Fetch-Site
    st_co1, _, _ = srv.request(
        "POST", "/api/login",
        headers={"Origin": "https://evil.example.invalid", "Content-Type": "application/json"},
        body='{"token":"test-secret-token-046"}',
    )
    assert st_co1 == 403

    st_co2, _, _ = srv.request(
        "POST", "/api/login",
        headers={"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
        body='{"token":"test-secret-token-046"}',
    )
    assert st_co2 == 403

    # Payload > 65536 bytes -> 413
    big_body = json.dumps({"text": "A" * 70000}).encode("utf-8")
    st_413, _, d_413 = srv.request(
        "POST", "/api/send",
        headers={"X-Zoth-Token": "test-secret-token-046", "Content-Type": "application/json"},
        body=big_body,
    )
    assert st_413 == 413 and json.loads(d_413)["error"] == "payload too large"

    # Negative Content-Length -> 400
    raw_neg = (
        f"POST /api/login HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{srv.port}\r\n"
        f"Content-Length: -5\r\n"
        f"Content-Type: application/json\r\n\r\n"
    ).encode("ascii")
    resp_neg = srv.raw_request(raw_neg)
    assert b"400" in resp_neg.splitlines()[0]

    # Missing Content-Length on POST -> 400
    raw_miss = (
        f"POST /api/logout HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{srv.port}\r\n\r\n"
    ).encode("ascii")
    resp_miss = srv.raw_request(raw_miss)
    assert b"400" in resp_miss.splitlines()[0]


def test_login_logout_and_rate_limit(srv: RunningServer):
    # Successful login sets HttpOnly SameSite=Strict cookie
    st, hdrs, _ = srv.request(
        "POST", "/api/login",
        headers={"Content-Type": "application/json"},
        body='{"token":"test-secret-token-046"}',
    )
    assert st == 200
    sc = hdrs.get("set-cookie", "")
    assert "zc_token=" in sc and "HttpOnly" in sc and "SameSite=Strict" in sc

    # Logout clears cookie
    st_lo, hdrs_lo, _ = srv.request("POST", "/api/logout", headers={"Content-Type": "application/json"}, body="{}")
    assert st_lo == 200
    assert "Max-Age=0" in hdrs_lo.get("set-cookie", "")

    # 5 failed logins -> 403, 6th -> 429 rate limited
    for _ in range(5):
        st_f, _, _ = srv.request(
            "POST", "/api/login",
            headers={"Content-Type": "application/json"},
            body='{"token":"wrong-token"}',
        )
        assert st_f == 403
    st_rl, hdrs_rl, d_rl = srv.request(
        "POST", "/api/login",
        headers={"Content-Type": "application/json"},
        body='{"token":"wrong-token"}',
    )
    assert st_rl == 429
    assert json.loads(d_rl)["error"] == "too many attempts"
    assert hdrs_rl.get("retry-after") == "60"


def test_session_regex_keep_clamp_and_private_permissions(srv: RunningServer):
    auth = {"X-Zoth-Token": "test-secret-token-046", "Content-Type": "application/json"}

    # Leading '-' CLI flag injection rejected (400)
    for bad in ("--evil", "-z", "../escape", "has space", "a" * 65):
        st, _, _ = srv.request("POST", "/api/session/new", headers=auth, body=json.dumps({"session": bad}))
        assert st == 400, f"bad session {bad!r} should return 400, got {st}"

    # Valid session persisted to 0600 state.json
    st_ok, _, d_ok = srv.request("POST", "/api/session/new", headers=auth, body=json.dumps({"session": "ops.v2-run_1"}))
    assert st_ok == 200 and json.loads(d_ok)["session"] == "ops.v2-run_1"
    assert srv.state_file.is_file()
    assert stat.S_IMODE(srv.state_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(srv.hist_dir.stat().st_mode) == 0o700

    # Negative keep value clamped to 0 (clears cleanly instead of keeping wrong slice)
    st_cl, _, d_cl = srv.request("POST", "/api/history/clear", headers=auth, body=json.dumps({"keep": -10}))
    assert st_cl == 200 and json.loads(d_cl)["kept"] == 0


def test_dual_engine_and_model_switching_end_to_end(srv: RunningServer):
    auth = {"X-Zoth-Token": "test-secret-token-046", "Content-Type": "application/json"}

    # 1. /api/models requires auth
    st_unauth, _, _ = srv.request("GET", "/api/models")
    assert st_unauth == 401

    st_cat, _, d_cat = srv.request("GET", "/api/models", headers={"X-Zoth-Token": "test-secret-token-046"})
    assert st_cat == 200
    cat = json.loads(d_cat)
    assert cat["ok"] is True
    assert cat["engine"] == "hermes"
    assert cat["hermes"]["available"] is True
    assert cat["agy"]["available"] is True
    agy_ids = [m["id"] for m in cat["agy"]["models"]]
    assert "gemini-4-neon-xhigh" in agy_ids
    assert "claude-opus-5-5-high" in agy_ids

    # 2. Validation guards against CLI flag injection and invalid engines
    for bad_eng in ("bash", "../agy", "--evil", ""):
        st_e, _, _ = srv.request("POST", "/api/engine", headers=auth, body=json.dumps({"engine": bad_eng}))
        assert st_e == 400
    for bad_model in ("--evil", "-m foo", "bad model space", "../etc/passwd"):
        st_m, _, _ = srv.request("POST", "/api/model", headers=auth, body=json.dumps({"engine": "hermes", "model": bad_model}))
        assert st_m == 400
    st_p, _, _ = srv.request(
        "POST", "/api/model", headers=auth,
        body=json.dumps({"engine": "hermes", "model": "anthropic/claude-opus-5.5", "provider": "--bad"}),
    )
    assert st_p == 400

    # 3. Switch model in Hermes (valid succeeds, unknown model returns 400 without corrupting state)
    st_hm, _, d_hm = srv.request(
        "POST", "/api/model", headers=auth,
        body=json.dumps({"engine": "hermes", "model": "anthropic/claude-opus-5.5", "provider": "nous"}),
    )
    assert st_hm == 200
    hm_obj = json.loads(d_hm)
    assert hm_obj["hermes_model"] == "anthropic/claude-opus-5.5"
    assert hm_obj["hermes_provider"] == "nous"

    st_hm_bad, _, d_hm_bad = srv.request(
        "POST", "/api/model", headers=auth,
        body=json.dumps({"engine": "hermes", "model": "nonexistent-bad-model", "provider": "nous"}),
    )
    assert st_hm_bad == 400
    assert "not found" in json.loads(d_hm_bad)["error"].lower()

    # 4. Switch engine to AGY and switch model in AGY
    st_eng, _, d_eng = srv.request("POST", "/api/engine", headers=auth, body=json.dumps({"engine": "agy"}))
    assert st_eng == 200 and json.loads(d_eng)["engine"] == "agy"

    st_am, _, d_am = srv.request(
        "POST", "/api/model", headers=auth,
        body=json.dumps({"engine": "agy", "model": "claude-opus-5-5-high"}),
    )
    assert st_am == 200 and json.loads(d_am)["agy_model"] == "claude-opus-5-5-high"

    # 5. Send AGY turn 1 -> streams text_delta and auto-captures conversation_id
    st_s1, _, d_s1 = srv.request("POST", "/api/send", headers=auth, body=json.dumps({"text": "hello agy"}))
    assert st_s1 == 200
    j1 = json.loads(d_s1)
    assert j1["engine"] == "agy"
    assert j1["model"] == "claude-opus-5-5-high"

    st_str1, _, raw_str1 = srv.request("GET", f"/api/stream?job={j1['job']}", headers={"X-Zoth-Token": "test-secret-token-046"})
    assert st_str1 == 200
    txt1 = raw_str1.decode("utf-8")
    assert "AGY[claude-opus-5-5-high|conv=new]: hello agy" in txt1
    assert "mock-agy-conv-12345678" in txt1

    # 6. Switch AGY model mid-conversation and verify turn 2 resumes the pinned conversation_id with the new model
    st_am2, _, _ = srv.request(
        "POST", "/api/model", headers=auth,
        body=json.dumps({"engine": "agy", "model": "gemini-4-carbon-high"}),
    )
    assert st_am2 == 200

    st_s2, _, d_s2 = srv.request("POST", "/api/send", headers=auth, body=json.dumps({"text": "second turn"}))
    assert st_s2 == 200
    j2 = json.loads(d_s2)
    st_str2, _, raw_str2 = srv.request("GET", f"/api/stream?job={j2['job']}", headers={"X-Zoth-Token": "test-secret-token-046"})
    assert st_str2 == 200
    assert "AGY[gemini-4-carbon-high|conv=mock-agy-conv-12345678]: second turn" in raw_str2.decode("utf-8")

    # 7. New session on AGY clears pinned agy_conversation
    st_ns, _, d_ns = srv.request("POST", "/api/session/new", headers=auth, body=json.dumps({"engine": "agy"}))
    assert st_ns == 200 and json.loads(d_ns)["agy_conversation"] == ""

    # 8. Switch back to Hermes and verify state persisted in 0600 state.json
    st_back, _, d_back = srv.request("POST", "/api/engine", headers=auth, body=json.dumps({"engine": "hermes"}))
    assert st_back == 200 and json.loads(d_back)["engine"] == "hermes"
    persisted = json.loads(srv.state_file.read_text(encoding="utf-8"))
    assert persisted["engine"] == "hermes"
    assert persisted["hermes_model"] == "anthropic/claude-opus-5.5"
    assert persisted["agy_model"] == "gemini-4-carbon-high"
    assert persisted["agy_conversation"] == ""


def test_concurrent_send_lock_and_killpg_cleanup(tmp_path: Path):
    s = RunningServer(tmp_path, mock_mode="slow_child").start()
    try:
        auth = {"X-Zoth-Token": "test-secret-token-046", "Content-Type": "application/json"}
        results: list[int] = []
        lock = threading.Lock()

        def fire():
            st, _, _ = s.request("POST", "/api/send", headers=auth, body=json.dumps({"text": "run slow"}))
            with lock:
                results.append(st)

        t1 = threading.Thread(target=fire)
        t2 = threading.Thread(target=fire)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Exactly one 200 and one 409 busy — zero racing subprocesses
        assert sorted(results) == [200, 409], f"Expected [200, 409], got {results}"

        # Switching engine/model while busy is rejected with 409
        st_busy_e, _, _ = s.request("POST", "/api/engine", headers=auth, body=json.dumps({"engine": "agy"}))
        assert st_busy_e == 409
        st_busy_m, _, _ = s.request("POST", "/api/model", headers=auth, body=json.dumps({"engine": "agy", "model": "gemini-4-neon-xhigh"}))
        assert st_busy_m == 409

        # Wait briefly for grandchild PID file to appear
        deadline = time.time() + 3.0
        while not s.child_pid_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        child_pid = int(s.child_pid_file.read_text().strip())

        # Stop kills entire process group including grandchild
        st_stop, _, _ = s.request("POST", "/api/stop", headers=auth, body="{}")
        assert st_stop == 200

        deadline = time.time() + 3.0
        alive = True
        while time.time() < deadline:
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        assert not alive, f"Grandchild PID {child_pid} survived /api/stop (killpg failed)"
    finally:
        s.stop()


def test_cli_status_json_zero_home_leaks_and_token_init(tmp_path: Path):
    res = subprocess.run(
        [sys.executable, str(CLI_BIN), "status", "--json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert not re.search(r"/home/[a-zA-Z0-9._-]+", res.stdout), f"Literal /home/ leaked in CLI output: {res.stdout}"
    data = json.loads(res.stdout)
    assert data["service"] == "hermes-webchat"
    assert data["version"] == "2.3.0"
    assert "runtimeState" in data

    # token-init in isolated temp file creates 0600 file in 0700 dir without printing secret
    tok_target = tmp_path / "cfg" / "token"
    env = dict(os.environ)
    env["WEBCHAT_TOKEN_FILE"] = str(tok_target)
    res_init = subprocess.run(
        [sys.executable, str(CLI_BIN), "token-init", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert res_init.returncode == 0, res_init.stderr
    assert tok_target.is_file()
    assert stat.S_IMODE(tok_target.stat().st_mode) == 0o600
    assert stat.S_IMODE(tok_target.parent.stat().st_mode) == 0o700
    secret_val = tok_target.read_text().strip()
    assert len(secret_val) == 64
    assert secret_val not in res_init.stdout
    assert not re.search(r"/home/[a-zA-Z0-9._-]+", res_init.stdout)

    # Calling token-init again without --force preserves existing token
    res_again = subprocess.run(
        [sys.executable, str(CLI_BIN), "token-init", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert res_again.returncode == 0
    assert tok_target.read_text().strip() == secret_val
