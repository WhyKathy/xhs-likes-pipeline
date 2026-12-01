"""Sign in with ChatGPT 的离线单测：模式分流、参数约束、SSE 判定、凭据安全。

假 HTTP / 假 SSE，不发真实网络请求、不碰真实凭据。
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import classifier, compose, llm, siwc  # noqa: E402


def sse(*events: dict) -> bytes:
    return "".join(
        "data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events
    ).encode("utf-8")


def delta(text: str) -> dict:
    return {"type": "response.output_text.delta", "delta": text}


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._body

    def __iter__(self):
        for line in self._body.splitlines(keepends=True):
            yield line


class CredTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tmpdir())

    def test_empty_status_is_safe(self):
        st = siwc.status(self.state)
        self.assertFalse(st["logged_in"])
        self.assertFalse(st["plan_allowed"])
        self.assertIn("chatgpt_auth.json", st["path"])

    def test_save_load_and_no_token_in_status(self):
        siwc.save_creds(self.state, {
            "access_token": "SECRET_ACCESS", "refresh_token": "SECRET_REFRESH",
            "client_id": "oaiapp_x", "scopes": [siwc.PLAN_SCOPE],
        })
        raw = siwc.cred_path(self.state).read_text(encoding="utf-8")
        st = siwc.status(self.state)
        self.assertIn("SECRET_ACCESS", raw)  # 文件里当然有，但下面这些都是脱敏的
        self.assertNotIn("SECRET_ACCESS", json.dumps(st))
        self.assertNotIn("SECRET_REFRESH", json.dumps(st))
        self.assertTrue(st["logged_in"])
        self.assertTrue(st["plan_allowed"])
        if os.name != "nt":
            self.assertEqual(os.stat(siwc.cred_path(self.state)).st_mode & 0o777, 0o600)

    def test_host_id_is_stable(self):
        a = siwc._ensure_host_id({})
        b = siwc._ensure_host_id({"ext_agent_host_id": a})
        self.assertTrue(a.startswith("urn:uuid:"))
        self.assertEqual(a, b)

    def test_pkce_challenge_matches_verifier(self):
        import base64
        import hashlib
        v, c = siwc._pkce()
        expect = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(c, expect)
        self.assertNotIn("=", c)

    def test_clear_creds(self):
        siwc.save_creds(self.state, {"access_token": "x"})
        siwc.clear_creds(self.state)
        self.assertFalse(siwc.cred_path(self.state).exists())


class ConfigTest(unittest.TestCase):
    def test_default_mode_is_chatgpt(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k")
        self.assertEqual(cfg.mode, "chatgpt")
        self.assertFalse(cfg.configured)
        self.assertEqual(cfg.model, "")

    def test_api_mode_explicit(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", mode="api")
        self.assertEqual(cfg.mode, "api")
        self.assertTrue(cfg.configured)
        self.assertEqual(cfg.model, "gpt-4o-mini")

    def test_chatgpt_mode_uses_credential_state(self):
        state = Path(tmpdir())
        cfg = classifier.LLMConfig(mode="chatgpt", state_dir=state)
        self.assertEqual(cfg.model, "")
        self.assertFalse(cfg.configured)
        siwc.save_creds(state, {"access_token": "x", "client_id": "oaiapp_y"})
        self.assertTrue(classifier.LLMConfig(mode="chatgpt", state_dir=state).configured)

    def test_load_config_reads_mode(self):
        state = Path(tmpdir())
        (state / "config.json").write_text(
            json.dumps({"llm": {"mode": "chatgpt", "model": "gpt-6.2-sol"}}), encoding="utf-8"
        )
        cfg = classifier.load_config(state)
        self.assertEqual(cfg.mode, "chatgpt")
        self.assertEqual(cfg.model, "gpt-6.2-sol")
        with patch.dict(os.environ, {"PIPE_LLM_MODE": "api", "PIPE_LLM_MODEL": "m"}):
            self.assertEqual(classifier.load_config(state).mode, "api")


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tmpdir())
        siwc.save_creds(self.state, {
            "access_token": "ACCESS", "refresh_token": "REFRESH",
            "client_id": "oaiapp_x", "scopes": [siwc.PLAN_SCOPE],
            "expires_at": 9e18, "ext_agent_host_id": "urn:uuid:x",
        })

    def _chat(self, events, *, model="gpt-6.2-sol"):
        reqs = []

        def fake_urlopen(req, timeout=None):
            reqs.append((req, timeout))
            return FakeResponse(sse(*events))

        with patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            text = siwc.chat("系统提示", "用户内容", model, self.state)
        return text, reqs[0][0]

    def test_success_requires_completed(self):
        text, req = self._chat([delta("你好"), delta("世界"),
                                {"type": "response.completed"}])
        self.assertEqual(text, "你好世界")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], "gpt-6.2-sol")
        self.assertFalse(body["store"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["instructions"], "系统提示")
        self.assertEqual(body["input"], [{"role": "user", "content": "用户内容"}])
        for forbidden in ("temperature", "max_tokens", "max_output_tokens", "top_p"):
            self.assertNotIn(forbidden, body)
        self.assertEqual(req.get_header("Authorization"), "Bearer ACCESS")

    def test_failed_event_discards_output(self):
        with self.assertRaises(siwc.SIWCError):
            self._chat([delta("半截"), {"type": "response.failed", "response": {"error": {"code": "bad"}}}])

    def test_incomplete_and_interrupted_are_failures(self):
        for events in (
            [delta("半截"), {"type": "response.incomplete"}],
            [delta("半截")],  # 没有 response.completed
        ):
            with self.subTest(events=events), self.assertRaises(siwc.SIWCError):
                self._chat(events)

    def test_usage_limit_error_is_explicit(self):
        with self.assertRaises(siwc.SIWCError) as cm:
            self._chat([{"type": "response.failed", "response": {
                "error": {"code": "subscription_sharing_usage_limit_exceeded"}}}])
        self.assertIn("settings/usage", str(cm.exception))
        self.assertEqual(cm.exception.code, "subscription_sharing_usage_limit_exceeded")

    def test_no_model_refuses_to_pick_one(self):
        with patch.object(siwc, "access_token") as access_token:
            with self.assertRaisesRegex(siwc.SIWCError, "PIPE_LLM_MODEL"):
                siwc.chat("s", "u", "", self.state)
        access_token.assert_not_called()

    def test_llm_dispatches_to_siwc(self):
        cfg = classifier.LLMConfig(mode="chatgpt", state_dir=self.state, model="gpt-6.2-sol")
        with patch.object(siwc, "chat", return_value="# 汇总\n正文") as fake:
            out = llm.chat(cfg, "sys", "user")
        self.assertEqual(out, "# 汇总\n正文")
        self.assertEqual(fake.call_args.args[:3], ("sys", "user", "gpt-6.2-sol"))

    def test_api_mode_unchanged(self):
        cfg = classifier.LLMConfig(base_url="http://x/v1", api_key="SECRET", model="m", mode="api")
        seen = []

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"choices":[{"message":{"content":"ok"}}]}'

        def fake(req, timeout=None):
            seen.append(req)
            return R()

        with patch.object(llm.urllib.request, "urlopen", fake):
            self.assertEqual(llm.chat(cfg, "s", "u"), "ok")
        self.assertEqual(seen[0].full_url, "http://x/v1/chat/completions")
        self.assertNotIn("SECRET", str(llm.chat.__doc__ or ""))

    def test_suggest_routes_through_llm(self):
        """回归：suggest 曾经自己发请求。

        chatgpt 模式下 base_url 是空串，Request 构造时 URL 没有 scheme，直接抛
        ValueError——它还会逃出「任何失败都不抛异常」的承诺，于是 worker 把每一条
        笔记都记成 dead。改成走 llm.chat 后两种模式只有一处差异。
        """
        cfg = classifier.LLMConfig(mode="chatgpt", state_dir=self.state, model="gpt-6.2-sol")
        reply = '{"topic": "面经题库", "confidence": "high"}'
        with patch.object(llm, "chat", return_value=reply) as fake:
            topic, conf, note = classifier.suggest(cfg, "payload")
        self.assertEqual((topic, conf, note), ("面经题库", "high", "gpt-6.2-sol"))
        fake.assert_called_once()
        self.assertIn("面经题库", fake.call_args.args[1])  # 提示词带着词表

    def test_suggest_drops_words_outside_vocabulary(self):
        """自由词表会让口径随模型措辞漂移，词表外的词一律作废。"""
        cfg = classifier.LLMConfig(mode="chatgpt", state_dir=self.state, model="gpt-6.2-sol")
        reply = '{"topic": "AI Agent 工程实践", "confidence": "high"}'
        with patch.object(llm, "chat", return_value=reply):
            topic, conf, _ = classifier.suggest(cfg, "payload")
        self.assertEqual((topic, conf), ("", "low"))

    def test_suggest_swallows_llm_error(self):
        cfg = classifier.LLMConfig(mode="chatgpt", state_dir=self.state, model="gpt-6.2-sol")
        with patch.object(llm, "chat", side_effect=llm.LLMError("LLM 返回 HTTP 500")):
            cat, conf, note = classifier.suggest(cfg, "payload")
        self.assertEqual((cat, conf), ("", "low"))
        self.assertIn("HTTP 500", note)


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tmpdir())

    def test_refresh_before_expiry(self):
        siwc.save_creds(self.state, {
            "access_token": "OLD", "refresh_token": "R1", "client_id": "oaiapp_x",
            "expires_at": 9e18, "scopes": [siwc.PLAN_SCOPE],
        })
        self.assertEqual(siwc.access_token(self.state), "OLD")

    def test_refresh_rotates_and_persists(self):
        siwc.save_creds(self.state, {
            "access_token": "OLD", "refresh_token": "R1", "client_id": "oaiapp_x",
            "expires_at": 0, "scopes": [siwc.PLAN_SCOPE],
        })
        replies = [{
            "access_token": "NEW", "refresh_token": "R2", "expires_in": 3600,
            "scope": siwc.SCOPES,
        }]

        def fake(url, fields, **kwargs):
            data = urllib.parse.urlencode(fields).encode("utf-8")
            self.assertIn("grant_type=refresh_token", data.decode())
            self.assertIn("client_id=oaiapp_x", data.decode())
            self.assertIn("refresh_token=R1", data.decode())
            self.assertIn("resource=", data.decode())
            self.assertNotIn("scope=", data.decode())
            return replies[0]

        with patch.object(siwc, "_post_form", fake):
            self.assertEqual(siwc.access_token(self.state), "NEW")
        saved = siwc.load_creds(self.state)
        self.assertEqual(saved["access_token"], "NEW")
        self.assertEqual(saved["refresh_token"], "R2")

    def test_invalid_grant_clears_credentials(self):
        siwc.save_creds(self.state, {
            "access_token": "OLD", "refresh_token": "R1", "client_id": "oaiapp_x",
            "expires_at": 0,
        })
        with patch.object(siwc, "_post_form", side_effect=siwc.SIWCError("bad", "invalid_grant")):
            with self.assertRaises(siwc.SIWCError) as cm:
                siwc.access_token(self.state)
        self.assertIn("llm login", str(cm.exception))
        self.assertEqual(siwc.load_creds(self.state), {"client_id": "oaiapp_x"})

    def test_refresh_waits_for_another_process_then_reads_replacement(self):
        siwc.save_creds(self.state, {
            "access_token": "OLD", "refresh_token": "OLD_REFRESH",
            "client_id": "oaiapp_x", "expires_at": 0,
        })
        self.assertTrue(siwc.status(self.state)["needs_refresh"])
        script = """
import sys
from pathlib import Path
from unittest.mock import patch
from service import siwc
print("ready", flush=True)
with patch.object(siwc, "_post_form", side_effect=AssertionError("must reuse replacement")):
    assert siwc.access_token(Path(sys.argv[1])) == "NEW"
"""
        child = None
        try:
            with siwc._credential_lock(self.state):
                child = subprocess.Popen(
                    [sys.executable, "-c", script, str(self.state)], cwd=ROOT,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.assertEqual(child.stdout.readline(), "ready\n")
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.25)
                siwc.save_creds(self.state, {
                    "access_token": "NEW", "refresh_token": "NEW_REFRESH",
                    "client_id": "oaiapp_x", "expires_at": siwc.time.time() + 3600,
                })
            _, errors = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, errors)
            self.assertFalse(siwc.status(self.state)["needs_refresh"])
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate()


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tmpdir())
        browser_open = patch.object(
            siwc.webbrowser, "open", side_effect=AssertionError("OAuth tests must not open a real browser"),
        )
        browser_open.start()
        self.addCleanup(browser_open.stop)

    def test_real_callback_reaches_login_loop(self):
        """回归：handler 写 self.result 时，真实回调永远到不了 login()。"""
        server = http.server.HTTPServer(("127.0.0.1", 0), siwc._Callback)
        siwc._Callback.result = {}
        port = server.server_address[1]
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/auth/callback?code=C&state=S&client_id=oaiapp_x")
            response = conn.getresponse()
            response.read()
            conn.close()
            thread.join(timeout=5)
        finally:
            server.server_close()

        self.assertEqual(siwc._Callback.result.get("code"), "C")
        self.assertEqual(siwc._Callback.result.get("client_id"), "oaiapp_x")

    def test_login_dynamic_registration_saves_issued_client_id(self):
        seen = {}
        url_holder = [""]

        class FakeServer:
            timeout = 0
            server_address = ("127.0.0.1", 1455)

            def __init__(self, addr, handler):
                seen["addr"] = addr

            def handle_request(self):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)
                siwc._Callback.result = {
                    "code": "C", "state": query["state"][0],
                    "client_id": "oaiapp_issued", "scope": siwc.SCOPES,
                }

            def server_close(self):
                pass

        def fake_urlopen(req, timeout=None):
            body = urllib.parse.parse_qs(req.data.decode())
            seen["token_body"] = body
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"id_token":"I","expires_in":3600,"scope":"' +
                                siwc.SCOPES.encode() + b'"}')

        def capture_say(text):
            seen.setdefault("lines", []).append(text)
            if "authorize?" in text:
                url_holder[0] = text

        with patch.object(siwc.http.server, "HTTPServer", FakeServer), \
                patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            st = siwc.login(self.state, open_browser=False, wait=True, ask=capture_say)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)
        self.assertEqual(query["client_id"], [siwc.DYNAMIC_CLIENT])
        self.assertEqual(query["agent_name_hint"], [siwc.AGENT_NAME])
        self.assertTrue(query["ext_agent_host_id"][0].startswith("urn:uuid:"))
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["scope"], [siwc.SCOPES])
        self.assertEqual(query["resource"], [siwc.RESOURCE])
        self.assertTrue(st["logged_in"])
        self.assertTrue(st["plan_allowed"])
        self.assertEqual(siwc.load_creds(self.state)["client_id"], "oaiapp_issued")
        body = seen["token_body"]
        self.assertEqual(body["grant_type"], ["authorization_code"])
        self.assertEqual(body["client_id"], ["oaiapp_issued"])
        self.assertTrue(body["code_verifier"][0])
        self.assertEqual(body["redirect_uri"], query["redirect_uri"])
        self.assertEqual(body["resource"], [siwc.RESOURCE])

    def test_login_wrong_state_is_rejected(self):
        class FakeServer:
            timeout = 0
            server_address = ("127.0.0.1", 1455)

            def __init__(self, addr, handler): pass
            def handle_request(self):
                siwc._Callback.result = {"code": "C", "state": "WRONG", "client_id": "oaiapp_x"}
            def server_close(self): pass

        with patch.object(siwc.http.server, "HTTPServer", FakeServer), \
                patch.object(siwc.webbrowser, "open"):
            with self.assertRaises(siwc.SIWCError) as cm:
                siwc.login(self.state, wait=True, ask=lambda _: None)
        self.assertIn("state", str(cm.exception))

    def test_login_default_starts_listener_before_browser(self):
        """默认 login 先起本地回调监听，再开浏览器；只占一个前台命令。"""
        order = []
        url_holder = [""]
        state_dir = self.state
        siwc._Callback.result = {}

        class FakeServer:
            timeout = 0
            server_address = ("127.0.0.1", 1455)

            def __init__(self, addr, handler):
                order.append("server")

            def handle_request(self):
                state = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)["state"][0]
                pending = siwc.load_pending(state_dir, state)
                if not (pending.get("verifier") and pending.get("nonce")):
                    raise AssertionError("回调前没保存 PKCE 状态")
                query = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)
                siwc._Callback.result = {
                    "code": "C", "state": query["state"][0],
                    "client_id": "oaiapp_issued", "scope": siwc.SCOPES,
                }

            def server_close(self):
                pass

        def fake_browser(url):
            order.append("browser")

        def fake_urlopen(req, timeout=None):
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"expires_in":3600,"scope":"' + siwc.SCOPES.encode() + b'"}')

        def capture(text):
            if "authorize?" in text:
                url_holder[0] = text

        with patch.object(siwc.http.server, "HTTPServer", FakeServer), \
                patch.object(siwc.webbrowser, "open", fake_browser), \
                patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            st = siwc.login(self.state, open_browser=True, ask=capture)

        self.assertEqual(order, ["server", "browser"])
        self.assertTrue(st["logged_in"])
        self.assertFalse(list(self.state.glob("chatgpt_login_pending*.json")))

    def test_login_saves_pending_verifier(self):
        """发起授权时把 PKCE 状态落盘，端口没接住也能补完。"""
        seen = {}
        url_holder = [""]

        class FakeServer:
            timeout = 0
            server_address = ("127.0.0.1", 1455)

            def __init__(self, addr, handler): pass

            def handle_request(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)
                siwc._Callback.result = {
                    "code": "C", "state": q["state"][0],
                    "client_id": "oaiapp_x", "scope": siwc.SCOPES,
                }

            def server_close(self): pass

        def fake_urlopen(req, timeout=None):
            seen["token_body"] = urllib.parse.parse_qs(req.data.decode())
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"expires_in":3600,"scope":"' + siwc.SCOPES.encode() + b'"}')

        def capture(text):
            if "authorize?" in text:
                url_holder[0] = text

        # 让 handle_request 直接抛错，模拟回调根本没到（进程即将超时退出）。
        with patch.object(siwc.http.server, "HTTPServer", FakeServer), \
                patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            # 先只跑到生成 URL，检查 pending 是否落盘。
            class StopLoop(Exception): pass
            with patch.object(siwc.time, "time", side_effect=[0, 1, 999]):
                try:
                    siwc.login(self.state, open_browser=False, wait=True, ask=capture, timeout=1)
                except siwc.SIWCError:
                    pass

        state = urllib.parse.parse_qs(urllib.parse.urlparse(url_holder[0]).query)["state"][0]
        pending = siwc.load_pending(self.state, state)
        self.assertTrue(pending.get("verifier"))
        self.assertTrue(pending.get("redirect", "").startswith("http://127.0.0.1:"))
        self.assertEqual(pending["state"], state)
        self.assertEqual(len(list(self.state.glob("chatgpt_login_pending*.json"))), 1)

    def test_login_from_callback_completes_after_process_exit(self):
        """进程退出、端口没接住后，贴回浏览器地址栏 URL 仍能换出 token。"""
        pending = {
            "state": "ST", "verifier": "VER", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        }
        siwc.save_pending(self.state, pending)
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["token_body"] = urllib.parse.parse_qs(req.data.decode())
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"expires_in":3600,"scope":"' + siwc.SCOPES.encode() + b'"}')

        cb = ("http://127.0.0.1:1455/auth/callback?code=C&state=ST&client_id=oaiapp_x")
        with patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            st = siwc.login_from_callback(self.state, cb)

        self.assertTrue(st["logged_in"])
        self.assertEqual(seen["token_body"]["code_verifier"], ["VER"])
        self.assertEqual(seen["token_body"]["code"], ["C"])
        self.assertEqual(siwc.load_creds(self.state)["client_id"], "oaiapp_x")
        # 成功后 pending 清掉，不能重复用同一个 code
        self.assertFalse(list(self.state.glob("chatgpt_login_pending*.json")))

    def test_pending_is_scoped_by_state_not_overwritten(self):
        """两条授权链接各自保存 verifier；A 的回调只能用 A 的 verifier。"""
        siwc.save_pending(self.state, {
            "state": "ST_A", "verifier": "VER_A", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        })
        siwc.save_pending(self.state, {
            "state": "ST_B", "verifier": "VER_B", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        })
        self.assertEqual(siwc.load_pending(self.state, "ST_A")["verifier"], "VER_A")
        self.assertEqual(siwc.load_pending(self.state, "ST_B")["verifier"], "VER_B")

        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["verifier"] = urllib.parse.parse_qs(req.data.decode())["code_verifier"][0]
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"expires_in":3600,"scope":"' + siwc.SCOPES.encode() + b'"}')

        cb_a = "http://127.0.0.1:1455/auth/callback?code=C&state=ST_A&client_id=oaiapp_x"
        with patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            siwc.login_from_callback(self.state, cb_a)
        self.assertEqual(seen["verifier"], "VER_A")

    def test_clear_pending_is_scoped_by_state(self):
        siwc.save_pending(self.state, {
            "state": "ST_A", "verifier": "VER_A", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        })
        siwc.save_pending(self.state, {
            "state": "ST_B", "verifier": "VER_B", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        })
        siwc.clear_pending(self.state, "ST_A")
        self.assertFalse(siwc.load_pending(self.state, "ST_A"))
        self.assertEqual(siwc.load_pending(self.state, "ST_B")["verifier"], "VER_B")

    def test_login_no_wait_keeps_manual_fallback(self):
        lines = []

        def capture(text):
            lines.append(text)

        with patch.object(siwc.http.server, "HTTPServer",
                          side_effect=AssertionError("不该启动监听")):
            st = siwc.login(self.state, open_browser=False, wait=False, ask=capture)
        self.assertIsNone(st)
        self.assertTrue(any("authorize?" in s for s in lines))
        self.assertTrue(any("--callback-url" in s for s in lines))

    def test_exchange_rejects_dynamic_registration_client(self):
        pending = {
            "state": "ST", "verifier": "VER", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "",
        }
        result = {"code": "C", "state": "ST", "client_id": siwc.DYNAMIC_CLIENT}
        with self.assertRaises(siwc.SIWCError) as cm:
            siwc._exchange_code(self.state, result, pending)
        self.assertIn("dynamic_agent_client", str(cm.exception))

    def test_reauthorization_without_callback_client_uses_saved_issued_id(self):
        siwc.save_pending(self.state, {
            "state": "ST", "verifier": "VER", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_saved",
        })
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["body"] = urllib.parse.parse_qs(req.data.decode())
            return FakeResponse(b'{"access_token":"A","refresh_token":"R",'
                                b'"expires_in":3600,"scope":"' + siwc.SCOPES.encode() + b'"}')

        cb = "http://127.0.0.1:1455/auth/callback?code=C&state=ST"
        with patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            st = siwc.login_from_callback(self.state, cb)
        self.assertTrue(st["logged_in"])
        self.assertEqual(seen["body"]["client_id"], ["oaiapp_saved"])

    def test_login_from_callback_rejects_unknown_state(self):
        siwc.save_pending(self.state, {
            "state": "ST", "verifier": "VER", "host": "urn:uuid:x",
            "redirect": "http://127.0.0.1:1455/auth/callback", "issued": "oaiapp_x",
        })
        wrong = "http://127.0.0.1:1455/auth/callback?code=C&state=WRONG&client_id=oaiapp_x"
        with self.assertRaises(siwc.SIWCError) as cm:
            siwc.login_from_callback(self.state, wrong)
        self.assertIn("授权状态不在本机", str(cm.exception))

    def test_login_without_plan_scope_is_rejected(self):
        class FakeServer:
            timeout = 0
            server_address = ("127.0.0.1", 1455)

            def __init__(self, addr, handler): pass
            def handle_request(self):
                siwc._Callback.result = {"code": "C", "state": seen_state[0], "client_id": "oaiapp_x"}
            def server_close(self): pass

        seen_state = [""]

        def capture_say(text):
            if "authorize?" in text:
                seen_state[0] = urllib.parse.parse_qs(urllib.parse.urlparse(text).query)["state"][0]

        def fake_urlopen(req, timeout=None):
            return FakeResponse(b'{"access_token":"A","scope":"openid profile"}')

        with patch.object(siwc.http.server, "HTTPServer", FakeServer), \
                patch.object(siwc.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(siwc.SIWCError) as cm:
                siwc.login(self.state, open_browser=False, wait=True, ask=capture_say)
        self.assertIn("chatgpt.tokens.use.direct", str(cm.exception))
        self.assertFalse(siwc.load_creds(self.state).get("access_token"))


class ModelsTest(unittest.TestCase):
    def test_filters_visible_models(self):
        state = Path(tmpdir())
        body = {"models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT 6.2", "visibility": "list"},
            {"slug": "hidden", "display_name": "Hidden", "visibility": "none"},
        ]}
        with patch.object(siwc, "_json_request", return_value=body):
            self.assertEqual(siwc.list_models(state, "T"), [("gpt-6.2-sol", "GPT 6.2")])


if __name__ == "__main__":
    unittest.main()
