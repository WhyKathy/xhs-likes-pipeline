"""Sign in with ChatGPT：OAuth 登录与 Responses API 调用。

只访问 OpenAI 官方端点，不碰小红书登录态。零第三方依赖：PKCE 用 secrets/hashlib，
loopback 回调用 http.server，SSE 用 urllib 按行读。

凭据只存本机的 state_dir/chatgpt_auth.json（0600），不进仓库、不进日志。
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from pathlib import Path

from . import store

AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
MODELS_URL = "https://api.openai.com/v1/models"
RESPONSES_URL = "https://api.openai.com/v1/responses"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
AGENT_NAME = "xhs-likes-pipeline"
DYNAMIC_CLIENT = "dynamic_agent_client"
CRED_FILE = "chatgpt_auth.json"
PENDING_FILE = "chatgpt_login_pending.json"

USAGE_ERRORS = {
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_usage_unavailable",
}
RELOGIN_ERRORS = {
    "invalid_grant", "invalid_refresh_token", "token_expired",
    "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused",
}
MAX_TEXT = 16 * 1024 * 1024


class SIWCError(RuntimeError):
    """登录、刷新或推理失败；message 已脱敏，可直接显示给用户。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 凭据


def cred_path(state_dir: Path) -> Path:
    return Path(state_dir) / CRED_FILE


def load_creds(state_dir: Path) -> dict:
    path = cred_path(state_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_creds(state_dir: Path) -> None:
    creds = load_creds(state_dir)
    identity = {key: creds[key] for key in ("client_id", "ext_agent_host_id", "model") if key in creds}
    if identity:
        save_creds(state_dir, identity)
    else:
        cred_path(state_dir).unlink(missing_ok=True)


@contextmanager
def _credential_lock(state_dir: Path):
    """Keep token reads and writes serialized across CLI processes."""
    try:
        with store.file_lock(cred_path(state_dir).with_suffix(".lock")):
            yield
    except OSError:
        raise SIWCError("无法访问本地 ChatGPT 凭据，请检查状态目录权限") from None


def _pending_path(state_dir: Path, state: str = "") -> Path:
    """按 state 分文件存：每条授权链接的 verifier 独立保留，不会被后一次覆盖。"""
    name = f"{Path(PENDING_FILE).stem}_{state}.json" if state else PENDING_FILE
    return Path(state_dir) / name


def _atomic_write(path: Path, data: dict) -> None:
    store.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def save_creds(state_dir: Path, data: dict) -> None:
    """写凭据；凭据不进日志。"""
    _atomic_write(cred_path(state_dir), data)


def save_pending(state_dir: Path, data: dict) -> None:
    """授权中途状态（含 PKCE verifier），0600 原子写。

    verifier 只存在发起授权的进程内存里，进程一退出 code 就作废。落盘后
    即使本地回调端口没接住，也能用 llm login --callback-url 补完这一次。
    按 state 单独留一份，避免用户点到旧标签页时 verifier 已被新登录冲掉。
    """
    _atomic_write(_pending_path(state_dir), data)
    state = (data.get("state") or "").strip()
    if state:
        _atomic_write(_pending_path(state_dir, state), data)


def load_pending(state_dir: Path, state: str = "") -> dict:
    state = (state or "").strip()
    path = _pending_path(state_dir, state)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_pending(state_dir: Path, state: str = "") -> None:
    """清掉本次授权的 pending；按 state 清理，不误删别的授权。"""
    state = (state or "").strip()
    paths = [_pending_path(state_dir, state)] if state else [_pending_path(state_dir)]
    default = _pending_path(state_dir)
    if state and default not in paths:
        try:
            data = json.loads(default.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if not data or data.get("state") == state:
            paths.append(default)
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def status(state_dir: Path) -> dict:
    """只报状态，不返回任何 token 值。"""
    c = load_creds(state_dir)
    scopes = set(c.get("scopes") or [])
    model = (c.get("model") or "").strip()
    expires = c.get("expires_at")
    expires_soon = isinstance(expires, (int, float)) and expires - time.time() <= 60
    expires_passed = isinstance(expires, (int, float)) and expires <= time.time()
    refreshable = bool(c.get("refresh_token") and c.get("client_id") not in (None, "", DYNAMIC_CLIENT))
    return {
        "logged_in": refreshable or bool(c.get("access_token") and not expires_passed),
        "needs_refresh": refreshable and (expires_soon or not c.get("access_token")),
        "plan_allowed": PLAN_SCOPE in scopes,
        "client_id": bool(c.get("client_id")),
        "host_id": bool(c.get("ext_agent_host_id")),
        "model": model,
        "expires_at": c.get("expires_at"),
        "path": str(cred_path(state_dir)),
    }


def _ensure_host_id(creds: dict) -> str:
    host = (creds.get("ext_agent_host_id") or "").strip()
    if not host:
        host = "urn:uuid:" + str(uuid.uuid4())
        creds["ext_agent_host_id"] = host
    return host


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pkce() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


# ---------------------------------------------------------------- HTTP helpers


def _raise_http_error(e: urllib.error.HTTPError) -> None:
    """把 HTTP 错误归类成用户能行动的话，不带响应体原文（可能含提交内容）。"""
    try:
        obj = json.loads(e.read().decode("utf-8", "replace"))
    except (json.JSONDecodeError, OSError):
        obj = {}
    if not isinstance(obj, dict):
        obj = {}
    code = _error_code(obj)
    if code == "subscription_sharing_usage_unavailable":
        raise SIWCError("ChatGPT 套餐用量暂时无法查询，请稍后重试", code) from None
    if e.code == 429 and code in USAGE_ERRORS:
        raise SIWCError(
            "ChatGPT 套餐额度或本应用限额已用尽，到 https://chatgpt.com/settings/usage 查看；不自动重试",
            code,
        ) from None
    if code == "invalid_client":
        raise SIWCError("OpenAI 无法识别这份 OAuth 客户端，请检查客户端配置", code) from None
    if e.code == 401:
        raise SIWCError(f"OpenAI 未接受请求的身份或权限（HTTP 401，{code or '未知原因'}）", code) from None
    detail = obj.get("detail") if isinstance(obj.get("detail"), str) else ""
    raise SIWCError(f"OpenAI 返回错误：{detail or code or f'HTTP {e.code}'}（HTTP {e.code}）", code) from None


def _json_request(url: str, *, method: str = "GET", headers: dict | None = None,
                  data: bytes | None = None, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        _raise_http_error(e)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SIWCError(f"无法连接 OpenAI：{type(e).__name__}") from None
    try:
        obj = json.loads(body)
    except json.JSONDecodeError:
        raise SIWCError("OpenAI 返回的不是合法 JSON") from None
    if not isinstance(obj, dict):
        raise SIWCError("OpenAI 返回结构不符合预期")
    code = _error_code(obj)
    if code:
        if code in USAGE_ERRORS:
            raise SIWCError("ChatGPT 套餐额度或本应用限额已用尽，请到用量设置页查看", code)
        raise SIWCError(f"OpenAI 返回错误：{code}", code)
    return obj


def _error_code(obj: dict) -> str:
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or "")
    if isinstance(err, str):
        return err
    return str(obj.get("code") or "")


def _post_form(url: str, fields: dict, timeout: float = 30.0) -> dict:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    return _json_request(
        url, method="POST", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"},
        timeout=timeout,
    )


# ---------------------------------------------------------------- 登录


class _Callback(http.server.BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/auth/callback":
            self.send_error(404)
            return
        # 必须写类属性：login() 的等待循环读的是 _Callback.result。
        # 写成 self.result 只会落到 handler 实例上，回调看起来成功，主循环
        # 却永远等不到结果，最后只能超时。
        type(self).result = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write("登录完成，可以关掉这个页面回到终端。".encode("utf-8"))

    def log_message(self, *args) -> None:
        pass  # 回调 URL 带 code，绝不写日志


def _exchange_code(state_dir: Path, result: dict, pending: dict) -> dict:
    """用回调参数 + 落盘的 PKCE 状态换 token。回调自动收到和手动贴 URL 都走这里。"""
    if not pending:
        raise SIWCError("回调 state 不匹配或授权状态不在本机，已丢弃这次授权")
    state = pending.get("state") or ""
    verifier = pending.get("verifier") or ""
    host = pending.get("host") or ""
    redirect = pending.get("redirect") or ""
    issued = pending.get("issued") or ""
    if not (state and verifier and host and redirect):
        raise SIWCError("本地授权状态不完整，请重新运行 llm login")

    if result.get("error"):
        raise SIWCError(f"授权被拒绝：{result['error']}")
    if result.get("state") != state:
        raise SIWCError("回调 state 不匹配，已丢弃这次授权")
    code = (result.get("code") or "").strip()
    if not code:
        raise SIWCError("回调里没有 authorization code")

    new_client = (result.get("client_id") or "").strip()
    if issued and new_client and new_client != issued:
        raise SIWCError("回调返回的 client_id 与已保存的不一致，已丢弃")
    # dynamic_agent_client 只是首次注册入口，官方明确要求用它换不到 token。
    # 新注册从回调里取 issued client_id；再授权回调可能省略，用本机保存的。
    client_id = issued or new_client
    if not client_id or client_id == DYNAMIC_CLIENT:
        raise SIWCError(
            "注册未完成：回调没有返回可用的 client_id，不能用 dynamic_agent_client 换 token；"
            "请重新运行 llm login 完成授权"
        )

    token = _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect,
        "resource": RESOURCE,
    })
    scopes = set((token.get("scope") or "").split())
    if PLAN_SCOPE not in scopes:
        raise SIWCError("授权没有包含 ChatGPT 套餐使用权（chatgpt.tokens.use.direct），不能用会员额度调用")

    fresh = {
        "ext_agent_host_id": host,
        "client_id": client_id,
        "id_token": token.get("id_token", ""),
        "access_token": token.get("access_token", ""),
        "refresh_token": token.get("refresh_token", ""),
        "token_type": token.get("token_type", "Bearer"),
        "scopes": sorted(scopes),
        "expires_at": time.time() + float(token.get("expires_in") or 3600),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if not fresh["access_token"]:
        raise SIWCError("token 响应里没有 access_token")
    with _credential_lock(state_dir):
        save_creds(state_dir, fresh)
    clear_pending(state_dir, state)
    return status(state_dir)


def login_from_callback(state_dir: Path, callback_url: str) -> dict:
    """本地端口没接住回调时的兜底：把浏览器地址栏的 URL 贴回来换 token。"""
    parsed = urllib.parse.urlparse(callback_url.strip())
    if parsed.path != "/auth/callback":
        raise SIWCError("这不是授权回调地址，应以 /auth/callback 开头且带 code 参数")
    result = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    # 用回调里的 state 精确找那次授权的 verifier，避免点到旧标签页时用错密钥。
    pending = load_pending(state_dir, result.get("state", ""))
    if not pending:
        raise SIWCError(
            "这个回调地址对应的授权状态不在本机（可能是很久以前生成的，或本机已清理）。"
            "请重新运行 llm login 生成新地址，用新地址完成授权后再贴回来"
        )
    return _exchange_code(state_dir, result, pending)


def login(state_dir: Path, *, open_browser: bool = True,
          wait: bool = True, timeout: float = 300.0, ask=None) -> dict | None:
    """OAuth 动态注册 + PKCE + loopback 回调。

    wait=True（默认）：先在本进程启动 127.0.0.1 回调监听，再打开浏览器，
    授权完成后直接换 token。只占一个前台命令，不开后台任务。

    wait=False：只生成授权地址并落盘状态后立即返回 None。这个模式没有监听，
    浏览器跳回会显示「无法访问」，需要用 login_from_callback() 贴回地址。
    """
    with _credential_lock(state_dir):
        creds = load_creds(state_dir)
        host = _ensure_host_id(creds)
        issued = (creds.get("client_id") or "").strip()
        save_creds(state_dir, creds)
    client_id = issued or DYNAMIC_CLIENT
    verifier, challenge = _pkce()
    state = _b64url(secrets.token_bytes(24))
    nonce = _b64url(secrets.token_bytes(24))

    say = ask or (lambda text: print(text, file=sys.stderr, flush=True))
    if wait:
        # 官方要求先起 listener 再开浏览器；否则回调必然 ERR_CONNECTION_REFUSED。
        server = http.server.HTTPServer(("127.0.0.1", 0), _Callback)
        _Callback.result = {}
        port = server.server_address[1]
        redirect = f"http://127.0.0.1:{port}/auth/callback"
        server.timeout = timeout
        say(f"本地回调监听已启动：{redirect}")
    else:
        server = None
        redirect = "http://127.0.0.1:1455/auth/callback"

    # 授权状态先落盘：进程退出、端口没接住时，仍能用 --callback-url 补完。
    save_pending(state_dir, {
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
        "host": host,
        "redirect": redirect,
        "issued": issued,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })

    params = {
        "client_id": client_id,
        "ext_agent_host_id": host,
        "response_type": "code",
        "redirect_uri": redirect,
        "scope": SCOPES,
        "resource": RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
    }
    if not issued:
        params["agent_name_hint"] = AGENT_NAME
    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)

    if wait:
        say("浏览器里用 ChatGPT 账号授权；完成后会自动回到这个终端。")
    if open_browser:
        try:
            webbrowser.open(url)
        except OSError:
            pass
        say("如果浏览器没打开，复制下面这个地址：")
    else:
        say("复制下面这个地址到浏览器：")
    say(url)

    if not wait:
        say("这个模式没有本地监听，浏览器跳回会显示「无法访问」；这是正常的。")
        say("把地址栏那个完整地址复制回来，运行：")
        say("  python3 -m service llm login --callback-url '<地址>'")
        return None

    say("超时或没跳回时，也可以把浏览器地址栏的完整地址贴回来补完。")
    # 浏览器可能先请求 favicon 等非回调路径；只把 /auth/callback 算数。
    deadline = time.time() + timeout
    while not _Callback.result and time.time() < deadline:
        server.timeout = max(1.0, deadline - time.time())
        server.handle_request()
    server.server_close()
    result = _Callback.result
    if not result:
        raise SIWCError(
            "等待授权超时，没有收到回调。本次授权状态已保存在本机，"
            "若浏览器地址栏有 127.0.0.1.../auth/callback?code=... 的完整地址，"
            "运行 python3 -m service llm login --callback-url '<地址>' 补完"
        )
    return _exchange_code(state_dir, result, load_pending(state_dir, result.get("state", "")))


# ---------------------------------------------------------------- token


def access_token(state_dir: Path) -> str:
    """Read and refresh rotating credentials under the shared process lock."""
    with _credential_lock(state_dir):
        creds = load_creds(state_dir)
        token = (creds.get("access_token") or "").strip()
        expires = float(creds.get("expires_at") or 0)
        if token and expires - time.time() > 60:
            return token
        refresh = (creds.get("refresh_token") or "").strip()
        client = (creds.get("client_id") or "").strip()
        if not refresh or not client or client == DYNAMIC_CLIENT:
            raise SIWCError("没有可用的 ChatGPT 凭据，请重跑 llm login")
        try:
            fresh = _post_form(TOKEN_URL, {
                "grant_type": "refresh_token",
                "client_id": client,
                "refresh_token": refresh,
                "resource": RESOURCE,
            })
        except SIWCError as e:
            if e.code in RELOGIN_ERRORS:
                clear_creds(state_dir)
                raise SIWCError("ChatGPT 凭据已失效，请重跑 llm login", e.code) from None
            raise
        new_token = (fresh.get("access_token") or "").strip()
        if not new_token:
            raise SIWCError("刷新响应里没有 access_token")
        creds["access_token"] = new_token
        creds["refresh_token"] = fresh.get("refresh_token") or refresh
        if fresh.get("id_token"):
            creds["id_token"] = fresh["id_token"]
        creds["expires_at"] = time.time() + float(fresh.get("expires_in") or 3600)
        if fresh.get("scope"):
            creds["scopes"] = sorted(set(fresh["scope"].split()))
        save_creds(state_dir, creds)
        return new_token


# ---------------------------------------------------------------- 模型与推理


def list_models(state_dir: Path, token: str | None = None) -> list[tuple[str, str]]:
    tok = token or access_token(state_dir)
    obj = _json_request(
        MODELS_URL,
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
    )
    models = obj.get("models")
    if not isinstance(models, list):
        raise SIWCError("ChatGPT 返回的模型目录结构不符合预期")
    out = []
    for m in models:
        if not isinstance(m, dict) or m.get("visibility") != "list":
            continue
        slug, name = str(m.get("slug") or ""), str(m.get("display_name") or "")
        if slug and name:
            out.append((slug, name))
    return out


def chat(system: str, user: str, model: str, state_dir: Path,
         *, timeout: float = 180.0) -> str:
    """走官方 Responses 流式接口。成功必须读到 response.completed。"""
    tok = access_token(state_dir)
    if not model:
        try:
            available = list_models(state_dir, tok)
        except SIWCError:
            available = []
        hint = ("、".join(s for s, _ in available[:5]) or "用 llm models 查看") if available else "用 llm models 查看"
        raise SIWCError(f"chatgpt 模式需要指定账号可用模型（PIPE_LLM_MODEL），可选：{hint}")
    body = json.dumps({
        "model": model,
        "instructions": system,
        "input": [{"role": "user", "content": user}],
        "store": False,
        "stream": True,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        RESPONSES_URL, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        _raise_http_error(e)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SIWCError(f"无法连接 OpenAI：{type(e).__name__}") from None

    text: list[str] = []
    completed = False
    total = 0
    try:
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    raise SIWCError("响应流里有非法事件") from None
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type") or "")
                if kind == "response.output_text.delta":
                    delta = str(event.get("delta") or "")
                    total += len(delta)
                    if total > MAX_TEXT:
                        raise SIWCError("模型输出超过 16MB 上限")
                    text.append(delta)
                elif kind in ("response.failed", "error"):
                    detail = event.get("response") if kind == "response.failed" else event
                    code = _error_code(detail if isinstance(detail, dict) else {})
                    if code in USAGE_ERRORS:
                        raise SIWCError(
                            "ChatGPT 套餐额度或本应用限额已用尽，到 https://chatgpt.com/settings/usage 查看",
                            code,
                        )
                    raise SIWCError(f"OpenAI 推理失败：{code or '未知错误'}", code)
                elif kind == "response.incomplete":
                    raise SIWCError("OpenAI 提前停止了输出，本次作废")
                elif kind == "response.completed":
                    completed = True
                    break
    except (TimeoutError, OSError) as e:
        raise SIWCError(f"响应流中断：{type(e).__name__}") from None
    if not completed:
        raise SIWCError("响应流在完成前结束，本次作废")
    return "".join(text)
