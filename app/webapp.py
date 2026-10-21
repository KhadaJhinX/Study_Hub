"""KJ云学习 —— 内置 Web 服务与 JSON 接口。

基于标准库 ``http.server`` 自建路由，不依赖任何第三方框架。
所有业务接口挂在 ``/api`` 下，其余路径按静态资源处理。
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import core, mailer
from .store import Store, default_db_path, hash_password, verify_password

VERSION = "1.8.12"
SESSION_COOKIE = "sh_session"
SESSION_TTL = 30 * 24 * 3600  # 会话有效期：30 天

# 请求体上限：防止超大 JSON 直接占满内存（单位：字节）
MAX_BODY = 1_000_000
# 按来源 IP 的尝试频率限制：(次数, 时间窗口秒)
LOGIN_RATE = (10, 10 * 60)
REGISTER_RATE = (5, 60 * 60)
# 邮件验证码：同一 IP 每小时 10 封；同一邮箱 60 秒冷却
EMAIL_CODE_RATE = (10, 60 * 60)
EMAIL_CODE_COOLDOWN = 60
SETUP_RATE = (5, 60 * 60)


def log_path() -> str:
    """运行日志落盘位置：与数据库同目录，便于一起备份。"""
    return os.path.join(os.path.dirname(default_db_path()), "study_hub.log")


def log(message: str) -> None:
    """写运行日志：控制台可见时打印（容器里方便 docker logs），**同时始终落文件**。

    静默启动（pythonw，双击 start.bat）时没有窗口可看，而 Windows 传下来的
    stdout 句柄可能是"有效但无人接收"，光靠 sys.stdout 判断并不可靠 ——
    所以两种模式都写文件，避免出现「看不见也查不到」。
    """
    stamp = core.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    if sys.stdout is not None:
        with contextlib.suppress(Exception):
            print(line, flush=True)
    with contextlib.suppress(Exception):
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


# --------------------------------------------------------------------------- #
# 安全辅助：环境开关、请求体/日期/同步地址校验、并发锁
# --------------------------------------------------------------------------- #
class _RequestAborted(Exception):
    """请求已在 ``_read_json`` 里回复过 4xx，交给 ``_dispatch`` 静默结束。"""


def _env_flag(name: str) -> bool:
    """读取布尔环境变量：1/true/yes/on 视为开启。"""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _cookie_secure_suffix() -> str:
    """HTTPS 部署时通过 STUDY_HUB_COOKIE_SECURE=1 给 Cookie 加 Secure。"""
    return "; Secure" if _env_flag("STUDY_HUB_COOKIE_SECURE") else ""


def _valid_progress_day(value: str) -> str | None:
    """校验进度日期：必须是合法 YYYY-MM-DD，且年份在 2000–2100。"""
    try:
        parsed = date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not 2000 <= parsed.year <= 2100:
        return None
    return parsed.isoformat()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """同步请求禁止跟随重定向，避免被引导到其他地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, "同步请求不允许重定向", headers, fp
        )


_SYNC_OPENER = urllib.request.build_opener(_NoRedirectHandler)
# 保留模块级引用，便于测试替换
_ORIGINAL_OPENER = _SYNC_OPENER


def _validate_sync_url(base: str) -> str:
    """校验云端同步地址，返回去掉尾部斜杠的地址；不合法抛 ValueError。

    仅允许 http/https；解析 DNS 后拒绝 loopback/私网/链路本地/保留/组播/未指定
    地址，防止把服务端当成内网探测器或本地文件读取器（SSRF）。
    """
    base = str(base or "").strip()
    if not base:
        raise ValueError("请先填写云端地址")
    if len(base) > 2048:
        raise ValueError("云端地址过长")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("云端地址仅支持 http/https")
    if not parsed.hostname:
        raise ValueError("云端地址缺少主机名")
    if parsed.username or parsed.password:
        raise ValueError("云端地址不能包含账号或密码")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:  # 端口不是合法数字
        raise ValueError("云端地址端口不合法") from exc
    try:
        infos = socket.getaddrinfo(
            parsed.hostname, port, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        log(f"WARN 同步地址解析失败：{parsed.hostname!r}：{exc!r}")
        raise ValueError("无法解析云端地址") from exc
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            raise ValueError("云端地址解析结果不合法")
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise ValueError("云端地址不允许指向内网/本机/保留地址")
    return base.rstrip("/")


def _mutation(func):
    """给“读整份 plan → 改 → 覆盖保存”的处理器加服务器级串行锁。"""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        with self.server.mutation_lock:  # type: ignore[attr-defined]
            return func(self, *args, **kwargs)

    return wrapper


# --------------------------------------------------------------------------- #
# 密码与会话
# --------------------------------------------------------------------------- #


def make_token(user: dict, ttl: int = SESSION_TTL) -> str:
    """签发会话令牌：``用户ID.过期时间.随机数.HMAC``。

    签名密钥就是该账号的密码摘要 —— 所以改密码会自动让旧会话失效，
    也不需要再单独维护一个全局 secret。随机数让每次签发的令牌都不同，
    登出后同一秒内重新登录也不会复用已吊销的令牌。
    """
    expires = int(time.time()) + ttl
    nonce = secrets.token_hex(8)
    body = f"{user['id']}.{expires}.{nonce}"
    sig = hmac.new(
        user["password"].encode("utf-8"), body.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{body}.{sig}"


def token_digest(token: str) -> str:
    """令牌摘要：吊销表只存 sha256，库文件或备份外泄也拿不到可用令牌。"""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def read_token(store: Store, token: str) -> dict | None:
    """从令牌里解析出用户；无效 / 过期 / 被停用一律返回 None。

    兼容旧版 3 段令牌（``uid.expiry.sig``）与新版 4 段令牌
    （``uid.expiry.nonce.sig``），已登录用户升级后无需重新登录。
    """
    parts = str(token or "").split(".")
    if len(parts) == 4:
        uid_raw, expires_raw, nonce, sig = parts
        body = f"{uid_raw}.{expires_raw}.{nonce}"
    elif len(parts) == 3:
        uid_raw, expires_raw, sig = parts
        body = f"{uid_raw}.{expires_raw}"
    else:
        return None
    if not uid_raw.isdigit():
        return None
    try:
        if int(expires_raw) < time.time():
            return None
    except ValueError:
        return None
    user = store.get_user_auth(int(uid_raw))
    if not user or user.get("disabled"):
        return None
    expect = hmac.new(
        user["password"].encode("utf-8"), body.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return None
    return user


# --------------------------------------------------------------------------- #
# 云端同步：本实例通过 HTTP 和另一台实例（通常是云上那份）互换整份数据。
# 本地跑一份、云端跑一份，两边用同一套接口互相推拉，txt 不再是必需品。
# --------------------------------------------------------------------------- #
def cloud_login(base: str, username: str, password: str) -> str:
    """登录对端，返回会话 Cookie 值。"""
    payload = json.dumps({"username": username, "password": password}).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + "/api/auth/login", data=payload, method="POST"
    )
    request.add_header("Content-Type", "application/json")
    with _SYNC_OPENER.open(request, timeout=20) as response:
        cookie = response.headers.get("Set-Cookie") or ""
    for chunk in cookie.split(";"):
        name, _, value = chunk.strip().partition("=")
        if name == SESSION_COOKIE:
            return value
    return ""


def cloud_get(base: str, path: str, token: str = "") -> dict:
    """GET 对端接口并解析 JSON。"""
    request = urllib.request.Request(base.rstrip("/") + path, method="GET")
    if token:
        request.add_header("Cookie", f"{SESSION_COOKIE}={token}")
    with _SYNC_OPENER.open(request, timeout=30) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


def cloud_post(base: str, path: str, payload: dict, token: str = "") -> dict:
    """POST JSON 到对端接口。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(base.rstrip("/") + path, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Cookie", f"{SESSION_COOKIE}={token}")
    with _SYNC_OPENER.open(request, timeout=60) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class StudyHubServer(ThreadingHTTPServer):
    """带全局状态的 HTTP 服务。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        store: Store,
        web_root: str,
    ) -> None:
        super().__init__(address, handler)
        self.store = store
        self.web_root = web_root
        self.started_at = time.time()
        # 业务写操作串行锁：消除“读 plan → 改 → 整份覆盖”造成的并发丢更新
        self.mutation_lock = threading.RLock()
        # 按来源 IP 的尝试频率限制（内存滑动窗口）
        self._rate_lock = threading.Lock()
        self._rates: dict[tuple[str, str], list[float]] = {}
        # 已登出/吊销的令牌（内存；重启后失效，符合本次加固范围）
        self.revoked_tokens: dict[str, float] = {}
        self._revoked_lock = threading.Lock()

    def rate_allow(
        self, ip: str, action: str, limit: int, window: int
    ) -> tuple[bool, int]:
        """返回 (是否允许, 建议等待秒数)；滑动窗口按 IP+动作计数。"""
        now = time.monotonic()
        key = (ip, action)
        with self._rate_lock:
            bucket = [t for t in self._rates.get(key, ()) if now - t < window]
            if len(bucket) >= limit:
                retry = max(1, int(window - (now - bucket[0])) + 1)
                self._rates[key] = bucket
                return False, retry
            bucket.append(now)
            self._rates[key] = bucket
            # 防止长期运行后 key 无限增长：丢弃 1 小时以上无活动的桶
            # （所有限速窗口都不超过 3600 秒）
            if len(self._rates) > 5000:
                self._rates = {
                    k: v for k, v in self._rates.items() if v and now - v[-1] < 3600
                }
            return True, 0

    def revoke_token(self, token: str, expires: int) -> None:
        """把登出的令牌加入内存吊销表（按令牌字符串 + 过期时间）。"""
        now = time.time()
        with self._revoked_lock:
            self.revoked_tokens = {
                k: v for k, v in self.revoked_tokens.items() if v > now
            }
            if expires > now:
                self.revoked_tokens[token] = float(expires)
            if len(self.revoked_tokens) > 5000:
                for key in sorted(self.revoked_tokens, key=self.revoked_tokens.get)[
                    : len(self.revoked_tokens) - 5000
                ]:
                    self.revoked_tokens.pop(key, None)

    def token_revoked(self, token: str) -> bool:
        now = time.time()
        with self._revoked_lock:
            expires = self.revoked_tokens.get(token)
            if expires is None:
                return False
            if expires <= now:
                self.revoked_tokens.pop(token, None)
                return False
            return True


class Handler(BaseHTTPRequestHandler):
    """路由分发 + 静态资源服务。"""

    # 只暴露产品名：响应头不再泄露框架/应用版本与 Python 版本（P2 信息泄露）
    server_version = "KJYunXueXi"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # 连接读超时：防止慢速连接长期占用线程（slowloris）
    timeout = 30

    def version_string(self) -> str:
        """覆盖默认的 ``server_version + ' ' + sys_version``，去掉 Python 版本。"""
        return self.server_version

    # ---------------------------- 基础工具 ---------------------------- #
    @property
    def store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        return  # 交由 log() 统一输出，避免默认逐请求刷屏

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        jar: dict[str, str] = {}
        for chunk in raw.split(";"):
            if "=" in chunk:
                key, value = chunk.split("=", 1)
                jar[key.strip()] = value.strip()
        return jar

    def _read_json(self) -> dict:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return {}
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._reject_payload(HTTPStatus.BAD_REQUEST, "Content-Length 不合法")
        if length < 0:
            self._reject_payload(HTTPStatus.BAD_REQUEST, "Content-Length 不合法")
        if length == 0:
            return {}
        if length > MAX_BODY:
            self._reject_payload(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"请求体过大（上限 {MAX_BODY} 字节）",
            )
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _reject_payload(self, status: int, message: str) -> None:
        """拒绝请求体：回复 4xx、关闭连接并中止当前请求处理。"""
        self.close_connection = True
        self._json(
            {"ok": False, "error": message}, status, extra={"Connection": "close"}
        )
        raise _RequestAborted()

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None,
              cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        # 基础安全响应头（不加 CSP，避免影响现有前端与 Google Fonts）
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _not_modified(self, etag: str, cache: str) -> None:
        """静态资源命中 ETag：只回 304，不重传正文（手机端省流量）。"""
        self.send_response(HTTPStatus.NOT_MODIFIED)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _json(self, payload, status: int = HTTPStatus.OK, extra: dict | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _fail(self, status: int, message: str):
        self._json({"ok": False, "error": message}, status)

    def _redirect(self, location: str):
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _user(self) -> dict | None:
        """当前会话对应的账号；没有会话、已登出或失效返回 None。"""
        token = self._cookies().get(SESSION_COOKIE, "")
        if token and (
            # 内存表是快速路径；库表保证进程/容器重启后旧 Cookie 仍被拒绝
            self.server.token_revoked(token)  # type: ignore[attr-defined]
            or self.store.session_revoked(token_digest(token))
        ):
            return None
        return read_token(self.store, token)

    @property
    def uid(self) -> int:
        """当前账号 id；未登录时抛 401 由调用方兜住。"""
        user = self._user()
        if user is None:
            raise PermissionError("未登录或会话已过期")
        return int(user["id"])

    def _require_admin(self) -> dict | None:
        user = self._user()
        if user is None:
            self._fail(HTTPStatus.UNAUTHORIZED, "未登录或会话已过期")
            return None
        if user.get("role") != "admin":
            self._fail(HTTPStatus.FORBIDDEN, "需要管理员权限")
            return None
        return user

    # ---------------------------- 路由 ---------------------------- #
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:
        self._dispatch("GET")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path.startswith("/api/"):
                self._handle_api(method, path, query)
            elif method == "GET":
                self._serve_static(path)
            else:
                self._fail(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")
        except BrokenPipeError:
            pass
        except _RequestAborted:
            pass
        except Exception as exc:  # noqa: BLE001 - 兜底，避免单个请求拖垮服务
            log(f"ERROR {method} {path}: {exc!r}")
            try:
                # 不把异常原文回给客户端，避免泄露内部实现/路径
                self._fail(HTTPStatus.INTERNAL_SERVER_ERROR, "服务器内部错误")
            except Exception as nested:  # noqa: BLE001 - 连错误响应都发不出去
                log(f"ERROR 兜底响应失败：{nested!r}")

    # ---------------------------- API ---------------------------- #
    def _handle_api(self, method: str, path: str, query: dict) -> None:
        # 无需登录的开放接口
        if path == "/api/health" and method == "GET":
            self._json(
                {
                    "ok": True,
                    "version": VERSION,
                    "uptime": round(time.time() - self.server.started_at, 1),  # type: ignore[attr-defined]
                }
            )
            return
        if path == "/api/auth/status" and method == "GET":
            user = self._user()
            self._json(
                {
                    "needs_setup": self.store.user_count() == 0,
                    "authed": user is not None,
                    "user": (
                        {
                            "id": user["id"],
                            "username": user["username"],
                            "role": user["role"],
                            "email": user.get("email") or "",
                        }
                        if user
                        else None
                    ),
                    "mail": {
                        "smtp": mailer.is_configured(),
                        "reset": mailer.reset_enabled(),
                    },
                }
            )
            return
        if path == "/api/auth/setup" and method == "POST":
            self._setup()
            return
        if path == "/api/auth/register" and method == "POST":
            self._register()
            return
        if path == "/api/auth/login" and method == "POST":
            self._login()
            return
        if path == "/api/auth/email-code" and method == "POST":
            self._email_code()
            return
        if path == "/api/auth/forgot" and method == "POST":
            self._forgot_password()
            return
        if path == "/api/auth/bind-email" and method == "POST":
            self._bind_email()
            return
        if path == "/api/auth/mail-status" and method == "GET":
            self._json(
                {
                    "ok": True,
                    "smtp": mailer.is_configured(),
                    "register_verify": mailer.register_verify_enabled(),
                    "reset": mailer.reset_enabled(),
                }
            )
            return
        if path == "/api/auth/logout" and method == "POST":
            self._logout()
            return

        # 其余接口都要登录
        if self._user() is None:
            self._fail(HTTPStatus.UNAUTHORIZED, "未登录或会话已过期")
            return

        if path == "/api/auth/password" and method == "POST":
            self._change_password()
            return
        if path == "/api/admin/users" and method == "GET":
            self._admin_users()
            return
        if path == "/api/admin/user" and method == "POST":
            self._admin_user()
            return
        if path == "/api/state" and method == "GET":
            self._json(self._state(self.uid, self._ref(query)))
            return
        if path == "/api/plan" and method in ("PUT", "POST"):
            self._save_plan()
            return
        if path == "/api/progress" and method == "POST":
            self._update_progress()
            return
        if path == "/api/progress/parse" and method == "POST":
            self._parse_progress()
            return
        if path == "/api/progress/import" and method == "POST":
            self._import_progress()
            return
        if path == "/api/progress/text" and method == "GET":
            plan = self.store.get_plan(
                self.uid,
            )
            ref = self._ref(query)
            self._json({"ok": True, "text": core.build_progress_text(plan, ref)})
            return
        if path == "/api/series" and method == "GET":
            plan = self.store.get_plan(
                self.uid,
            )
            name = (query.get("task") or [""])[0]
            days = int((query.get("days") or ["60"])[0] or 60)
            task = plan.task(name)
            if task is None:
                self._fail(HTTPStatus.NOT_FOUND, "任务不存在")
                return
            self._json(
                {
                    "ok": True,
                    "task": name,
                    "days": days,
                    "points": core.build_series(
                        plan,
                        task,
                        self.store.history(self.uid, name, limit=days),
                        days,
                        self._ref(query),
                    ),
                }
            )
            return
        if path == "/api/rotation" and method == "POST":
            self._rotation()
            return
        if path == "/api/rotation/log" and method == "POST":
            self._rotation_log()
            return
        if path == "/api/week" and method == "GET":
            self._week(query)
            return
        if path == "/api/txt/list" and method == "GET":
            kind = (query.get("kind") or [None])[0]
            self._json({"ok": True, "items": self.store.list_txt(self.uid, kind)})
            return
        if path == "/api/txt/item" and method == "GET":
            txt_id = int((query.get("id") or ["0"])[0] or 0)
            item = self.store.get_txt(self.uid, txt_id)
            if item is None:
                self._fail(HTTPStatus.NOT_FOUND, "记录不存在")
            else:
                self._json({"ok": True, "item": item})
            return
        if path == "/api/txt/save" and method == "POST":
            self._save_txt()
            return
        if path == "/api/txt" and method == "DELETE":
            txt_id = int((query.get("id") or ["0"])[0] or 0)
            self.store.delete_txt(self.uid, txt_id)
            self._json({"ok": True})
            return
        if path == "/api/logs" and method == "GET":
            limit = int((query.get("limit") or ["200"])[0] or 200)
            self._json({"ok": True, "items": self.store.list_logs(self.uid, limit)})
            return
        if path == "/api/logs" and method == "DELETE":
            self.store.clear_logs(
                self.uid,
            )
            self._json({"ok": True})
            return
        if path == "/api/sync" and method == "GET":
            self._sync_view()
            return
        if path == "/api/sync" and method == "POST":
            self._sync_run()
            return
        if path == "/api/backup" and method == "GET":
            body = json.dumps(
                self.store.export_all(
                    self.uid,
                ),
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self._send(
                HTTPStatus.OK,
                body,
                "application/json; charset=utf-8",
                {
                    "Content-Disposition": (
                        'attachment; filename="study-hub-backup.json"'
                    )
                },
            )
            return
        if path == "/api/backup" and method == "POST":
            self._import_backup()
            return
        if path == "/api/slot-logs" and method == "DELETE":
            self.store.clear_slot_logs(self.uid)
            self._record("清空全部时间段记录", "warn")
            self._json({"ok": True})
            return
        if path == "/api/history" and method == "DELETE":
            self.store.clear_history(
                self.uid,
            )
            self._json({"ok": True})
            return

        self._fail(HTTPStatus.NOT_FOUND, f"未知接口：{path}")

    @staticmethod
    def _ref(query: dict) -> date:
        """参考日期：非法值回落今天，越界值钳制到 2000–2100（防御性）。"""
        raw = (query.get("date") or [""])[0]
        return core.clamp_day(core.parse_iso(raw))

    def _state(self, uid: int, ref: date) -> dict:
        plan = self.store.get_plan(
            self.uid,
        )
        return {
            "ok": True,
            "meta": {
                "version": VERSION,
                "today": core.today().isoformat(),
                "ref_date": ref.isoformat(),
                "updated_at": self.store.updated_at(
                    self.uid,
                ),
            },
            "plan": plan.to_dict(),
            "overview": core.overview(plan, ref),
            "history": self.store.all_history(
                self.uid,
            ),
            "progress_text": core.build_progress_text(plan, ref),
            "rotation": core.build_rotation(
                plan.rotation,
                ref,
                self.store.slot_logs(self.uid, ref.isoformat()),
                base=core.rotation_base(plan),
            ),
            "rotation_text": core.build_rotation_text(
                plan.rotation, ref, core.rotation_base(plan)
            ),
        }

    def _record(self, message: str, level: str = "info") -> None:
        """同时写标准输出与操作日志表。"""
        log(message)
        try:
            self.store.add_log(self.uid, message, level)
        except Exception as exc:  # noqa: BLE001 - 日志写失败不影响主流程
            log(f"WARN 写入操作日志失败：{exc!r}")

    # ---------------------------- API 实现 ---------------------------- #
    # ---------------------------- 账号 ---------------------------- #
    def _check_rate(self, action: str, spec: tuple[int, int]) -> bool:
        """按来源 IP 做滑动窗口限速；超限回复 429 并返回 False。"""
        allowed, retry = self.server.rate_allow(  # type: ignore[attr-defined]
            self.client_address[0], action, spec[0], spec[1]
        )
        if allowed:
            return True
        self._json(
            {"ok": False, "error": "尝试过于频繁，请稍后再试"},
            HTTPStatus.TOO_MANY_REQUESTS,
            extra={"Retry-After": str(retry)},
        )
        return False

    def _login_user(self, user: dict, note: str = "登录成功") -> None:
        self.store.mark_login(int(user["id"]))
        token = make_token(user)
        self.store.add_log(int(user["id"]), note)
        self._json(
            {
                "ok": True,
                "user": {
                    "id": user["id"],
                    "username": user["username"],
                    "role": user["role"],
                },
            },
            extra={
                "Set-Cookie": (
                    f"{SESSION_COOKIE}={token}; Path=/; Max-Age={SESSION_TTL}; "
                    f"HttpOnly; SameSite=Lax{_cookie_secure_suffix()}"
                )
            },
        )

    def _setup(self) -> None:
        """第一个账号：自动成为管理员，并接管旧版遗留的数据。

        可选加固：设置环境变量 ``STUDY_HUB_SETUP_TOKEN`` 后，首次初始化
        必须携带同一个 token，防止站点刚上线就被陌生人抢注管理员。
        """
        if not self._check_rate("setup", SETUP_RATE):
            return
        if self.store.user_count() > 0:
            self._fail(HTTPStatus.BAD_REQUEST, "已经初始化过了，请直接登录")
            return
        body = self._read_json()
        expected = (os.environ.get("STUDY_HUB_SETUP_TOKEN") or "").strip()
        if expected:
            provided = str(body.get("token", "")).strip()
            if not hmac.compare_digest(provided, expected):
                self._fail(HTTPStatus.FORBIDDEN, "初始化口令不正确")
                return
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        if len(username) < 2 or len(password) < 6:
            self._fail(HTTPStatus.BAD_REQUEST, "用户名至少 2 位、密码至少 6 位")
            return
        user = self.store.create_user(username, password, "admin")
        if user is None:
            self._fail(HTTPStatus.BAD_REQUEST, "用户名已存在")
            return
        log(f"首个账号已创建：{username}（管理员）")
        self._login_user(
            self.store.get_user_auth(int(user["id"])) or user, "创建管理员账号"
        )

    def _register(self) -> None:
        """注册默认关闭；仅在 STUDY_HUB_ALLOW_REGISTER=1 时开放。

        若开启 ``STUDY_HUB_EMAIL_VERIFY=1``，还必须带邮箱与有效验证码。
        """
        if not self._check_rate("register", REGISTER_RATE):
            return
        if not _env_flag("STUDY_HUB_ALLOW_REGISTER"):
            self._fail(HTTPStatus.FORBIDDEN, "注册已关闭，请联系管理员创建账号")
            return
        # 站点尚未初始化时，只允许通过「首次初始化」创建管理员，
        # 避免公开注册的第一个陌生人直接拿到管理员权限。
        if self.store.user_count() == 0:
            self._fail(
                HTTPStatus.FORBIDDEN,
                "站点尚未初始化，请先由站点所有者完成首次初始化",
            )
            return
        body = self._read_json()
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        email = str(body.get("email", "")).strip().lower()
        code = str(body.get("code", "")).strip()
        if len(username) < 2 or len(password) < 6:
            self._fail(HTTPStatus.BAD_REQUEST, "用户名至少 2 位、密码至少 6 位")
            return
        verify = mailer.register_verify_enabled()
        if verify:
            if not self._valid_email(email):
                self._fail(HTTPStatus.BAD_REQUEST, "请填写正确的邮箱地址")
                return
            if self.store.email_taken(email):
                self._fail(HTTPStatus.BAD_REQUEST, "该邮箱已被注册")
                return
            ok, error = self.store.verify_email_code("register", email, code)
            if not ok:
                self._fail(HTTPStatus.BAD_REQUEST, error)
                return
        elif email and self._valid_email(email) and self.store.email_taken(email):
            self._fail(HTTPStatus.BAD_REQUEST, "该邮箱已被注册")
            return
        user = self.store.create_user(username, password, "user")
        if user is None:
            self._fail(HTTPStatus.BAD_REQUEST, "该用户名已被占用")
            return
        if email and self._valid_email(email):
            self.store.set_user_email(int(user["id"]), email)
        auth = self.store.get_user_auth(int(user["id"]))
        self.store.add_log(int(user["id"]), "注册新账号")
        self._login_user(auth or user, "注册并登录")

    def _login(self) -> None:
        if not self._check_rate("login", LOGIN_RATE):
            return
        body = self._read_json()
        account = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        # 账号可用用户名，也可用绑定邮箱（与 8004/8005 保持一致）
        user = self.store.get_user_by_name(account)
        if user is None and "@" in account:
            user = self.store.get_user_by_email(account)
        if user is None or not verify_password(password, user["password"]):
            log(f"WARN 登录失败：{account or '(空用户名)'}")
            self._fail(HTTPStatus.UNAUTHORIZED, "用户名 / 邮箱或密码不正确")
            return
        if user.get("disabled"):
            self._fail(HTTPStatus.FORBIDDEN, "该账号已被管理员停用")
            return
        self._login_user(user)

    # ---------------------- 邮箱验证码 / 找回密码 ---------------------- #
    @staticmethod
    def _valid_email(value: str) -> bool:
        text = str(value or "").strip()
        if not text or len(text) > 128 or text.count("@") != 1:
            return False
        name, domain = text.split("@")
        return bool(name) and "." in domain and not domain.startswith(".") \
            and not domain.endswith(".") and " " not in text

    def _send_code(self, purpose: str, email: str) -> tuple[bool, str]:
        if not mailer.is_configured():
            return False, "站点尚未配置邮件服务，请联系管理员"
        if self.store.recent_email_code_age(purpose, email) < EMAIL_CODE_COOLDOWN:
            return False, f"验证码已发送，请 {EMAIL_CODE_COOLDOWN} 秒后再试"
        code = "%06d" % secrets.randbelow(1000000)
        if not self.store.issue_email_code(purpose, email, code, 600, self._client_ip()):
            return False, "验证码登记失败，请稍后重试"
        subject, text, html = mailer.code_mail(code, purpose, 10)
        ok, error = mailer.send(email, subject, text, html)
        if not ok:
            log(f"WARN 邮件发送失败 purpose={purpose} to={email}: {error}")
        return ok, error

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0])
        except (IndexError, AttributeError):
            return ""

    def _email_code(self) -> None:
        """POST /api/auth/email-code {purpose, email}"""
        if not self._check_rate("email_code", EMAIL_CODE_RATE):
            return
        body = self._read_json()
        purpose = str(body.get("purpose", "register")).strip().lower()
        email = str(body.get("email", "")).strip().lower()
        if purpose not in ("register", "reset", "bind"):
            self._fail(HTTPStatus.BAD_REQUEST, "未知的验证用途")
            return
        if not self._valid_email(email):
            self._fail(HTTPStatus.BAD_REQUEST, "邮箱格式不正确")
            return
        if purpose == "register":
            if not _env_flag("STUDY_HUB_ALLOW_REGISTER"):
                self._fail(HTTPStatus.FORBIDDEN, "注册已关闭")
                return
            if not mailer.register_verify_enabled():
                self._fail(HTTPStatus.BAD_REQUEST, "注册暂不需要邮箱验证")
                return
            if self.store.email_taken(email):
                self._fail(HTTPStatus.CONFLICT, "该邮箱已被注册")
                return
        elif purpose == "reset":
            if not mailer.reset_enabled():
                self._fail(HTTPStatus.FORBIDDEN, "邮箱找回密码暂未开放")
                return
            # 不暴露邮箱是否存在：一律返回已发送
            if self.store.get_user_by_email(email) is None:
                self._json({"ok": True, "message": "如果该邮箱已注册，验证码已发送"})
                return
        else:  # bind
            user = self._user()
            if user is None:
                self._fail(HTTPStatus.UNAUTHORIZED, "请先登录")
                return
            if not mailer.is_configured():
                self._fail(HTTPStatus.BAD_REQUEST, "站点尚未配置邮件服务")
                return
            if self.store.email_taken(email, int(user["id"])):
                self._fail(HTTPStatus.CONFLICT, "该邮箱已被其他账号绑定")
                return
        ok, error = self._send_code(purpose, email)
        if not ok:
            self._fail(
                HTTPStatus.TOO_MANY_REQUESTS if "秒后" in error else HTTPStatus.BAD_GATEWAY,
                error,
            )
            return
        self._json({"ok": True, "message": "验证码已发送，请查收邮件（含垃圾箱）"})

    def _bind_email(self) -> None:
        """POST /api/auth/bind-email {email, code} —— 登录后绑定/更换邮箱。"""
        if not self._check_rate("bind_email", LOGIN_RATE):
            return
        user = self._user()
        if user is None:
            self._fail(HTTPStatus.UNAUTHORIZED, "请先登录")
            return
        if not mailer.is_configured():
            self._fail(HTTPStatus.BAD_REQUEST, "站点尚未配置邮件服务")
            return
        body = self._read_json()
        email = str(body.get("email", "")).strip().lower()
        code = str(body.get("code", "")).strip()
        if not self._valid_email(email):
            self._fail(HTTPStatus.BAD_REQUEST, "邮箱格式不正确")
            return
        if self.store.email_taken(email, int(user["id"])):
            self._fail(HTTPStatus.BAD_REQUEST, "该邮箱已被其他账号绑定")
            return
        ok, error = self.store.verify_email_code("bind", email, code)
        if not ok:
            self._fail(HTTPStatus.BAD_REQUEST, error)
            return
        self.store.set_user_email(int(user["id"]), email)
        self.store.add_log(int(user["id"]), "绑定了邮箱 %s" % email)
        self._json({"ok": True, "message": "邮箱已绑定，可用于找回密码", "email": email})

    def _forgot_password(self) -> None:
        """POST /api/auth/forgot {email, code, password}"""
        if not self._check_rate("forgot", LOGIN_RATE):
            return
        if not mailer.reset_enabled():
            self._fail(HTTPStatus.FORBIDDEN, "邮箱找回密码暂未开放")
            return
        body = self._read_json()
        email = str(body.get("email", "")).strip().lower()
        code = str(body.get("code", "")).strip()
        password = str(body.get("password", ""))
        if not self._valid_email(email):
            self._fail(HTTPStatus.BAD_REQUEST, "邮箱格式不正确")
            return
        if len(password) < 6:
            self._fail(HTTPStatus.BAD_REQUEST, "新密码至少 6 位")
            return
        user = self.store.get_user_by_email(email)
        if user is None:
            self._fail(HTTPStatus.BAD_REQUEST, "邮箱或验证码不正确")
            return
        if user.get("disabled"):
            self._fail(HTTPStatus.FORBIDDEN, "该账号已被管理员停用")
            return
        ok, error = self.store.verify_email_code("reset", email, code)
        if not ok:
            self._fail(HTTPStatus.BAD_REQUEST, error)
            return
        with self.store._lock:  # noqa: SLF001 - 同模块内复用连接
            self.store._conn.execute(
                "UPDATE users SET password = ? WHERE id = ?",
                (hash_password(password), int(user["id"])),
            )
            self.store._conn.commit()
        self.store.add_log(int(user["id"]), "通过邮箱验证重置了密码", "warn")
        log(f"INFO 用户 {user['username']} 通过邮箱重置密码")
        self._json({"ok": True, "message": "密码已重置，请用新密码登录"})

    def _logout(self) -> None:
        # 让当前令牌立即失效（内存吊销表；重启后清空，符合本次加固范围）
        token = self._cookies().get(SESSION_COOKIE, "")
        if token and read_token(self.store, token) is not None:
            try:
                expires = int(token.split(".")[1])
            except (IndexError, ValueError):
                expires = int(time.time()) + SESSION_TTL
            self.server.revoke_token(token, expires)  # type: ignore[attr-defined]
            # 持久化吊销：容器重启后旧 Cookie 不会“复活”
            self.store.revoke_session(token_digest(token), expires)
        self._json(
            {"ok": True},
            extra={
                "Set-Cookie": (
                    f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                    f"{_cookie_secure_suffix()}"
                )
            },
        )

    def _change_password(self) -> None:
        body = self._read_json()
        old = str(body.get("old", ""))
        new = str(body.get("new", ""))
        # ⚠️ 会话令牌是用密码摘要签名的，改完密码旧令牌立即失效，
        #    所以这里先把 uid 固定下来，后续都用它。
        uid = self.uid
        me = self.store.get_user_auth(uid)
        if me is None:
            self._fail(HTTPStatus.UNAUTHORIZED, "登录状态已失效")
            return
        if not verify_password(old, me["password"]):
            self._fail(HTTPStatus.FORBIDDEN, "原密码不正确")
            return
        if len(new) < 6:
            self._fail(HTTPStatus.BAD_REQUEST, "新密码至少 6 位")
            return
        self.store.update_user(uid, password=new)
        self.store.add_log(uid, "已修改密码")
        user = self.store.get_user_auth(uid)
        self._login_user(user or me, "修改密码后重新签发会话")

    # ---------------------------- 管理员 ---------------------------- #
    def _admin_users(self) -> None:
        if self._require_admin() is None:
            return
        self._json({"ok": True, "items": self.store.list_users()})

    def _admin_user(self) -> None:
        me = self._require_admin()
        if me is None:
            return
        body = self._read_json()
        action = str(body.get("action", ""))
        if action == "create":
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            role = "admin" if body.get("role") == "admin" else "user"
            if len(username) < 2 or len(password) < 6:
                self._fail(HTTPStatus.BAD_REQUEST, "用户名至少 2 位、密码至少 6 位")
                return
            user = self.store.create_user(username, password, role)
            if user is None:
                self._fail(HTTPStatus.BAD_REQUEST, "该用户名已被占用")
                return
            self.store.add_log(int(user["id"]), f"由管理员 {me['username']} 创建")
            self._record(f"新建账号 {username}（{role}）")
            self._json({"ok": True, "items": self.store.list_users()})
            return

        try:
            target = int(body.get("id", 0))
        except (TypeError, ValueError):
            self._fail(HTTPStatus.BAD_REQUEST, "账号 id 不合法")
            return
        if target == me["id"] and action in ("delete", "disable", "role"):
            self._fail(HTTPStatus.BAD_REQUEST, "不能对自己执行该操作")
            return

        if action == "delete":
            if not self.store.delete_user(target):
                self._fail(HTTPStatus.BAD_REQUEST, "删除失败（可能是最后一个管理员）")
                return
            self._record(f"删除账号 #{target} 及其全部数据", "warn")
        elif action == "reset":
            password = str(body.get("password", ""))
            if len(password) < 6:
                self._fail(HTTPStatus.BAD_REQUEST, "新密码至少 6 位")
                return
            self.store.update_user(target, password=password)
            self._record(f"重置账号 #{target} 的密码")
        elif action == "role":
            role = "admin" if body.get("role") == "admin" else "user"
            target_user = self.store.get_user(target) or {}
            if (
                role != "admin"
                and target_user.get("role") == "admin"
                and self.store.admin_count() <= 1
            ):
                self._fail(HTTPStatus.BAD_REQUEST, "不能降级最后一个管理员")
                return
            self.store.update_user(target, role=role)
            self._record(f"账号 #{target} 角色改为 {role}")
        elif action == "email":
            email = str(body.get("email", "")).strip().lower()
            if email and not self._valid_email(email):
                self._fail(HTTPStatus.BAD_REQUEST, "邮箱格式不正确")
                return
            if email and self.store.email_taken(email, target):
                self._fail(HTTPStatus.BAD_REQUEST, "该邮箱已被其他账号绑定")
                return
            self.store.update_user(target, email=email)
            self._record(f"账号 #{target} 的邮箱改为 {email or '（已解绑）'}")
        elif action in ("disable", "enable"):
            target_user = self.store.get_user(target) or {}
            if (
                action == "disable"
                and target_user.get("role") == "admin"
                and self.store.admin_count() <= 1
            ):
                self._fail(HTTPStatus.BAD_REQUEST, "不能停用最后一个管理员")
                return
            self.store.update_user(target, disabled=action == "disable")
            self._record(
                f"账号 #{target} " + ("已停用" if action == "disable" else "已启用"),
                "warn" if action == "disable" else "info",
            )
        else:
            self._fail(HTTPStatus.BAD_REQUEST, "未知操作")
            return
        self._json({"ok": True, "items": self.store.list_users()})

    @_mutation
    def _save_plan(self) -> None:
        body = self._read_json()
        plan = core.StudyPlan.from_dict(body.get("plan", body))
        # 日期范围钳制：拒绝 0001→9999 之类会让单次请求放大成 CPU 炸弹的输入
        for task in plan.tasks:
            problem = core.check_task_dates(task.start, task.end)
            if problem:
                self._fail(
                    HTTPStatus.BAD_REQUEST,
                    f"任务「{task.name}」{problem}",
                )
                return
        self.store.save_plan(self.uid, plan)
        for task in plan.tasks:
            self.store.record_progress(self.uid, task.name, task.current)
        self._record(f"已保存计划：{len(plan.tasks)} 个任务")
        self._json(self._state(self.uid, core.today()))

    @_mutation
    def _update_progress(self) -> None:
        body = self._read_json()
        plan = self.store.get_plan(
            self.uid,
        )
        day = _valid_progress_day(
            str(body.get("date") or core.today().isoformat())
        )
        if day is None:
            self._fail(
                HTTPStatus.BAD_REQUEST,
                "日期格式不正确（应为 YYYY-MM-DD，年份 2000–2100）",
            )
            return
        items = body.get("items")
        if not isinstance(items, dict):
            items = {str(body.get("task", "")): body.get("current", 0)}
        changed = []
        for name, value in items.items():
            task = plan.task(name)
            if task is None:
                continue
            task.current = max(0, min(core._to_int(value), task.total))
            self.store.record_progress(self.uid, task.name, task.current, day)
            changed.append({"task": task.name, "current": task.current})
        self.store.save_plan(self.uid, plan)
        summary = "、".join(f"{c['task']}={c['current']}" for c in changed)
        self._record(f"更新进度：{summary}")
        self._json(
            {
                "ok": True,
                "changed": changed,
                "state": self._state(self.uid, core.today()),
            }
        )

    def _parse_progress(self) -> None:
        body = self._read_json()
        plan = self.store.get_plan(
            self.uid,
        )
        result = core.parse_progress_text(str(body.get("text", "")), plan)
        self._json({"ok": True, **result})

    @_mutation
    def _import_progress(self) -> None:
        body = self._read_json()
        plan = self.store.get_plan(
            self.uid,
        )
        text = str(body.get("text", ""))
        result = core.parse_progress_text(text, plan)
        applied = []
        noted = []
        if body.get("apply", True):
            for name, value in result["progress"].items():
                task = plan.task(name)
                if task is not None:
                    task.current = value
                    self.store.record_progress(self.uid, task.name, value)
                    applied.append({"task": name, "current": value})
            # 备注行一并接管，避免下次生成时丢掉
            for name, note in (result.get("notes") or {}).items():
                task = plan.task(name)
                if task is not None and note and task.note != note:
                    task.note = note
                    noted.append(name)
            self.store.save_plan(self.uid, plan)
            if body.get("keep_snapshot", True):
                self.store.save_txt(
                    self.uid,
                    "progress",
                    f"导入 {core.now().strftime('%Y-%m-%d %H:%M')}",
                    text,
                )
            detail = f"{len(applied)} 个任务"
            if noted:
                detail += f"、{len(noted)} 条备注"
            self._record(f"导入进度：{detail}")
        self._json(
            {
                "ok": True,
                "matched": result["matched"],
                "missing": result["missing"],
                "notes": result.get("notes", {}),
                "applied": applied,
                "state": self._state(self.uid, core.today()),
            }
        )

    def _rotation(self) -> None:
        body = self._read_json()
        plan = self.store.get_plan(
            self.uid,
        )
        day = core.clamp_day(core.parse_iso(str(body.get("date", ""))))
        base = core.rotation_base(plan)
        data = core.build_rotation(
            plan.rotation,
            day,
            self.store.slot_logs(self.uid, day.isoformat()),
            base=base,
        )
        data["text"] = core.build_rotation_text(plan.rotation, day, base)
        which = body.get("save")
        if which:
            text = str(body.get("text") or data["text"])
            self.store.save_txt(self.uid, str(which), f"轮转 {day.isoformat()}", text)
            self._record(f"生成轮转课表 {day.isoformat()}（已存快照）")
        self._json({"ok": True, "rotation": data})

    def _rotation_log(self) -> None:
        """记录某个时间段完成了什么；有内容即视为完成。"""
        body = self._read_json()
        plan = self.store.get_plan(
            self.uid,
        )
        day = core.clamp_day(core.parse_iso(str(body.get("date", ""))))
        try:
            lesson = int(body.get("lesson", 0))
            slot = int(body.get("slot", 0))
        except (TypeError, ValueError):
            self._fail(HTTPStatus.BAD_REQUEST, "课次或时段序号不合法")
            return
        note = str(body.get("note", "") or "")
        record = self.store.save_slot(self.uid, day.isoformat(), lesson, slot, note)
        self._json(
            {
                "ok": True,
                "record": record,
                "rotation": core.build_rotation(
                    plan.rotation,
                    day,
                    self.store.slot_logs(self.uid, day.isoformat()),
                    base=core.rotation_base(plan),
                ),
            }
        )

    def _week(self, query: dict) -> None:
        """整周课表 + 图表数据。

        返回被查那一周的 7 天（含每天每节课每个时间段的科目与完成情况），
        外加三组图表数据：近 14 天完成趋势、近 12 周热力图、本周科目分布。
        """
        plan = self.store.get_plan(
            self.uid,
        )
        anchor = core.clamp_day(core.parse_iso((query.get("start") or [""])[0]))
        start = anchor - timedelta(days=anchor.weekday())  # 归一到周一
        today = core.today()
        stats = self.store.slot_stats(
            self.uid,
        )

        def done_of(day: date) -> int:
            return int((stats.get(day.isoformat()) or {}).get("done", 0))

        week_base = core.rotation_base(plan)
        days: list[dict] = []
        sum_slots = sum_done = 0
        subjects: dict[str, dict] = {}
        for step in range(7):
            day = start + timedelta(days=step)
            rot = core.build_rotation(
                plan.rotation,
                day,
                self.store.slot_logs(self.uid, day.isoformat()),
                base=week_base,
            )
            sum_slots += rot["total_slots"]
            sum_done += rot["done_slots"]
            for lesson in rot["lessons"]:
                for slot in lesson["slots"]:
                    name = slot["subject"]
                    if not name:
                        continue
                    entry = subjects.setdefault(
                        name, {"name": name, "count": 0, "done": 0}
                    )
                    entry["count"] += 1
                    entry["done"] += 1 if slot["done"] else 0
            days.append(
                {
                    "date": day.isoformat(),
                    "weekday": core.WEEKDAYS[day.weekday()],
                    "md": f"{day.month}/{day.day}",
                    "is_weekend": day.weekday() >= 5,
                    "is_today": day == today,
                    "slots_total": rot["total_slots"],
                    "slots_done": rot["done_slots"],
                    "lessons": rot["lessons"],
                }
            )

        trend = []
        for step in range(13, -1, -1):
            day = today - timedelta(days=step)
            trend.append(
                {
                    "day": day.isoformat(),
                    "md": f"{day.month}/{day.day}",
                    "done": done_of(day),
                    "total": core.build_rotation(plan.rotation, day, base=week_base)[
                        "total_slots"
                    ],
                }
            )

        heat_start = today - timedelta(days=today.weekday() + 7 * 11)
        heatmap = []
        for step in range(7 * 12):
            day = heat_start + timedelta(days=step)
            heatmap.append(
                {
                    "day": day.isoformat(),
                    "done": done_of(day),
                    "total": core.build_rotation(plan.rotation, day, base=week_base)[
                        "total_slots"
                    ],
                }
            )

        self._json(
            {
                "ok": True,
                "start": start.isoformat(),
                "end": (start + timedelta(days=6)).isoformat(),
                "today": today.isoformat(),
                "days": days,
                "totals": {"slots": sum_slots, "done": sum_done},
                "subjects": sorted(
                    subjects.values(), key=lambda item: (-item["count"], item["name"])
                ),
                "trend": trend,
                "heatmap": heatmap,
            }
        )

    def _save_txt(self) -> None:
        body = self._read_json()
        kind = str(body.get("kind", "progress"))
        name = str(body.get("name") or core.now().strftime("%Y-%m-%d %H:%M"))
        content = str(body.get("content", ""))
        txt_id = self.store.save_txt(self.uid, kind, name, content)
        self._record(f"保存文本快照：{name}（{kind}）")
        self._json({"ok": True, "id": txt_id})

    # ---------------------------- 云端同步 ---------------------------- #
    def _sync_view(self) -> None:
        """同步配置，加上本端与对端的数据更新时间，供界面判断该推还是该拉。"""
        cfg = self.store.get_sync_config(
            self.uid,
        )
        info = {
            "base_url": cfg["base_url"],
            "username": cfg["username"],
            "has_password": bool(cfg["password"]),
            "local_updated_at": self.store.updated_at(
                self.uid,
            ),
            "cloud_updated_at": "",
            "cloud_ok": False,
            "cloud_error": "",
        }
        if cfg["base_url"]:
            try:
                safe_base = _validate_sync_url(cfg["base_url"])
                token = (
                    cloud_login(safe_base, cfg["username"], cfg["password"])
                    if cfg["password"]
                    else ""
                )
                remote = cloud_get(safe_base, "/api/state", token)
                info["cloud_updated_at"] = remote.get("meta", {}).get("updated_at", "")
                info["cloud_ok"] = True
            except ValueError as exc:
                info["cloud_error"] = f"同步地址不合法：{exc}"
            except Exception as exc:  # noqa: BLE001 - 探测失败只影响提示
                info["cloud_error"] = f"{type(exc).__name__}: {exc}"
        self._json({"ok": True, **info})

    @_mutation
    def _sync_run(self) -> None:
        """执行一次同步：pull = 云端覆盖本地；push = 本地覆盖云端。"""
        body = self._read_json()
        requested = str(body.get("base_url") or "").strip()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        direction = "push" if body.get("direction") == "push" else "pull"
        saved = self.store.get_sync_config(
            self.uid,
        )
        if requested:
            # 密码留空表示沿用已保存的那份
            username = username or saved["username"]
            password = password or saved["password"]
            try:
                base = _validate_sync_url(requested)
            except ValueError as exc:
                self._fail(HTTPStatus.BAD_REQUEST, f"同步地址不合法：{exc}")
                return
            self.store.set_sync_config(self.uid, base, username, password)
        else:
            base = saved["base_url"]
            username, password = saved["username"], saved["password"]
            if not base:
                self._fail(HTTPStatus.BAD_REQUEST, "请先填写云端地址")
                return
            try:
                base = _validate_sync_url(base)
            except ValueError as exc:
                self._fail(HTTPStatus.BAD_REQUEST, f"已保存的同步地址不合法：{exc}")
                return
        try:
            token = cloud_login(base, username, password) if password else ""
            if direction == "push":
                cloud_post(
                    base,
                    "/api/backup",
                    {
                        "backup": self.store.export_all(
                            self.uid,
                        ),
                        "replace": True,
                    },
                    token,
                )
                self._record(f"已推送数据到云端（{base}）")
            else:
                remote = cloud_get(base, "/api/backup", token)
                self.store.import_all(self.uid, remote, replace_history=True)
                self._record(f"已从云端拉取数据（{base}）")
        except urllib.error.HTTPError as exc:
            log(f"ERROR 同步失败（HTTP {exc.code}）：{exc!r}")
            if exc.code in (401, 403):
                self._fail(
                    HTTPStatus.BAD_GATEWAY,
                    f"云端登录失败（HTTP {exc.code}），请检查账号与密码",
                )
            else:
                self._fail(
                    HTTPStatus.BAD_GATEWAY, f"云端返回 HTTP {exc.code}，请检查地址"
                )
            return
        except urllib.error.URLError as exc:
            log(f"ERROR 同步连接失败：{exc!r}")
            self._fail(HTTPStatus.BAD_GATEWAY, "无法连接云端，请检查地址与网络")
            return
        except Exception as exc:  # noqa: BLE001 - 网络/数据问题统一提示
            log(f"ERROR 同步失败：{exc!r}")
            self._fail(HTTPStatus.BAD_GATEWAY, "同步失败，请稍后重试")
            return
        self._json(
            {
                "ok": True,
                "direction": direction,
                "state": self._state(self.uid, core.today()),
            }
        )

    @_mutation
    def _import_backup(self) -> None:
        body = self._read_json()
        payload = body.get("backup", body)
        if not isinstance(payload, dict):
            self._fail(HTTPStatus.BAD_REQUEST, "备份内容格式不正确")
            return
        self.store.import_all(
            self.uid, payload, replace_history=bool(body.get("replace"))
        )
        self._record("已导入备份")
        self._json(self._state(self.uid, core.today()))

    # ---------------------------- 静态资源 ---------------------------- #
    def _serve_static(self, path: str) -> None:
        web_root = self.server.web_root  # type: ignore[attr-defined]
        rel = unquote(path).lstrip("/") or "index.html"
        target = os.path.normpath(os.path.join(web_root, rel))
        if not target.startswith(os.path.abspath(web_root)):
            self._fail(HTTPStatus.FORBIDDEN, "非法路径")
            return
        if os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not os.path.isfile(target):
            # 前端为单页应用，未命中的路径统一回落到 index.html
            if "." not in os.path.basename(rel):
                self._serve_static("/index.html")
                return
            self._fail(HTTPStatus.NOT_FOUND, "资源不存在")
            return
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        if target.lower().endswith(".ico"):
            # .ico 在部分系统 /etc/mime.types 里缺失或映射不一致，显式固定
            ctype = "image/x-icon"
        if ctype.startswith("text/") or ctype in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            ctype += "; charset=utf-8"
        # 入口 HTML 必须每次校验（发布后立刻生效）；其余静态资源用 ETag 协商缓存，
        # 未变更时只回 304，手机端不必重复下载 70KB+ 的 JS/CSS。
        is_entry = os.path.basename(target).lower() in ("index.html",)
        if is_entry:
            cache = "no-store"
            etag = ""
        else:
            stat = os.stat(target)
            etag = 'W/"%x-%x"' % (int(stat.st_mtime), stat.st_size)
            cache = "public, max-age=0, must-revalidate"
            if etag and self.headers.get("If-None-Match") == etag:
                self._not_modified(etag, cache)
                return
        with open(target, "rb") as handle:
            body = handle.read()
        extra = {"ETag": etag} if etag else None
        self._send(HTTPStatus.OK, body, ctype, extra=extra, cache=cache)
