"""KJ云学习 —— sqlite 持久化层。

**所有业务数据都按用户隔离**：配置、进度、时间段记录、快照、日志都带 ``user_id``，
每个账号只看到自己的东西。旧版（单密码、无用户概念）的库会在启动时自动升级，
原有数据先挂到 ``user_id = 0``，等第一个账号创建后由它接管。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time

from .core import StudyPlan, default_plan, now, today

# 单一配置键：整份计划以 JSON 形式存一行，读写都走原子覆盖。
PLAN_KEY = "plan"
# 数据最后更新时间；同步时用来判断哪边更新
UPDATED_KEY = "updated_at"
# 云端同步配置（只存在本地，不会随备份导出）
SYNC_KEY = "sync_config"

# 首个账号创建时，把旧数据从 user_id = 0 迁移过来
ORPHAN_ID = 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT NOT NULL UNIQUE,
    password   TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'user',
    disabled   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login TEXT NOT NULL DEFAULT '',
    email      TEXT NOT NULL DEFAULT ''
);
-- 邮箱验证码 / 找回密码：只存验证码的 sha256，一次性使用
CREATE TABLE IF NOT EXISTS email_codes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose    TEXT NOT NULL,
    target     TEXT NOT NULL,
    code_hash  TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0,
    attempts   INTEGER NOT NULL DEFAULT 0,
    ip         TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_codes_lookup
    ON email_codes(purpose, target, created_at DESC);
CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS progress_log (
    user_id INTEGER NOT NULL,
    task    TEXT NOT NULL,
    day     TEXT NOT NULL,
    value   INTEGER NOT NULL,
    PRIMARY KEY (user_id, task, day)
);
CREATE TABLE IF NOT EXISTS txt_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    name       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    level      TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slot_log (
    user_id INTEGER NOT NULL,
    day     TEXT NOT NULL,
    lesson  INTEGER NOT NULL,
    slot    INTEGER NOT NULL,
    done    INTEGER NOT NULL DEFAULT 0,
    note    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, day, lesson, slot)
);
-- 已登出/吊销的会话（只存令牌的 sha256，不存原文）：进程重启后依旧拒绝旧 Cookie
CREATE TABLE IF NOT EXISTS revoked_sessions (
    token_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
"""

# 旧结构 → 新结构：表名 → (新列清单, 从旧表取值的表达式)
_LEGACY_TABLES = {
    "settings": ("user_id, key, value", "{o}.key, {o}.value"),
    "progress_log": ("user_id, task, day, value", "{o}.task, {o}.day, {o}.value"),
    "txt_history": (
        "user_id, id, kind, name, content, created_at",
        "{o}.id, {o}.kind, {o}.name, {o}.content, {o}.created_at",
    ),
    "logs": (
        "user_id, id, level, message, created_at",
        "{o}.id, {o}.level, {o}.message, {o}.created_at",
    ),
    "slot_log": (
        "user_id, day, lesson, slot, done, note",
        "{o}.day, {o}.lesson, {o}.slot, {o}.done, {o}.note",
    ),
}


def _add_columns(conn: sqlite3.Connection) -> list[str]:
    """给老库补新列（SQLite 只支持 ADD COLUMN），返回补过的列名。"""
    wanted = {"users": (("email", "TEXT NOT NULL DEFAULT ''"),)}
    notes: list[str] = []
    for table, columns in wanted.items():
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {row[1] for row in info}
        for name, spec in columns:
            if name in existing:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
            notes.append(f"{table}.{name}")
    return notes


def _migrate(conn: sqlite3.Connection) -> list[str]:
    """把旧版库升级到多用户结构，返回被迁移的表名。"""
    notes: list[str] = []
    for table, (cols, selector) in _LEGACY_TABLES.items():
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        if not info or "user_id" in {row[1] for row in info}:
            continue
        old = f"_{table}_legacy"
        conn.execute(f"ALTER TABLE {table} RENAME TO {old}")
        conn.executescript(SCHEMA)  # 重建标准结构（IF NOT EXISTS，不动已升级的表）
        conn.execute(
            f"INSERT INTO {table}({cols}) "
            f"SELECT {ORPHAN_ID}, {selector.format(o=old)} FROM {old}"
        )
        conn.execute(f"DROP TABLE {old}")
        notes.append(table)
    conn.execute("DROP TABLE IF EXISTS auth")  # 旧版单密码表已无用途
    notes.extend(_add_columns(conn))
    return notes


def default_db_path() -> str:
    """默认库文件位置：程序目录 / data / study_hub.db。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.environ.get("STUDY_HUB_DB", os.path.join(root, "data", "study_hub.db"))


# --------------------------------------------------------------------------- #
# 密码哈希
# --------------------------------------------------------------------------- #
def hash_password(password: str, salt: str | None = None) -> str:
    """PBKDF2-HMAC-SHA256，返回 ``salt$hash``。"""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000
    )
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


class Store:
    """sqlite 存储：单连接 + 线程锁，够用且无依赖。"""

    def __init__(self, db_path: str | None = None) -> None:
        self.path = db_path or default_db_path()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self.migrated = _migrate(self._conn)
        # 启动时清理已过期的吊销记录，避免表无限增长
        self._conn.execute(
            "DELETE FROM revoked_sessions WHERE expires_at < ?", (int(time.time()),)
        )
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # 账号
    # ------------------------------------------------------------------ #
    def user_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"])

    def create_user(
        self, username: str, password: str, role: str = "user"
    ) -> dict | None:
        """新建账号；用户名重复返回 None。**第一个账号自动成为管理员。**

        首个管理员的判定与插入放在同一把锁内完成，避免并发注册时
        「两个请求都看到 0 个用户」而各自成为管理员。
        """
        username = username.strip()
        if not username:
            return None
        first = False
        try:
            with self._lock:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
                first = int(row["n"] or 0) == 0
                if first:
                    role = "admin"
                cur = self._conn.execute(
                    "INSERT INTO users(username, password, role, created_at) "
                    "VALUES(?, ?, ?, ?)",
                    (
                        username,
                        hash_password(password),
                        role,
                        now().isoformat(timespec="seconds"),
                    ),
                )
                self._conn.commit()
                user_id = int(cur.lastrowid or 0)
        except sqlite3.IntegrityError:
            return None
        if first and user_id:
            self._adopt_orphans(user_id)
        return self.get_user(user_id)

    def _adopt_orphans(self, user_id: int) -> None:
        """首个账号接管旧版遗留的数据（user_id = 0）。"""
        with self._lock:
            for table in _LEGACY_TABLES:
                self._conn.execute(
                    f"UPDATE {table} SET user_id = ? WHERE user_id = ?",
                    (user_id, ORPHAN_ID),
                )
            self._conn.commit()
        self.touch(user_id)

    def get_user(self, user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, role, disabled, created_at, last_login, email "
                "FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_user_auth(self, user_id: int) -> dict | None:
        """取含密码摘要的账号记录，仅用于会话签名。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, role, disabled, password, email "
                "FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_user_by_name(self, username: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?", (username.strip(),)
            ).fetchone()
        return dict(row) if row else None

    def get_user_by_email(self, email: str) -> dict | None:
        """按邮箱找账号（大小写不敏感）；空邮箱永不匹配。"""
        text = str(email or "").strip().lower()
        if not text:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE LOWER(email) = ? AND email <> '' "
                "ORDER BY id LIMIT 1",
                (text,),
            ).fetchone()
        return dict(row) if row else None

    def email_taken(self, email: str, exclude_id: int = 0) -> bool:
        found = self.get_user_by_email(email)
        return bool(found) and int(found["id"]) != int(exclude_id or 0)

    def set_user_email(self, user_id: int, email: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET email = ? WHERE id = ?",
                (str(email or "").strip().lower(), int(user_id)),
            )
            self._conn.commit()

    # ------------------------------------------------------------------ #
    # 邮箱验证码（只存摘要，一次性使用）
    # ------------------------------------------------------------------ #
    def issue_email_code(
        self, purpose: str, target: str, code: str, ttl_seconds: int = 600, ip: str = ""
    ) -> bool:
        """登记验证码；同一 (用途, 目标) 的旧码立即作废。"""
        target = str(target or "").strip().lower()[:200]
        if not target:
            return False
        now_ts = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE email_codes SET used = 1 "
                "WHERE purpose = ? AND target = ? AND used = 0",
                (purpose, target),
            )
            self._conn.execute(
                "INSERT INTO email_codes"
                "(purpose, target, code_hash, expires_at, ip, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    purpose,
                    target,
                    hashlib.sha256(
                        ("%s|%s|%s" % (purpose, target, code)).encode("utf-8")
                    ).hexdigest(),
                    now_ts + int(ttl_seconds),
                    str(ip)[:64],
                    now_ts,
                ),
            )
            self._conn.commit()
        return True

    def verify_email_code(
        self, purpose: str, target: str, code: str, max_attempts: int = 5
    ) -> tuple[bool, str]:
        """校验验证码，成功即作废。返回 (是否通过, 失败原因)。"""
        target = str(target or "").strip().lower()[:200]
        code = str(code or "").strip()
        if not target or not code:
            return False, "请填写邮箱和验证码"
        now_ts = int(time.time())
        expected = hashlib.sha256(
            ("%s|%s|%s" % (purpose, target, code)).encode("utf-8")
        ).hexdigest()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM email_codes WHERE purpose = ? AND target = ? AND used = 0 "
                "ORDER BY id DESC LIMIT 1",
                (purpose, target),
            ).fetchone()
            if row is None:
                return False, "验证码不存在或已使用，请重新获取"
            if int(row["attempts"]) >= max_attempts:
                self._conn.execute(
                    "UPDATE email_codes SET used = 1 WHERE id = ?", (row["id"],)
                )
                self._conn.commit()
                return False, "尝试次数过多，请重新获取验证码"
            if int(row["expires_at"]) < now_ts:
                self._conn.execute(
                    "UPDATE email_codes SET used = 1 WHERE id = ?", (row["id"],)
                )
                self._conn.commit()
                return False, "验证码已过期，请重新获取"
            if not hmac.compare_digest(row["code_hash"], expected):
                self._conn.execute(
                    "UPDATE email_codes SET attempts = attempts + 1 WHERE id = ?",
                    (row["id"],),
                )
                self._conn.commit()
                return False, "验证码不正确"
            self._conn.execute(
                "UPDATE email_codes SET used = 1 WHERE id = ?", (row["id"],)
            )
            self._conn.commit()
        return True, ""

    def recent_email_code_age(self, purpose: str, target: str) -> int:
        """最近一条验证码距今秒数；没有则返回一个很大的数。"""
        target = str(target or "").strip().lower()[:200]
        with self._lock:
            row = self._conn.execute(
                "SELECT created_at FROM email_codes WHERE purpose = ? AND target = ? "
                "ORDER BY id DESC LIMIT 1",
                (purpose, target),
            ).fetchone()
        return (int(time.time()) - int(row["created_at"])) if row else 10 ** 9

    def prune_email_codes(self, keep_seconds: int = 86400) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM email_codes WHERE created_at < ?",
                (int(time.time()) - int(keep_seconds),),
            )
            self._conn.commit()
            return cur.rowcount or 0

    # ------------------------------------------------------------------ #
    # 会话吊销（持久化到库，重启后不复活）
    # ------------------------------------------------------------------ #
    def revoke_session(self, token_hash: str, expires_at: int) -> None:
        """把已登出的会话写入吊销表；顺手清理过期行。"""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO revoked_sessions(token_hash, expires_at) "
                "VALUES(?, ?)",
                (str(token_hash), int(expires_at)),
            )
            self._conn.execute(
                "DELETE FROM revoked_sessions WHERE expires_at < ?",
                (int(time.time()),),
            )
            self._conn.commit()

    def session_revoked(self, token_hash: str) -> bool:
        """该令牌是否已被吊销（进程/容器重启后依然有效判定）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM revoked_sessions "
                "WHERE token_hash = ? AND expires_at > ?",
                (str(token_hash), int(time.time())),
            ).fetchone()
        return row is not None

    def prune_revoked_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM revoked_sessions WHERE expires_at < ?",
                (int(time.time()),),
            )
            self._conn.commit()
        return int(cur.rowcount or 0)

    def list_users(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, username, role, disabled, created_at, last_login, email "
                "FROM users ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_user(
        self,
        user_id: int,
        *,
        role: str | None = None,
        disabled: bool | None = None,
        password: str | None = None,
        email: str | None = None,
    ) -> bool:
        fields, values = [], []
        if role in ("admin", "user"):
            fields.append("role = ?")
            values.append(role)
        if disabled is not None:
            fields.append("disabled = ?")
            values.append(1 if disabled else 0)
        if password:
            fields.append("password = ?")
            values.append(hash_password(password))
        if email is not None:
            fields.append("email = ?")
            values.append(str(email).strip().lower())
        if not fields:
            return False
        values.append(user_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values
            )
            self._conn.commit()
        return cur.rowcount > 0

    def mark_login(self, user_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET last_login = ? WHERE id = ?",
                (now().isoformat(timespec="seconds"), user_id),
            )
            self._conn.commit()

    def admin_count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND disabled = 0"
            ).fetchone()
        return int(row["n"])

    def delete_user(self, user_id: int) -> bool:
        """删除账号并清掉它的全部数据；最后一个管理员删不掉。"""
        user = self.get_user(user_id)
        if user and user["role"] == "admin" and self.admin_count() <= 1:
            return False
        with self._lock:
            for table in _LEGACY_TABLES:
                self._conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            cur = self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # 配置（按用户）
    # ------------------------------------------------------------------ #
    def get_setting(
        self, user_id: int, key: str, default: str | None = None
    ) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE user_id = ? AND key = ?",
                (user_id, key),
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, user_id: int, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(user_id, key, value) VALUES(?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (user_id, key, value),
            )
            self._conn.commit()

    def touch(self, user_id: int) -> None:
        """记录数据最后更新时间，同步时用来比较新旧。"""
        self.set_setting(user_id, UPDATED_KEY, now().isoformat(timespec="seconds"))

    def updated_at(self, user_id: int) -> str:
        return self.get_setting(user_id, UPDATED_KEY) or ""

    def get_sync_config(self, user_id: int) -> dict:
        raw = self.get_setting(user_id, SYNC_KEY)
        empty = {"base_url": "", "username": "", "password": ""}
        if not raw:
            return empty
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return empty
        return {
            "base_url": str(data.get("base_url", "")),
            "username": str(data.get("username", "")),
            "password": str(data.get("password", "")),
        }

    def set_sync_config(
        self, user_id: int, base_url: str, username: str, password: str
    ) -> None:
        self.set_setting(
            user_id,
            SYNC_KEY,
            json.dumps(
                {
                    "base_url": base_url,
                    "username": username,
                    "password": password,
                },
                ensure_ascii=False,
            ),
        )

    # ------------------------------------------------------------------ #
    # 计划
    # ------------------------------------------------------------------ #
    def get_plan(self, user_id: int) -> StudyPlan:
        raw = self.get_setting(user_id, PLAN_KEY)
        if not raw:
            plan = default_plan()
            self.save_plan(user_id, plan)
            return plan
        try:
            return StudyPlan.from_dict(json.loads(raw))
        except (ValueError, TypeError):
            return default_plan()

    def save_plan(self, user_id: int, plan: StudyPlan) -> None:
        self.set_setting(
            user_id, PLAN_KEY, json.dumps(plan.to_dict(), ensure_ascii=False)
        )
        self.touch(user_id)

    # ------------------------------------------------------------------ #
    # 进度历史
    # ------------------------------------------------------------------ #
    def record_progress(
        self, user_id: int, task: str, value: int, day: str | None = None
    ) -> None:
        day = day or today()
        with self._lock:
            self._conn.execute(
                "INSERT INTO progress_log(user_id, task, day, value) "
                "VALUES(?, ?, ?, ?) ON CONFLICT(user_id, task, day) "
                "DO UPDATE SET value = excluded.value",
                (user_id, task, day, int(value)),
            )
            self._conn.commit()
        self.touch(user_id)

    def history(self, user_id: int, task: str, limit: int = 180) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, value FROM progress_log "
                "WHERE user_id = ? AND task = ? ORDER BY day DESC LIMIT ?",
                (user_id, task, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def all_history(self, user_id: int, limit: int | None = 400) -> dict:
        """按任务分组返回进度历史；``limit=None`` 表示不截断（备份导出用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task, day, value FROM progress_log "
                "WHERE user_id = ? ORDER BY day ASC",
                (user_id,),
            ).fetchall()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["task"], []).append(
                {"day": row["day"], "value": row["value"]}
            )
        if limit is None:
            return grouped
        return {k: v[-limit:] for k, v in grouped.items()}

    def clear_history(self, user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM progress_log WHERE user_id = ?", (user_id,))
            self._conn.commit()
        self.touch(user_id)

    # ------------------------------------------------------------------ #
    # 文本快照
    # ------------------------------------------------------------------ #
    def save_txt(self, user_id: int, kind: str, name: str, content: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO txt_history(user_id, kind, name, content, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (
                    user_id,
                    kind,
                    name,
                    content,
                    now().isoformat(timespec="seconds"),
                ),
            )
            self._conn.commit()
        return int(cur.lastrowid or 0)

    def list_txt(
        self, user_id: int, kind: str | None = None, limit: int = 50
    ) -> list[dict]:
        sql = (
            "SELECT id, kind, name, created_at, length(content) AS size "
            "FROM txt_history WHERE user_id = ?"
        )
        args: list = [user_id]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_txt(self, user_id: int, txt_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, kind, name, content, created_at FROM txt_history "
                "WHERE user_id = ? AND id = ?",
                (user_id, txt_id),
            ).fetchone()
        return dict(row) if row else None

    def delete_txt(self, user_id: int, txt_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM txt_history WHERE user_id = ? AND id = ?",
                (user_id, txt_id),
            )
            self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # 时间段记录
    # ------------------------------------------------------------------ #
    def save_slot(
        self, user_id: int, day: str, lesson: int, slot: int, note: str
    ) -> dict:
        """写入某个时间段的完成记录。

        没有单独的「完成/未完成」开关 —— **写了记录就算完成**，
        这样用户只需描述做了什么，不必再点一次。
        """
        new_note = str(note)
        new_done = 1 if new_note.strip() else 0
        with self._lock:
            self._conn.execute(
                "INSERT INTO slot_log(user_id, day, lesson, slot, done, note) "
                "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, day, lesson, slot) "
                "DO UPDATE SET done = excluded.done, note = excluded.note",
                (user_id, day, lesson, slot, new_done, new_note),
            )
            self._conn.commit()
        self.touch(user_id)
        return {
            "day": day,
            "lesson": lesson,
            "slot": slot,
            "done": bool(new_done),
            "note": new_note,
        }

    def slot_logs(self, user_id: int, day: str) -> dict:
        """某天的时间段记录，键为 ``(课次, 时段)``（均从 0 开始）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT lesson, slot, done, note FROM slot_log "
                "WHERE user_id = ? AND day = ?",
                (user_id, day),
            ).fetchall()
        return {
            (row["lesson"], row["slot"]): {
                "done": bool(row["done"]),
                "note": row["note"],
            }
            for row in rows
        }

    def all_slot_logs(self, user_id: int) -> dict:
        """全部时间段记录，按天分组，供备份与同步使用。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, lesson, slot, done, note FROM slot_log "
                "WHERE user_id = ? ORDER BY day",
                (user_id,),
            ).fetchall()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["day"], []).append(
                {
                    "lesson": row["lesson"],
                    "slot": row["slot"],
                    "done": bool(row["done"]),
                    "note": row["note"],
                }
            )
        return grouped

    def slot_stats(self, user_id: int) -> dict:
        """每天的时段完成数，用于画打卡概览。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, SUM(done) AS done, COUNT(*) AS total FROM slot_log "
                "WHERE user_id = ? GROUP BY day ORDER BY day",
                (user_id,),
            ).fetchall()
        return {
            row["day"]: {"done": int(row["done"] or 0), "total": row["total"]}
            for row in rows
        }

    def clear_slot_logs(self, user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM slot_log WHERE user_id = ?", (user_id,))
            self._conn.commit()
        self.touch(user_id)

    # ------------------------------------------------------------------ #
    # 操作日志
    # ------------------------------------------------------------------ #
    def add_log(self, user_id: int, message: str, level: str = "info") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO logs(user_id, level, message, created_at) "
                "VALUES(?, ?, ?, ?)",
                (
                    user_id,
                    level,
                    message,
                    now().isoformat(timespec="seconds").replace("T", " "),
                ),
            )
            self._conn.commit()

    def list_logs(self, user_id: int, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, level, message, created_at FROM logs "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_logs(self, user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM logs WHERE user_id = ?", (user_id,))
            self._conn.commit()

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def export_all(self, user_id: int) -> dict:
        return {
            "version": 1,
            "exported_at": now().isoformat(timespec="seconds"),
            "updated_at": self.updated_at(user_id),
            "plan": self.get_plan(user_id).to_dict(),
            # 备份必须完整：不按 400 条/任务截断历史
            "history": self.all_history(user_id, limit=None),
            "slot_logs": self.all_slot_logs(user_id),
        }

    def import_all(
        self, user_id: int, payload: dict, *, replace_history: bool = False
    ) -> None:
        plan_raw = payload.get("plan")
        if isinstance(plan_raw, dict):
            self.save_plan(user_id, StudyPlan.from_dict(plan_raw))
        history = payload.get("history") or {}
        if replace_history:
            self.clear_history(user_id)
        for task, points in history.items():
            for point in points or []:
                if isinstance(point, dict) and "day" in point:
                    self.record_progress(
                        user_id, task, int(point.get("value", 0)), str(point["day"])
                    )
        self._import_slot_logs(user_id, payload.get("slot_logs") or {}, replace_history)

    def _import_slot_logs(self, user_id: int, slots: dict, replace: bool) -> None:
        """还原时间段记录；坏数据跳过而不是整份失败。"""
        if not slots:
            return
        if replace:
            self.clear_slot_logs(user_id)
        for day, entries in slots.items():
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                try:
                    lesson = int(entry.get("lesson", 0))
                    slot = int(entry.get("slot", 0))
                except (TypeError, ValueError):
                    continue
                self.save_slot(
                    user_id,
                    str(day),
                    lesson,
                    slot,
                    str(entry.get("note", "") or ""),
                )


__all__ = ["Store", "default_db_path", "hash_password", "verify_password"]
