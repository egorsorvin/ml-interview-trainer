"""Аккаунты: пароли, вход по токену в cookie, коды приглашения, права и видимость вопросов.

Регистрация только по коду приглашения (у кода есть лимит регистраций и срок). Админ видит все вопросы,
импортирует, публикует батчи и стирает вопросы; обычный пользователь видит только опубликованные батчи.
Без аккаунтов (TRAINER_AUTH=0, локальный запуск) все запросы идут от имени админа.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import timedelta

from . import config
from .db import ADMIN_ID, iso, tx, utcnow

COOKIE = "trainer_auth"
LOGIN_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,32}$")
MIN_PASSWORD = 8


@dataclass(frozen=True)
class User:
    id: int
    login: str
    is_admin: bool


LOCAL_USER = User(ADMIN_ID, "local", True)


# ---------- пароли ----------


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt, h = stored.split("$")
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    got = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(got.hex(), h)


def check_new_credentials(login: str, password: str) -> str | None:
    """Текст ошибки или None."""
    if not LOGIN_RE.match(login):
        return "Логин: 3–32 символа, латиница, цифры, точка, дефис, подчёркивание."
    if len(password) < MIN_PASSWORD:
        return f"Пароль: не короче {MIN_PASSWORD} символов."
    return None


def create_user(
    conn: sqlite3.Connection, login: str, password: str, *, is_admin: bool = False, invite_code: str | None = None
) -> int:
    """Первый пользователь в базе получает id ADMIN_ID: ему принадлежит история, накопленная до аккаунтов."""
    first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    cur = conn.execute(
        "INSERT INTO users(id, login, pw_hash, is_admin, invite_code, created_at) VALUES(?,?,?,?,?,?)",
        (ADMIN_ID if first else None, login, hash_password(password), int(is_admin), invite_code, iso(utcnow())),
    )
    return int(cur.lastrowid)


def authenticate(conn: sqlite3.Connection, login: str, password: str) -> User | None:
    row = conn.execute("SELECT * FROM users WHERE login=? AND active=1", (login,)).fetchone()
    if row is None or not verify_password(password, row["pw_hash"]):
        return None
    return User(row["id"], row["login"], bool(row["is_admin"]))


# ---------- токены входа ----------


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(conn: sqlite3.Connection, uid: int) -> str:
    token = secrets.token_urlsafe(32)
    now = utcnow()
    conn.execute(
        "INSERT INTO auth_tokens(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
        (_digest(token), uid, iso(now), iso(now + timedelta(days=config.SESSION_DAYS))),
    )
    return token


def user_by_token(conn: sqlite3.Connection, token: str | None) -> User | None:
    if not token:
        return None
    row = conn.execute(
        "SELECT u.id, u.login, u.is_admin FROM auth_tokens t JOIN users u ON u.id=t.user_id"
        " WHERE t.token_hash=? AND t.expires_at>? AND u.active=1",
        (_digest(token), iso(utcnow())),
    ).fetchone()
    return User(row["id"], row["login"], bool(row["is_admin"])) if row else None


def revoke_token(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM auth_tokens WHERE token_hash=?", (_digest(token),))


def set_password(conn: sqlite3.Connection, uid: int, password: str) -> None:
    """Новый пароль выкидывает все входы этого пользователя."""
    with tx(conn):
        conn.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), uid))
        conn.execute("DELETE FROM auth_tokens WHERE user_id=?", (uid,))


def set_active(conn: sqlite3.Connection, uid: int, active: bool) -> None:
    with tx(conn):
        conn.execute("UPDATE users SET active=? WHERE id=?", (int(active), uid))
        if not active:
            conn.execute("DELETE FROM auth_tokens WHERE user_id=?", (uid,))


# ---------- коды приглашения ----------


def create_invite(conn: sqlite3.Connection, max_uses: int, days: int, code: str = "") -> str:
    code = code.strip() or secrets.token_urlsafe(6)
    expires = iso(utcnow() + timedelta(days=days)) if days > 0 else None
    conn.execute(
        "INSERT INTO invites(code, max_uses, expires_at, created_at) VALUES(?,?,?,?)",
        (code, max(1, max_uses), expires, iso(utcnow())),
    )
    return code


def take_invite(conn: sqlite3.Connection, code: str) -> bool:
    """Списывает одно использование кода, если он действует. Вызывать внутри транзакции регистрации."""
    cur = conn.execute(
        "UPDATE invites SET used=used+1 WHERE code=? AND active=1 AND used<max_uses AND (expires_at IS NULL OR expires_at>?)",
        (code.strip(), iso(utcnow())),
    )
    return cur.rowcount == 1


# ---------- видимость вопросов ----------


def visible_sql(user: User, alias: str = "q") -> str:
    """Условие «вопрос виден пользователю»: админу всё, остальным только опубликованные батчи."""
    if user.is_admin:
        return "1=1"
    return f"{alias}.source IN (SELECT source FROM published_sources)"


# ---------- защита от перебора паролей ----------

_failures: dict[str, list[float]] = {}
FAIL_WINDOW = 15 * 60
FAIL_LIMIT = 10


def too_many_failures(key: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _failures.get(key, []) if now - t < FAIL_WINDOW]
    _failures[key] = recent
    return len(recent) >= FAIL_LIMIT


def note_failure(key: str) -> None:
    _failures.setdefault(key, []).append(time.monotonic())
