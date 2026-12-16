"""JSON API инференса: проверка ответа на открытый вопрос без веб-интерфейса. Схема и форма запроса — /docs.

POST /api/v1/token      логин и пароль → токен
GET  /api/v1/questions  доступные открытые вопросы
POST /api/v1/grade      вопрос и ответ → вердикты по тезисам
GET  /health            состояние сервиса, без входа
"""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field

from . import auth, llm
from .db import get_db

router = APIRouter(tags=["inference"])
bearer = HTTPBearer(auto_error=False)  # сам вход проверяет auth_middleware; здесь — кнопка Authorize в /docs


class Credentials(BaseModel):
    login: str
    password: str


class Token(BaseModel):
    token: str


class QuestionOut(BaseModel):
    id: str
    topic: str
    question: str


class GradeIn(BaseModel):
    question_id: str
    answer: str = Field(min_length=3, max_length=20000)


class PointOut(BaseModel):
    text: str
    status: Literal["hit", "partial", "miss"]
    quote: str = Field(description="дословная цитата из ответа; пусто для miss или если модель процитировала неточно")
    comment: str


class GradeResult(BaseModel):
    points: list[PointOut]
    fraction: float = Field(description="доля раскрытых тезисов: (hit + 0.5 * partial) / число тезисов")
    mistakes: list[str]
    major_error: bool
    feedback: str
    model: str
    seconds: float


@router.get("/health")
def health(conn: sqlite3.Connection = Depends(get_db)):
    """200 — сервис и база работают. llm: ok / error / no_key / unknown (после запуска проверок ещё не было)."""
    try:
        n = conn.execute("SELECT COUNT(*) FROM questions WHERE active=1").fetchone()[0]
    except sqlite3.Error:
        return JSONResponse({"status": "error", "db": False}, status_code=503)
    last = llm.last_call
    state = "no_key" if not llm.enabled() else "unknown" if last["ok"] is None else "ok" if last["ok"] else "error"
    return {
        "status": "ok",
        "db": True,
        "questions": n,
        "llm": state,
        "llm_error": last["error"],
        "llm_last_call": last["ts"],
    }


@router.post("/api/v1/token", response_model=Token)
def token(body: Credentials, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    key = request.client.host if request.client else "?"
    if auth.too_many_failures(key):
        raise HTTPException(429, "Слишком много попыток. Подожди 15 минут.")
    user = auth.authenticate(conn, body.login, body.password)
    if user is None:
        auth.note_failure(key)
        raise HTTPException(401, "Неверный логин или пароль.")
    return {"token": auth.issue_token(conn, user.id)}


@router.get("/api/v1/questions", response_model=list[QuestionOut], dependencies=[Depends(bearer)])
def questions(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT q.id, q.topic, q.data FROM questions q WHERE q.active=1 AND q.flagged=0 AND q.type='open'"
        f" AND {auth.visible_sql(request.state.user)} ORDER BY q.id"
    ).fetchall()
    return [{"id": r["id"], "topic": r["topic"], "question": json.loads(r["data"])["question"]} for r in rows]


@router.post("/api/v1/grade", response_model=GradeResult, dependencies=[Depends(bearer)])
async def grade(body: GradeIn, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    user = request.state.user
    row = conn.execute(
        "SELECT q.data FROM questions q WHERE q.id=? AND q.active=1 AND q.type IN ('open','card')"
        f" AND {auth.visible_sql(user)}",
        (body.question_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Открытый вопрос с таким id не найден.")
    try:
        res = await llm.grade(conn, json.loads(row["data"]), body.answer, user=user)
    except llm.BudgetExceeded as e:
        raise HTTPException(402, str(e)) from e
    except llm.Busy as e:
        raise HTTPException(503, str(e), headers={"Retry-After": "5"}) from e
    except llm.LLMError as e:
        raise HTTPException(502, str(e)) from e
    return {**res, "fraction": res["frac"]}
