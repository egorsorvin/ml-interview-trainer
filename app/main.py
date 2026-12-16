from __future__ import annotations

import json
import random
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import api, auth, config, importer, llm, settings, srs, stats, topics
from .auth import User
from .db import db, get_db, init_db, iso, tx, utcnow
from .planner import MODES, create_session
from .render import md, md_inline

APP_DIR = config.BASE_DIR / "app"
last_sync: importer.Report | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global last_sync
    init_db()
    with db() as conn:
        last_sync = importer.sync_files(conn)
        srs.clamp_existing_due(conn)
    yield


app = FastAPI(title="ML Trainer", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.filters["md"] = md
templates.env.filters["md_inline"] = md_inline
templates.env.filters["from_json"] = json.loads
templates.env.globals["MODES"] = MODES
# версия статики для ?v= в ссылках: после обновления кода браузер не использует закэшированный старый app.js / style.css
templates.env.globals["ASSET_V"] = str(
    int(max((p.stat().st_mtime for p in (APP_DIR / "static").glob("*.*")), default=0))
)

TYPE_LABELS = {
    "mcq": "Тест",
    "multi": "Несколько верных",
    "card": "Карточка",
    "open": "Кейс",
    "code": "Код",
    "match": "Сопоставь",
    "order": "Порядок",
}
RATING_LABELS = {1: "Не вспомнил", 2: "Трудно", 3: "Хорошо", 4: "Легко"}
templates.env.globals["TYPE_LABELS"] = TYPE_LABELS
templates.env.globals["RATING_LABELS"] = RATING_LABELS
templates.env.globals["AUTH"] = lambda: config.AUTH
templates.env.filters["topic_name"] = topics.name
templates.env.filters["topic_full"] = topics.full_name

PUBLIC_PATHS = {"/login", "/register", "/favicon.ico", "/health", "/api/v1/token", "/docs", "/openapi.json"}
PAGE_SIZE = 50


def render(request: Request, name: str, **ctx):
    ctx.setdefault("me", getattr(request.state, "user", None))
    return templates.TemplateResponse(request, name, ctx)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def safe_next(url: str) -> str:
    """Куда вернуть после входа: только путь на этом же сайте."""
    return url if url.startswith("/") and not url.startswith("//") else "/"


# ---------- вход ----------


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if not config.AUTH:
        request.state.user = auth.LOCAL_USER
        return await call_next(request)
    path = request.url.path
    user = None
    bearer = request.headers.get("authorization", "")
    token = bearer[7:].strip() if bearer[:7].lower() == "bearer " else request.cookies.get(auth.COOKIE)
    if token:
        with db() as conn:
            user = auth.user_by_token(conn, token)
    request.state.user = user
    if user is None and path not in PUBLIC_PATHS and not path.startswith("/static/"):
        if request.method == "GET" and not path.startswith("/api/"):
            return redirect(
                f"/login?next={quote(str(request.url.path) + ('?' + request.url.query if request.url.query else ''))}"
            )
        return JSONResponse({"ok": False, "error": "Нужно войти заново: обнови страницу."}, status_code=401)
    return await call_next(request)


def current_user(request: Request) -> User:
    return request.state.user


def admin_user(request: Request) -> User:
    user: User = request.state.user
    if not user.is_admin:
        raise HTTPException(403, "Это доступно только админу")
    return user


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "?"


def _login_response(conn: sqlite3.Connection, uid: int, next_url: str) -> RedirectResponse:
    resp = redirect(safe_next(next_url))
    resp.set_cookie(
        auth.COOKIE,
        auth.issue_token(conn, uid),
        max_age=config.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=config.SECURE_COOKIE,
    )
    return resp


@app.get("/login")
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", next=next, error="", login="")


@app.post("/login")
async def login_post(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await request.form()
    login = str(form.get("login", "")).strip()
    password = str(form.get("password", ""))
    next_url = str(form.get("next") or "/")
    key = _client_key(request)
    if auth.too_many_failures(key):
        return render(
            request, "login.html", next=next_url, login=login, error="Слишком много попыток. Подожди 15 минут."
        )
    user = auth.authenticate(conn, login, password)
    if user is None:
        auth.note_failure(key)
        return render(request, "login.html", next=next_url, login=login, error="Неверный логин или пароль.")
    return _login_response(conn, user.id, next_url)


@app.get("/register")
def register_page(request: Request, code: str = ""):
    return render(request, "register.html", code=code, login="", error="")


@app.post("/register")
async def register_post(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await request.form()
    code = str(form.get("code", "")).strip()
    login = str(form.get("login", "")).strip()
    password = str(form.get("password", ""))
    key = _client_key(request)

    def fail(msg: str):
        return render(request, "register.html", code=code, login=login, error=msg)

    if auth.too_many_failures(key):
        return fail("Слишком много попыток. Подожди 15 минут.")
    err = auth.check_new_credentials(login, password)
    if err:
        return fail(err)
    if password != str(form.get("password2", "")):
        return fail("Пароли не совпадают.")
    if form.get("consent") != "on":
        return fail("Нужно согласие с тем, как используются ответы.")
    if conn.execute("SELECT 1 FROM users WHERE login=?", (login,)).fetchone():
        return fail("Такой логин уже занят.")
    with tx(conn):
        if not auth.take_invite(conn, code):
            ok = False
        else:
            ok = True
            uid = auth.create_user(conn, login, password, invite_code=code)
    if not ok:
        auth.note_failure(key)
        return fail("Код доступа не подошёл: неверный, истёк или закончились регистрации.")
    return _login_response(conn, uid, "/welcome")


@app.post("/logout")
def logout(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    auth.revoke_token(conn, request.cookies.get(auth.COOKIE))
    resp = redirect("/login")
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.get("/account")
def account_page(request: Request, saved: int = 0):
    return render(request, "account.html", saved=bool(saved), error="")


@app.post("/account/password")
async def account_password(
    request: Request, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    form = await request.form()
    new = str(form.get("new", ""))
    if auth.authenticate(conn, user.login, str(form.get("current", ""))) is None:
        return render(request, "account.html", saved=False, error="Текущий пароль неверный.")
    err = auth.check_new_credentials(user.login, new)
    if err:
        return render(request, "account.html", saved=False, error=err)
    auth.set_password(conn, user.id, new)
    return _login_response(conn, user.id, "/account?saved=1")


app.include_router(api.router)


# ---------- helpers ----------


def load_question(conn: sqlite3.Connection, qid: str, user: User) -> dict:
    row = conn.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if row is None or not _visible(conn, row, user):
        raise HTTPException(404, f"Вопрос {qid} не найден")
    q = json.loads(row["data"])
    q.update(flagged=bool(row["flagged"]), flag_note=row["flag_note"], active=bool(row["active"]))
    return q


def _visible(conn: sqlite3.Connection, row: sqlite3.Row, user: User) -> bool:
    if user.is_admin:
        return True
    return conn.execute("SELECT 1 FROM published_sources WHERE source=?", (row["source"],)).fetchone() is not None


def load_session(conn: sqlite3.Connection, sid: int, user: User) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sessions WHERE id=? AND user_id=?", (sid, user.id)).fetchone()
    if row is None:
        raise HTTPException(404, "Сессия не найдена")
    return row


# ---------- главная ----------


@app.get("/")
def index(
    request: Request, empty: int = 0, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    if config.AUTH and not user.is_admin and not settings.onboarded(conn, user.id):
        return redirect("/welcome")
    return render(request, "index.html", d=stats.dashboard(conn, user), empty=bool(empty), sync=last_sync)


# ---------- первая настройка и настройки ----------


def _prefs_ctx(conn: sqlite3.Connection, user: User) -> dict:
    return {
        "topics": stats.topics(conn, user),
        "paused": set(settings.paused_topics(conn, user.id)),
        "daily": settings.daily_n(conn, user.id),
        "daily_choices": config.DAILY_CHOICES,
        "pace": settings.srs_params(conn, user.id)["mode"],
        "presets": config.SRS_PRESETS,
    }


async def _save_prefs(request: Request, conn: sqlite3.Connection, user: User) -> str | None:
    """Темы, норма в день и темп из одной формы. Возвращает текст ошибки или None."""
    form = await request.form()
    enabled = {str(x) for x in form.getlist("enabled")}
    known = {g["name"] for g in stats.topics(conn, user)}
    if known and not enabled & known:
        return "Выбери хотя бы одну тему."
    old = set(settings.paused_topics(conn, user.id))
    # на паузе: все известные темы без галочки + ранее отключённые, которых сейчас нет в базе (чтобы пауза не терялась)
    settings.set_paused_topics(conn, user.id, (known - enabled) | (old - known))
    if form.get("daily"):
        with suppress(ValueError):
            settings.set_daily_n(conn, user.id, int(form.get("daily")))
    pace = str(form.get("pace") or "")
    if pace in config.SRS_PRESETS:
        settings.set_srs_mode(conn, user.id, pace)
        srs.clamp_existing_due(conn, user.id)
    return None


@app.get("/welcome")
def welcome_page(request: Request, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    ctx = _prefs_ctx(conn, user)
    if not settings.onboarded(conn, user.id):
        ctx["paused"] = {g["name"] for g in ctx["topics"]}  # при первой настройке темы выбирает сам человек
        ctx["fresh"] = True
    return render(request, "welcome.html", error="", **ctx)


@app.post("/welcome")
async def welcome_save(
    request: Request, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    err = await _save_prefs(request, conn, user)
    if err:
        return render(request, "welcome.html", error=err, **_prefs_ctx(conn, user))
    settings.set_onboarded(conn, user.id)
    return redirect("/")


@app.get("/start")
def start(
    mode: str = "daily",
    topic: str = "",
    tag: str = "",
    n: int = 0,
    user: User = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    if mode not in MODES:
        raise HTTPException(400, "Неизвестный режим")
    sid = create_session(conn, user, mode, topic or None, tag or None, n or None)
    if sid is None:
        return redirect("/?empty=1")
    return redirect(f"/s/{sid}")


# ---------- сессия ----------


def rating_previews(conn: sqlite3.Connection, user: User, qid: str, retry: bool) -> dict | None:
    """Интервалы под кнопками оценки; None, если ответ не повлияет на расписание (повтор ошибки или вопрос ещё не подошёл)."""
    now = utcnow()
    if retry or not srs.is_scheduled(conn, user.id, qid, iso(now)):
        return None
    return srs.preview_intervals(conn, user.id, qid, now)


@app.get("/s/{sid}")
def session_page(
    request: Request, sid: int, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    s = load_session(conn, sid, user)
    items = json.loads(s["items"])
    if s["idx"] >= len(items):
        return redirect(f"/s/{sid}/done")
    qid, retry = items[s["idx"]]
    try:
        q = load_question(conn, qid, user)
    except HTTPException:  # вопрос стёрли или сняли с публикации посреди сессии — пропускаем его
        del items[s["idx"]]
        conn.execute("UPDATE sessions SET items=? WHERE id=?", (json.dumps(items), sid))
        return redirect(f"/s/{sid}")
    options = match_choices = order_items = None
    if q["type"] in ("mcq", "multi"):
        options = list(enumerate(q["options"]))
        random.shuffle(options)
    elif q["type"] == "match":
        n = len(q["pairs"])
        match_choices = [(i, p["right"]) for i, p in enumerate(q["pairs"])] + [
            (n + j, t) for j, t in enumerate(q.get("extra_right") or [])
        ]
        random.shuffle(match_choices)
    elif q["type"] == "order":
        order_items = list(enumerate(q["items"]))
        while True:  # показываем заведомо не в верном порядке
            random.shuffle(order_items)
            if [i for i, _ in order_items] != sorted(i for i, _ in order_items):
                break
    previews = rating_previews(conn, user, qid, bool(retry)) if q["type"] in ("card", "open", "code") else None
    return render(
        request,
        "question.html",
        q=q,
        options=options,
        match_choices=match_choices,
        order_items=order_items,
        s=s,
        retry=bool(retry),
        pos=s["idx"] + 1,
        total=len(items),
        llm_on=llm.enabled() and q["type"] in ("open", "card"),
        previews=previews,
    )


@app.post("/s/{sid}/answer")
async def answer(
    request: Request, sid: int, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    form = await request.form()
    s = load_session(conn, sid, user)
    items = json.loads(s["items"])
    if s["idx"] >= len(items):
        return redirect(f"/s/{sid}/done")
    qid, retry = items[s["idx"]]
    if form.get("qid") != qid:  # повторная отправка формы / устаревшая вкладка
        return redirect(f"/s/{sid}")
    q = load_question(conn, qid, user)
    t = q["type"]

    score = None  # None → берётся SCORE[rating]
    if t in ("mcq", "multi"):
        selected = sorted({int(x) for x in form.getlist("choice") if x.isdigit()})
        if not selected:
            return redirect(f"/s/{sid}")
        correct = {i for i, o in enumerate(q["options"]) if o.get("correct")}
        chosen = set(selected)
        if chosen == correct:
            rating = 3
        elif t == "multi" and not chosen - correct:
            rating = 2  # ничего лишнего, но не всё
        else:
            rating = 1
        payload = {"selected": selected}
    elif t == "match":
        n = len(q["pairs"])
        n_choices = n + len(q.get("extra_right") or [])
        try:
            chosen_list = [int(form.get(f"m{i}")) for i in range(n)]
        except (TypeError, ValueError):
            return redirect(f"/s/{sid}")
        if any(not 0 <= c < n_choices for c in chosen_list):
            return redirect(f"/s/{sid}")
        score = sum(c == i for i, c in enumerate(chosen_list)) / n
        rating = 3 if score == 1 else 2 if score >= 0.6 else 1
        payload = {"match": chosen_list}
    elif t == "order":
        n = len(q["items"])
        try:
            order = [int(x) for x in form.getlist("order")]
        except ValueError:
            return redirect(f"/s/{sid}")
        if sorted(order) != list(range(n)):
            return redirect(f"/s/{sid}")
        place = {item: k for k, item in enumerate(order)}
        ok_pairs = sum(1 for i in range(n) for j in range(i + 1, n) if place[i] < place[j])
        score = ok_pairs / (n * (n - 1) / 2)  # доля пар элементов в верном взаимном порядке
        rating = 3 if score == 1 else 2 if score >= 0.75 else 1
        payload = {"order": order}
    else:
        try:
            rating = int(form.get("rating", 0))
        except ValueError:
            rating = 0
        if rating not in (1, 2, 3, 4):
            raise HTTPException(400, "Нужна оценка 1–4")
        rubric_hit = sorted(int(x) for x in form.getlist("rubric") if x.isdigit())
        payload = {"text": str(form.get("text", ""))[:20000], "rubric": rubric_hit}
        frac = suggested = None
        cid = str(form.get("check_id") or "")
        check = llm.load_check(conn, int(cid), sid, qid, user.id) if cid.isdigit() else None
        if check:  # ответ проверен моделью
            payload["llm"], payload["check_id"] = check, int(cid)
            frac, suggested = check["frac"], check["suggested"]
        elif q.get("rubric"):  # ручная отметка пунктов рубрики
            frac = len(rubric_hit) / len(q["rubric"])
            suggested = srs.rating_from_fraction(frac)
        if frac is not None:
            payload["suggested"] = suggested
            if suggested == rating:  # оценку не меняли вручную → в статистику идёт реальная доля
                score = frac

    payload["retry"] = bool(retry)
    try:
        time_ms = max(0, min(int(form.get("time_ms") or 0), 3_600_000))
    except ValueError:
        time_ms = 0

    now = utcnow()
    if rating == 1 and not retry:
        items.append([qid, 1])  # ошибку ещё раз спросим в конце сессии (на расписание не влияет)
    with tx(conn):
        scheduled = not retry and srs.is_scheduled(conn, user.id, qid, iso(now))
        next_due = iso(srs.apply_review(conn, user.id, qid, rating, now)) if scheduled else None
        cur = conn.execute(
            "INSERT INTO reviews(user_id, question_id, session_id, ts, rating, score, scheduled, next_due, time_ms, answer)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                user.id,
                qid,
                sid,
                iso(now),
                rating,
                srs.SCORE[rating] if score is None else score,
                int(scheduled),
                next_due,
                time_ms,
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        conn.execute("UPDATE sessions SET items=?, idx=idx+1 WHERE id=?", (json.dumps(items), sid))
    return redirect(f"/r/{cur.lastrowid}")


def _json_error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


def _llm_status(e: llm.LLMError) -> int:
    return 402 if isinstance(e, llm.BudgetExceeded) else 503 if isinstance(e, llm.Busy) else 502


@app.post("/api/transcribe")
async def api_transcribe(
    request: Request,
    sid: int = 0,
    qid: str = "",
    user: User = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Принимает WAV (16 кГц, моно) из браузера, возвращает текст. Тело запроса — сами байты записи."""
    wav = await request.body()
    try:
        r = await llm.transcribe(conn, wav, session_id=sid or None, question_id=qid or None, user=user)
    except llm.LLMError as e:
        return _json_error(str(e), _llm_status(e))
    return {"ok": True, "text": r["text"], "seconds": r["seconds"], "cost": r["cost"]}


@app.post("/s/{sid}/check")
async def check_answer(
    request: Request, sid: int, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    """Проверка ответа моделью. Возвращает готовый HTML разбора и оценку, которую модель предлагает."""
    form = await request.form()
    s = load_session(conn, sid, user)
    items = json.loads(s["items"])
    if s["idx"] >= len(items):
        return _json_error("Сессия уже завершена.", 409)
    qid, retry = items[s["idx"]]
    if form.get("qid") != qid:
        return _json_error("Вопрос уже сменился: обнови страницу.", 409)
    q = load_question(conn, qid, user)
    if q["type"] not in ("open", "card"):
        return _json_error("Для этого типа вопроса проверка моделью не используется.")
    text = str(form.get("text", "")).strip()
    if len(text) < 3:
        return _json_error("Сначала запиши ответ голосом или напиши его в поле.")
    try:
        res = await llm.grade(conn, q, text[:20000], session_id=sid, user=user)
    except llm.LLMError as e:
        return _json_error(str(e), _llm_status(e))
    html = templates.get_template("_check_result.html").render(
        q=q, res=res, previews=rating_previews(conn, user, qid, bool(retry))
    )
    return {
        "ok": True,
        "html": html,
        "check_id": res["check_id"],
        "suggested": res["suggested"],
        "frac": res["frac"],
        "cost": res["cost"],
    }


@app.get("/r/{rid}")
def feedback(
    request: Request, rid: int, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    r = conn.execute("SELECT * FROM reviews WHERE id=? AND user_id=?", (rid, user.id)).fetchone()
    if r is None:
        raise HTTPException(404)
    s = load_session(conn, r["session_id"], user)
    q = load_question(conn, r["question_id"], user)
    items = json.loads(s["items"])
    next_due = None
    if r["next_due"]:
        next_due = srs.humanize_delta(datetime.fromisoformat(r["next_due"].replace("Z", "+00:00")), utcnow())
    return render(
        request,
        "feedback.html",
        q=q,
        r=r,
        a=json.loads(r["answer"]),
        s=s,
        is_last=s["idx"] >= len(items),
        left=len(items) - s["idx"],
        next_due=next_due,
    )


@app.get("/s/{sid}/done")
def done(request: Request, sid: int, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    s = load_session(conn, sid, user)
    rows = conn.execute("SELECT * FROM reviews WHERE session_id=? AND user_id=? ORDER BY id", (sid, user.id)).fetchall()
    first = [x for x in rows if not json.loads(x["answer"]).get("retry")]
    missed = list(dict.fromkeys(x["question_id"] for x in rows if x["rating"] == 1))
    counts = {k: sum(1 for x in first if x["rating"] == k) for k in (1, 2, 3, 4)}
    total_ms = sum(x["time_ms"] or 0 for x in rows)
    avg = round(100 * sum(x["score"] for x in first) / len(first)) if first else None
    return render(
        request,
        "done.html",
        s=s,
        n=len(first),
        counts=counts,
        missed=missed,
        avg=avg,
        minutes=round(total_ms / 60000, 1),
    )


# ---------- вопросы: каталог, просмотр, флаги ----------


@app.get("/questions")
def questions_page(
    request: Request,
    q: str = "",
    topic: str = "",
    kind: str = "",
    status: str = "",
    source: str = "",
    page: int = 1,
    user: User = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    where, params = ["x.active=1", auth.visible_sql(user, "x")], []
    if topic:
        where.append("(x.topic=? OR substr(x.topic,1,?)=?)")
        params += [topic, len(topic) + 1, topic + "/"]
    if source:
        where.append("x.source=?")
        params.append(source)
    if kind in TYPE_LABELS:
        where.append("x.type=?")
        params.append(kind)
    rows = conn.execute(
        "SELECT x.id, x.topic, x.type, x.flagged, x.data, c.due, c.reps,"
        " (SELECT AVG(score) FROM reviews r WHERE r.question_id=x.id AND r.user_id=?) acc,"
        " p.source IS NOT NULL published"
        " FROM questions x LEFT JOIN cards c ON c.question_id=x.id AND c.user_id=?"
        " LEFT JOIN published_sources p ON p.source=x.source"
        f" WHERE {' AND '.join(where)}",
        [user.id, user.id, *params],
    ).fetchall()
    now = iso(utcnow())
    needle = q.strip().casefold()
    items = []
    for r in rows:
        data = json.loads(r["data"])
        # поиск по тексту вопроса и тегам, без учёта регистра (в SQLite LIKE не понимает регистр кириллицы)
        if needle and needle not in (data["question"] + " " + " ".join(data.get("tags") or [])).casefold():
            continue
        reps = r["reps"] or 0
        acc = None if r["acc"] is None else round(100 * r["acc"])
        st = "new" if not reps else ("due" if r["due"] <= now else "learned")
        if status == "weak" and not (acc is not None and acc < 100 * config.WEAK_THRESHOLD):
            continue
        if status in ("new", "due", "learned") and st != status:
            continue
        items.append(
            {
                "id": r["id"],
                "topic": r["topic"],
                "type": r["type"],
                "flagged": r["flagged"],
                "published": bool(r["published"]),
                "status": st,
                "due": r["due"],
                "acc": acc,
                "title": data["question"],
            }
        )
    items.sort(key=lambda x: (topics.full_name(x["topic"]), x["id"]))
    total = len(items)
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(1, page), pages)
    return render(
        request,
        "questions.html",
        items=items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
        q=q,
        topic=topic,
        kind=kind,
        status=status,
        source=source,
        topic_tree=stats.topics(conn, user),
        page=page,
        pages=pages,
        total=total,
    )


@app.get("/q/{qid}")
def question_view(
    request: Request,
    qid: str,
    reported: int = 0,
    user: User = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    q = load_question(conn, qid, user)
    card = conn.execute("SELECT * FROM cards WHERE question_id=? AND user_id=?", (qid, user.id)).fetchone()
    history = conn.execute(
        "SELECT * FROM reviews WHERE question_id=? AND user_id=? ORDER BY id DESC LIMIT 15", (qid, user.id)
    ).fetchall()
    return render(request, "question_view.html", q=q, card=card, history=history, now=iso(utcnow()), reported=reported)


@app.post("/q/{qid}/report")
async def report(
    request: Request, qid: str, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    """Пользователь сообщает об ошибке: вопрос ни у кого не скрывается, сообщение уходит админу."""
    form = await request.form()
    load_question(conn, qid, user)
    note = str(form.get("note", "")).strip()[:2000]
    if note:
        conn.execute(
            "INSERT INTO reports(user_id, question_id, note, ts) VALUES(?,?,?,?)", (user.id, qid, note, iso(utcnow()))
        )
    nxt = safe_next(str(form.get("next") or f"/q/{quote(qid)}"))
    return redirect(nxt + ("&" if "?" in nxt else "?") + "reported=1")


@app.post("/reports/{rid}/resolve")
def resolve_report(rid: int, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("UPDATE reports SET resolved=1 WHERE id=?", (rid,))
    return redirect("/flagged")


@app.post("/q/{qid}/flag")
async def flag(
    request: Request, qid: str, user: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    form = await request.form()
    load_question(conn, qid, user)
    conn.execute(
        "UPDATE questions SET flagged=1, flag_note=? WHERE id=?", (str(form.get("note", "")).strip()[:2000], qid)
    )
    return redirect(safe_next(str(form.get("next") or f"/q/{quote(qid)}")))


@app.post("/q/{qid}/unflag")
async def unflag(request: Request, qid: str, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    form = await request.form()
    conn.execute("UPDATE questions SET flagged=0, flag_note=NULL WHERE id=?", (qid,))
    return redirect(safe_next(str(form.get("next") or "/flagged")))


@app.get("/flagged")
def flagged_page(request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT id, topic, data, flag_note FROM questions WHERE flagged=1 AND active=1 ORDER BY topic, id"
    ).fetchall()
    items = [{"id": r["id"], "topic": r["topic"], "note": r["flag_note"], "q": json.loads(r["data"])} for r in rows]
    reports = [
        {**dict(r), "q": json.loads(r["data"])}
        for r in conn.execute(
            "SELECT p.id, p.question_id, p.note, p.ts, u.login, q.data FROM reports p"
            " JOIN questions q ON q.id=p.question_id LEFT JOIN users u ON u.id=p.user_id"
            " WHERE p.resolved=0 ORDER BY p.id DESC"
        )
    ]
    return render(request, "flagged.html", items=items, reports=reports)


# ---------- импорт (админ) ----------


@app.get("/import")
def import_page(request: Request, _: User = Depends(admin_user)):
    return render(request, "import.html", report=last_sync, text="", source="scan")


@app.post("/import")
async def import_post(request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    form = await request.form()
    text = str(form.get("text", ""))
    report = (
        importer.import_text(conn, text) if text.strip() else importer.Report(errors=["Пусто: вставь YAML с вопросами"])
    )
    # при ошибках оставляем текст в поле, чтобы можно было поправить
    return render(request, "import.html", report=report, text=text if report.errors else "", source="paste")


@app.post("/import/rescan")
def import_rescan(request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    global last_sync
    last_sync = importer.sync_files(conn)
    return render(request, "import.html", report=last_sync, text="", source="scan")


# ---------- админка: пользователи, коды, батчи, стирание ----------


@app.get("/admin")
def admin_page(
    request: Request,
    temp: str = "",
    temp_login: str = "",
    _: User = Depends(admin_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    users = conn.execute(
        "SELECT u.id, u.login, u.is_admin, u.active, u.invite_code, u.created_at,"
        " (SELECT COUNT(*) FROM reviews r WHERE r.user_id=u.id) n,"
        " (SELECT MAX(ts) FROM reviews r WHERE r.user_id=u.id) last"
        " FROM users u ORDER BY u.id"
    ).fetchall()
    invites = conn.execute("SELECT * FROM invites ORDER BY created_at DESC").fetchall()
    return render(
        request, "admin.html", users=users, invites=invites, now=iso(utcnow()), temp=temp, temp_login=temp_login
    )


@app.post("/admin/invites")
async def admin_invite_create(
    request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    form = await request.form()
    try:
        max_uses = int(form.get("max_uses") or 10)
        days = int(form.get("days") or 14)
    except ValueError:
        raise HTTPException(400, "Число регистраций и срок — целые числа") from None
    try:
        auth.create_invite(conn, max_uses, days, str(form.get("code", "")))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "Такой код уже есть") from None
    return redirect("/admin")


@app.post("/admin/invites/{code}/off")
def admin_invite_off(code: str, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("UPDATE invites SET active=0 WHERE code=?", (code,))
    return redirect("/admin")


@app.post("/admin/users/{uid}/active")
async def admin_user_active(
    request: Request, uid: int, me: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    if uid == me.id:
        raise HTTPException(400, "Себя отключить нельзя")
    form = await request.form()
    auth.set_active(conn, uid, form.get("active") == "1")
    return redirect("/admin")


@app.post("/admin/users/{uid}/reset")
def admin_user_reset(uid: int, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT login FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    temp = secrets.token_urlsafe(9)
    auth.set_password(conn, uid, temp)
    return redirect(f"/admin?temp={quote(temp)}&temp_login={quote(row['login'])}")


@app.get("/admin/export.jsonl")
def admin_export(_: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    """Ответы на открытые вопросы и карточки (текст, проверка модели, итоговая оценка) для оценки качества проверки.
    Пользователи обезличены: вместо логина номер."""
    rows = conn.execute(
        "SELECT r.id, r.user_id, r.question_id, r.ts, r.rating, r.score, r.answer, q.type"
        " FROM reviews r JOIN questions q ON q.id=r.question_id WHERE q.type IN ('open','card') ORDER BY r.id"
    ).fetchall()
    lines = []
    for r in rows:
        a = json.loads(r["answer"] or "{}")
        if not (a.get("text") or "").strip():
            continue
        lines.append(
            json.dumps(
                {
                    "review_id": r["id"],
                    "user": r["user_id"],
                    "question_id": r["question_id"],
                    "type": r["type"],
                    "ts": r["ts"],
                    "text": a.get("text"),
                    "llm": a.get("llm"),
                    "rubric_marked": a.get("rubric"),
                    "rating": r["rating"],
                    "score": r["score"],
                },
                ensure_ascii=False,
            )
        )
    return PlainTextResponse(
        "\n".join(lines) + ("\n" if lines else ""),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="answers.jsonl"'},
    )


@app.get("/admin/batches")
def admin_batches(
    request: Request, saved: int = 0, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    return render(request, "admin_batches.html", batches=importer.batches(conn), saved=bool(saved))


@app.post("/admin/batches")
async def admin_batches_save(
    request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    form = await request.form()
    importer.set_published(conn, {str(x) for x in form.getlist("published")})
    return redirect("/admin/batches?saved=1")


def _parse_ids(text: str) -> list[str]:
    return [x for x in text.replace(",", " ").split() if x]


@app.get("/admin/delete")
def admin_delete_page(
    request: Request, source: str = "", _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    ids = ""
    if source:
        ids = "\n".join(r[0] for r in conn.execute("SELECT id FROM questions WHERE source=? ORDER BY id", (source,)))
    return render(request, "admin_delete.html", ids=ids, found=None, missing=[], n_reviews=0, done=None, error="")


@app.post("/admin/delete")
async def admin_delete_post(
    request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    """Без confirm — показываем, что будет стёрто; с confirm=1 — стираем."""
    form = await request.form()
    text = str(form.get("ids", ""))
    ids = _parse_ids(text)
    if form.get("confirm") == "1":
        try:
            gone = importer.delete_questions(conn, ids)
        except ValueError as e:
            return render(
                request, "admin_delete.html", ids=text, found=None, missing=[], n_reviews=0, done=None, error=str(e)
            )
        llm.reset_glossary_cache()
        return render(request, "admin_delete.html", ids="", found=None, missing=[], n_reviews=0, done=gone, error="")
    found, missing, n_reviews = importer.find_for_delete(conn, ids)
    return render(
        request, "admin_delete.html", ids=text, found=found, missing=missing, n_reviews=n_reviews, done=None, error=""
    )


# ---------- настройки ----------


@app.get("/settings")
def settings_page(
    request: Request, saved: int = 0, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    return render(request, "settings.html", saved=bool(saved), error="", **_prefs_ctx(conn, user))


@app.post("/settings")
async def settings_save(
    request: Request, user: User = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
):
    err = await _save_prefs(request, conn, user)
    if err:
        return render(request, "settings.html", saved=False, error=err, **_prefs_ctx(conn, user))
    return redirect("/settings?saved=1")


@app.get("/admin/llm")
def admin_llm_page(
    request: Request, saved: int = 0, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)
):
    return render(
        request,
        "admin_llm.html",
        saved=bool(saved),
        llm_cfg=settings.llm_cfg(conn),
        key_set=llm.enabled(),
        spend=llm.month_spend(conn),
        daily_limit=config.USER_DAILY_LLM_LIMIT,
    )


@app.post("/settings/llm")
async def settings_llm(request: Request, _: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    form = await request.form()
    try:
        limit = float(str(form.get("monthly_limit", "")).replace(",", "."))
    except ValueError:
        limit = None
    settings.set_llm_cfg(
        conn,
        stt_model=str(form.get("stt_model", "")),
        grader_model=str(form.get("grader_model", "")),
        monthly_limit=limit,
        deny_collection=form.get("deny_collection") == "on",
    )
    return redirect("/admin/llm?saved=1")


@app.post("/settings/llm/test")
async def settings_llm_test(_: User = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    return await llm.ping(conn)
