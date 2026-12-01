"""Сборка очередей сессий.

Ежедневная норма — N вопросов (личная настройка). Сначала самые просроченные повторения, новые — по доле
из config: обычно четверть N, при большом долге 10%, при малом добирают свободные места.
"""

from __future__ import annotations

import json
import math
import random
import sqlite3

from . import config, settings
from .auth import User, visible_sql
from .db import iso, local_day_start, utcnow

MODES = {
    "daily": "Ежедневная сессия",
    "extra": "Дополнительно",
    "topic": "Тренировка по теме",
    "weak": "Слабые места",
    "interview": "Мини-собес",
    "random": "Случайные вопросы",
}

TEST_TYPES = ("mcq", "multi", "match", "order")
ORAL_TYPES = ("open", "card")


def _where(user: User, topic: str | None, tag: str | None) -> tuple[str, list]:
    where = ["q.active=1", "q.flagged=0", visible_sql(user)]
    params: list = []
    if topic:
        where.append("(q.topic=? OR substr(q.topic,1,?)=?)")
        params += [topic, len(topic) + 1, topic + "/"]
    if tag:
        where.append("q.tags LIKE ?")
        params.append(f'%"{tag}"%')
    return " AND ".join(where), params


def _with_topics(conn: sqlite3.Connection, user: User, where: str, params: list) -> tuple[str, list]:
    """Добавляет «тема не на паузе» (выбранные пользователем темы)."""
    extra, extra_params = settings.exclude_sql(conn, user.id)
    if extra:
        return f"{where} AND {extra}", params + extra_params
    return where, params


def new_today(conn: sqlite3.Connection, uid: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM cards WHERE user_id=? AND created_at>=?", (uid, local_day_start())
    ).fetchone()[0]


def done_today(conn: sqlite3.Connection, uid: int) -> int:
    """Сколько разных вопросов сегодня уже отвечено (повтор ошибки внутри сессии не считается)."""
    return conn.execute(
        "SELECT COUNT(DISTINCT question_id) FROM reviews WHERE user_id=? AND ts>=?", (uid, local_day_start())
    ).fetchone()[0]


def _due_ids(conn: sqlite3.Connection, user: User, where: str, params: list, limit: int) -> list[str]:
    if limit <= 0:
        return []
    return [
        r[0]
        for r in conn.execute(
            "SELECT q.id FROM questions q JOIN cards c ON c.question_id=q.id AND c.user_id=?"
            f" WHERE {where} AND c.due<=? ORDER BY c.due LIMIT ?",
            [user.id, *params, iso(utcnow()), limit],
        )
    ]


def _new_ids(conn: sqlite3.Connection, user: User, where: str, params: list, limit: int) -> list[str]:
    if limit <= 0:
        return []
    return [
        r[0]
        for r in conn.execute(
            "SELECT q.id FROM questions q LEFT JOIN cards c ON c.question_id=q.id AND c.user_id=?"
            f" WHERE {where} AND c.question_id IS NULL ORDER BY RANDOM() LIMIT ?",
            [user.id, *params, limit],
        )
    ]


def _count_due(conn: sqlite3.Connection, user: User, where: str, params: list) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM questions q JOIN cards c ON c.question_id=q.id AND c.user_id=?"
        f" WHERE {where} AND c.due<=?",
        [user.id, *params, iso(utcnow())],
    ).fetchone()[0]


def _count_new(conn: sqlite3.Connection, user: User, where: str, params: list) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM questions q LEFT JOIN cards c ON c.question_id=q.id AND c.user_id=?"
        f" WHERE {where} AND c.question_id IS NULL",
        [user.id, *params],
    ).fetchone()[0]


def split_quota(n: int, done: int, due_avail: int, new_avail: int, started_new: int) -> tuple[int, int]:
    """Сколько взять повторений и новых, чтобы за день вышло не больше n вопросов."""
    remaining = max(0, n - done)
    overloaded = due_avail > 2 * n  # большой долг — новых мало, чтобы он рассасывался
    base_new = max(1, round(n * config.NEW_SHARE_OVERLOADED)) if overloaded else math.ceil(n * config.NEW_SHARE)
    new_take = min(max(0, base_new - started_new), remaining, new_avail)
    due_take = min(due_avail, remaining - new_take)
    leftover = remaining - new_take - due_take
    if leftover > 0:  # повторений мало — новые добирают свободные места
        cap = max(0, math.ceil(n * config.NEW_SHARE_MAX) - started_new - new_take)
        new_take += min(leftover, cap, new_avail - new_take)
    return due_take, new_take


def daily_plan(conn: sqlite3.Connection, user: User) -> dict:
    """Сколько повторений и новых осталось на сегодня в пределах нормы N."""
    n = settings.daily_n(conn, user.id)
    where, params = _with_topics(conn, user, *_where(user, None, None))
    due_avail = _count_due(conn, user, where, params)
    new_avail = _count_new(conn, user, where, params)
    done = done_today(conn, user.id)
    due_take, new_take = split_quota(n, done, due_avail, new_avail, new_today(conn, user.id))
    return {
        "n": n,
        "done": done,
        "due_take": due_take,
        "new_take": new_take,
        "total": due_take + new_take,
        "due_avail": due_avail,
        "new_avail": new_avail,
    }


def build_items(
    conn: sqlite3.Connection, user: User, mode: str, topic: str | None, tag: str | None, n: int | None
) -> list[list]:
    where, params = _where(user, topic, tag)
    ids: list[str]

    if mode == "daily" and topic:
        # «повторить» у конкретной темы: всё, что пора, без нормы и без новых
        ids = _due_ids(conn, user, where, params, config.DUE_LIMIT)
    elif mode == "daily":
        plan = daily_plan(conn, user)
        where, params = _with_topics(conn, user, where, params)
        ids = _due_ids(conn, user, where, params, plan["due_take"]) + _new_ids(
            conn, user, where, params, plan["new_take"]
        )
        random.shuffle(ids)  # перемешиваем, чтобы темы чередовались
    elif mode == "extra":
        # сверх нормы: сначала оставшиеся повторения, если их нет — новые
        where, params = _with_topics(conn, user, where, params)
        k = n or config.EXTRA_N
        ids = _due_ids(conn, user, where, params, k)
        ids += _new_ids(conn, user, where, params, k - len(ids))
        random.shuffle(ids)
    elif mode == "interview":
        # мини-собес: вопросы с вариантами, затем устные (кейсы, при нехватке — карточки) из выбранных тем
        where, params = _with_topics(conn, user, where, params)

        def pick(types: tuple[str, ...], k: int, exclude: list[str]) -> list[str]:
            marks = ",".join("?" * len(types))
            skip = f" AND q.id NOT IN ({','.join('?' * len(exclude))})" if exclude else ""
            return [
                r[0]
                for r in conn.execute(
                    f"SELECT q.id FROM questions q WHERE {where} AND q.type IN ({marks}){skip} ORDER BY RANDOM() LIMIT ?",
                    [*params, *types, *exclude, k],
                )
            ]

        tests = pick(TEST_TYPES, config.INTERVIEW_TESTS, [])
        oral = pick(("open",), config.INTERVIEW_ORAL, [])
        oral += pick(("card",), config.INTERVIEW_ORAL - len(oral), oral)
        ids = tests + oral
    elif mode in ("topic", "random"):
        default = config.TOPIC_SESSION_N if mode == "topic" else config.DEFAULT_SESSION_N
        ids = [
            r[0]
            for r in conn.execute(
                f"SELECT q.id FROM questions q WHERE {where} ORDER BY RANDOM() LIMIT ?", [*params, n or default]
            )
        ]
    elif mode == "weak":
        # средний результат по последним 5 ответам на вопрос ниже config.WEAK_THRESHOLD; только выбранные темы
        if not topic:
            where, params = _with_topics(conn, user, where, params)
        ids = [
            r[0]
            for r in conn.execute(
                "WITH r AS (SELECT question_id, score, ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY id DESC) rn"
                " FROM reviews WHERE user_id=?)"
                f" SELECT q.id FROM r JOIN questions q ON q.id=r.question_id WHERE r.rn<=5 AND {where}"
                " GROUP BY q.id HAVING AVG(r.score) < ? ORDER BY AVG(r.score) ASC, RANDOM() LIMIT ?",
                [user.id, *params, config.WEAK_THRESHOLD, n or config.TOPIC_SESSION_N],
            )
        ]
    else:
        raise ValueError(f"unknown mode {mode}")
    return [[qid, 0] for qid in ids]


def create_session(
    conn: sqlite3.Connection, user: User, mode: str, topic: str | None, tag: str | None, n: int | None
) -> int | None:
    items = build_items(conn, user, mode, topic, tag, n)
    if not items:
        return None
    cur = conn.execute(
        "INSERT INTO sessions(user_id, mode, topic, tag, items, created_at) VALUES(?,?,?,?,?,?)",
        (user.id, mode, topic, tag, json.dumps(items), iso(utcnow())),
    )
    return cur.lastrowid


def open_daily_session(conn: sqlite3.Connection, uid: int) -> dict | None:
    """Незаконченная сегодняшняя ежедневная сессия — чтобы продолжить её, а не собирать новую."""
    row = conn.execute(
        "SELECT id, items, idx FROM sessions WHERE user_id=? AND mode IN ('daily','extra') AND topic IS NULL"
        " AND created_at>=? ORDER BY id DESC LIMIT 1",
        (uid, local_day_start()),
    ).fetchone()
    if row is None:
        return None
    left = len(json.loads(row["items"])) - row["idx"]
    return {"id": row["id"], "left": left} if left > 0 else None
