"""Аккаунты: вход, регистрация по коду, права админа, публикация батчей, раздельная история, стирание, миграция."""

import json
import re
import sqlite3

import pytest
from conftest import _tmp
from fastapi.testclient import TestClient

from app import auth, config, importer
from app.db import db, init_db
from app.main import app

ADMIN_PW = "admin-password-1"


@pytest.fixture(scope="module", autouse=True)
def auth_on():
    old = config.AUTH
    config.AUTH = True
    with TestClient(app):  # создать таблицы
        pass
    with db() as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            auth.create_user(conn, "boss", ADMIN_PW, is_admin=True)
    yield
    config.AUTH = old


def _client(login=None, password=None):
    c = TestClient(app)
    c.__enter__()
    if login:
        r = c.post("/login", data={"login": login, "password": password}, follow_redirects=False)
        assert r.status_code == 303, r.text
    return c


def _register(c, code, login, password="user-password-1", consent=True):
    data = {"code": code, "login": login, "password": password, "password2": password}
    if consent:
        data["consent"] = "on"
    return c.post("/register", data=data, follow_redirects=False)


def _invite(admin, code, max_uses=2):
    assert admin.post("/admin/invites", data={"code": code, "max_uses": max_uses, "days": 7}).status_code == 200


def test_anonymous_is_redirected_to_login():
    c = _client()
    r = c.get("/questions", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=/questions")
    assert c.post("/api/transcribe", content=b"x").status_code == 401
    assert c.get("/static/style.css").status_code == 200
    bad = c.post("/login", data={"login": "boss", "password": "wrong"})
    assert "Неверный логин" in bad.text


def test_register_by_invite_code_and_limits():
    admin = _client("boss", ADMIN_PW)
    _invite(admin, "team-a", max_uses=1)
    c = _client()
    assert "не подошёл" in _register(c, "nope", "u-wrong").text
    assert "согласие" in _register(c, "team-a", "u-a", consent=False).text
    r = _register(c, "team-a", "u-a")
    assert r.status_code == 303 and r.headers["location"] == "/welcome"
    assert c.get("/").status_code == 200
    # код на одну регистрацию исчерпан
    assert "не подошёл" in _register(_client(), "team-a", "u-a2").text
    # занятый логин (регистр не важен)
    _invite(admin, "team-b")
    assert "занят" in _register(_client(), "team-b", "U-A").text
    # отключённый код
    admin.post("/admin/invites/team-b/off")
    assert "не подошёл" in _register(_client(), "team-b", "u-b").text


def test_user_cannot_use_admin_pages():
    admin = _client("boss", ADMIN_PW)
    _invite(admin, "team-c")
    u = _client()
    _register(u, "team-c", "u-c")
    for path in ("/import", "/admin", "/admin/batches", "/admin/delete", "/flagged", "/admin/export.jsonl"):
        assert u.get(path).status_code == 403, path
    assert u.post("/import", data={"text": "- x"}).status_code == 403
    assert u.post("/admin/delete", data={"ids": "demo-la-eig-001", "confirm": "1"}).status_code == 403
    assert u.post("/settings/llm", data={"monthly_limit": "999"}).status_code == 403
    home = u.get("/").text
    assert 'href="/import"' not in home and 'href="/admin"' not in home


def test_publication_by_batch_and_separate_history():
    admin = _client("boss", ADMIN_PW)
    batch = (
        "- {id: pub-001, topic: pub/a, type: card, question: опубликованный вопрос, answer: a}\n"
        "- {id: pub-002, topic: pub/a, type: card, question: второй вопрос, answer: a}\n"
    )
    assert "новых <b>2</b>" in admin.post("/import", data={"text": batch}).text
    with db() as conn:
        source = conn.execute("SELECT source FROM questions WHERE id='pub-001'").fetchone()[0]

    _invite(admin, "team-d")
    u = _client()
    _register(u, "team-d", "u-d")
    assert u.get("/q/pub-001").status_code == 404  # новый батч не опубликован
    assert "pub-001" not in u.get("/questions?topic=pub").text
    assert u.get("/start?mode=topic&topic=pub", follow_redirects=False).headers["location"] == "/?empty=1"

    r = admin.post("/admin/batches", data={"published": [source]}, follow_redirects=False)
    assert r.status_code == 303
    assert source in admin.get("/admin/batches").text
    assert "pub-001" in u.get("/questions?topic=pub").text

    # пользователь отвечает: у него своя история, у админа её нет
    r = u.get("/start?mode=topic&topic=pub", follow_redirects=False)
    sid = int(re.search(r"/s/(\d+)", r.headers["location"]).group(1))
    qid = re.search(r'name="qid" value="([^"]+)"', u.get(f"/s/{sid}").text).group(1)
    r = u.post(f"/s/{sid}/answer", data={"qid": qid, "rating": "3", "text": "мой ответ"}, follow_redirects=False)
    rid = r.headers["location"]
    assert u.get(rid).status_code == 200
    assert admin.get(rid).status_code == 404  # чужой ответ не открыть
    assert admin.get(f"/s/{sid}").status_code == 404  # и чужую сессию
    with db() as conn:
        uid = conn.execute("SELECT id FROM users WHERE login='u-d'").fetchone()[0]
        assert (
            conn.execute("SELECT COUNT(*) FROM cards WHERE user_id=? AND question_id=?", (uid, qid)).fetchone()[0] == 1
        )
        assert conn.execute("SELECT COUNT(*) FROM cards WHERE user_id=1 AND question_id=?", (qid,)).fetchone()[0] == 0
    assert "Повторений: 1" in u.get(f"/q/{qid}").text
    assert "Ещё не отвечал" in admin.get(f"/q/{qid}").text
    export = admin.get("/admin/export.jsonl").text.strip().splitlines()
    assert any(json.loads(x)["text"] == "мой ответ" and json.loads(x)["user"] == uid for x in export)

    # снятие с публикации прячет батч снова
    admin.post("/admin/batches", data={})
    assert u.get(f"/q/{qid}").status_code == 404


def test_delete_questions_from_file_and_db():
    admin = _client("boss", ADMIN_PW)
    batch = (
        "- id: del-001\n  topic: del/a\n  type: card\n  question: стереть\n  answer: a\n"
        "- id: del-002\n  topic: del/a\n  type: card\n  question: оставить\n  answer: a\n"
        "- id: del-003\n  topic: del/a\n  type: card\n  question: стереть тоже\n  answer: a\n"
    )
    admin.post("/import", data={"text": batch})
    with db() as conn:
        source = conn.execute("SELECT source FROM questions WHERE id='del-001'").fetchone()[0]
    r = admin.get("/start?mode=topic&topic=del", follow_redirects=False)
    sid = int(re.search(r"/s/(\d+)", r.headers["location"]).group(1))

    preview = admin.post("/admin/delete", data={"ids": "del-001, del-003 no-such-id"}).text
    assert "Будет стёрто вопросов: <b>2</b>" in preview and "no-such-id" in preview
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM questions WHERE id LIKE 'del-%'").fetchone()[0] == 3  # ещё не стёрто

    done = admin.post("/admin/delete", data={"ids": "del-001 del-003", "confirm": "1"}).text
    assert "Стёрто вопросов: 2" in done
    text = (config.QUESTIONS_DIR / source).read_text(encoding="utf-8")
    assert "del-002" in text and "del-001" not in text and "del-003" not in text
    with db() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM questions WHERE id LIKE 'del-%'")] == ["del-002"]
        items = json.loads(conn.execute("SELECT items FROM sessions WHERE id=?", (sid,)).fetchone()[0])
    assert [i[0] for i in items] == ["del-002"]
    assert admin.get(f"/s/{sid}").status_code == 200
    # пересканирование файлов стёртое не возвращает
    admin.post("/import/rescan")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM questions WHERE id='del-001'").fetchone()[0] == 0

    # последний вопрос файла — файл удаляется целиком
    admin.post("/admin/delete", data={"ids": "del-002", "confirm": "1"})
    assert not (config.QUESTIONS_DIR / source).exists()


def test_cut_items_keeps_other_text():
    text = "# шапка\n- id: a\n  topic: t/x\n  answer: |-\n    - не элемент\n- topic: t/y\n  id: b\n  type: card\n"
    assert importer._cut_items(text, {"b"}) == "# шапка\n- id: a\n  topic: t/x\n  answer: |-\n    - не элемент\n"
    assert importer._cut_items(text, {"a"}) == "# шапка\n- topic: t/y\n  id: b\n  type: card\n"


def test_password_change_and_admin_reset():
    admin = _client("boss", ADMIN_PW)
    _invite(admin, "team-e")
    u = _client()
    _register(u, "team-e", "u-e")
    assert "неверный" in u.post("/account/password", data={"current": "bad", "new": "new-password-1"}).text
    r = u.post(
        "/account/password", data={"current": "user-password-1", "new": "new-password-1"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert u.get("/account?saved=1").status_code == 200  # новый токен выдан, вход сохранён
    _client("u-e", "new-password-1")

    with db() as conn:
        uid = conn.execute("SELECT id FROM users WHERE login='u-e'").fetchone()[0]
    r = admin.post(f"/admin/users/{uid}/reset", follow_redirects=False)
    temp = re.search(r"temp=([^&]+)", r.headers["location"]).group(1)
    assert u.get("/", follow_redirects=False).status_code == 303  # старые входы сброшены
    _client("u-e", temp)

    admin.post(f"/admin/users/{uid}/active", data={"active": "0"})
    assert "Неверный логин" in _client().post("/login", data={"login": "u-e", "password": temp}).text


def test_migration_of_a_database_without_accounts(tmp_path, monkeypatch):
    """Старая база (до аккаунтов): история, расписание и личные настройки переходят админу (id 1)."""
    old = sqlite3.connect(tmp_path / "trainer.db")
    old.executescript(
        """
        CREATE TABLE questions(id TEXT PRIMARY KEY, topic TEXT NOT NULL, type TEXT NOT NULL,
            difficulty INTEGER NOT NULL DEFAULT 2, tags TEXT NOT NULL DEFAULT '[]', data TEXT NOT NULL,
            hash TEXT NOT NULL, source TEXT, active INTEGER NOT NULL DEFAULT 1, flagged INTEGER NOT NULL DEFAULT 0,
            flag_note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE cards(question_id TEXT PRIMARY KEY REFERENCES questions(id), fsrs TEXT NOT NULL, due TEXT NOT NULL,
            reps INTEGER NOT NULL DEFAULT 0, lapses INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_review TEXT);
        CREATE INDEX ix_cards_due ON cards(due);
        CREATE TABLE reviews(id INTEGER PRIMARY KEY AUTOINCREMENT, question_id TEXT NOT NULL, session_id INTEGER,
            ts TEXT NOT NULL, rating INTEGER NOT NULL, score REAL NOT NULL, scheduled INTEGER NOT NULL, next_due TEXT,
            time_ms INTEGER, answer TEXT);
        CREATE TABLE api_calls(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL,
            model TEXT NOT NULL, cost REAL NOT NULL DEFAULT 0, estimated INTEGER NOT NULL DEFAULT 0, session_id INTEGER,
            question_id TEXT, detail TEXT);
        CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, topic TEXT, tag TEXT,
            items TEXT NOT NULL, idx INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
        INSERT INTO questions VALUES('q1','a/b','card',2,'[]','{}','h','f.yaml',1,0,NULL,'t','t');
        INSERT INTO cards VALUES('q1','{}','2026-01-01T00:00:00Z',3,1,'2025-12-01T00:00:00Z',NULL);
        INSERT INTO reviews(question_id, session_id, ts, rating, score, scheduled) VALUES('q1',1,'t',3,1,1);
        INSERT INTO sessions(mode, items, created_at) VALUES('daily','[]','t');
        INSERT INTO api_calls(ts, kind, model, cost) VALUES('t','grade','m',0.01);
        INSERT INTO settings VALUES('paused_topics','["a"]'), ('llm','{"monthly_limit": 3}');
        """
    )
    old.commit()
    old.close()
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "trainer.db")
    init_db()
    init_db()  # повторный запуск ничего не ломает
    with db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT user_id, question_id, reps FROM cards")] == [(1, "q1", 3)]
        assert conn.execute("SELECT user_id FROM reviews").fetchone()[0] == 1
        assert conn.execute("SELECT user_id FROM sessions").fetchone()[0] == 1
        assert conn.execute("SELECT user_id FROM api_calls").fetchone()[0] == 1
        assert (
            conn.execute("SELECT value FROM user_settings WHERE user_id=1 AND key='paused_topics'").fetchone()[0]
            == '["a"]'
        )
        assert [r[0] for r in conn.execute("SELECT key FROM settings")] == ["llm"]
    assert list(tmp_path.glob("trainer-before-accounts-*.db"))  # копия до миграции
    assert _tmp  # общая временная папка тестов не задета


def test_welcome_and_error_reports():
    admin = _client("boss", ADMIN_PW)
    with db() as conn:
        src = conn.execute("SELECT source FROM questions WHERE active=1 AND flagged=0 LIMIT 1").fetchone()[0]
    admin.post("/admin/batches", data={"published": [src]})  # пользователю должно быть что выбрать
    _invite(admin, "team-w")
    u = _client()
    assert _register(u, "team-w", "u-w").headers["location"] == "/welcome"
    assert u.get("/", follow_redirects=False).headers["location"] == "/welcome"  # пока не настроил — на настройку
    assert "Выбери хотя бы одну тему" in u.post("/welcome", data={"pace": "normal", "daily": "10"}).text
    with db() as conn:
        some = conn.execute("SELECT topic FROM questions WHERE source=?", (src,)).fetchone()[0].split("/")[0]
    r = u.post("/welcome", data={"enabled": [some], "pace": "intensive", "daily": "10"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    assert "из 10" in u.get("/").text
    page = u.get("/settings").text
    assert 'value="intensive" checked' in page and "Модель" not in page and "OpenRouter" not in page

    # сообщение об ошибке: вопрос остаётся у всех, админ видит сообщение
    with db() as conn:
        qid = conn.execute("SELECT id FROM questions WHERE source=? AND active=1 LIMIT 1", (src,)).fetchone()[0]
    r = u.post(f"/q/{qid}/report", data={"note": "в ответе опечатка", "next": f"/q/{qid}"}, follow_redirects=False)
    assert r.headers["location"] == f"/q/{qid}?reported=1"
    assert "сообщение отправлено" in u.get(r.headers["location"]).text
    assert u.get(f"/q/{qid}").status_code == 200
    assert "в ответе опечатка" in admin.get("/flagged").text
    with db() as conn:
        rid = conn.execute("SELECT id FROM reports WHERE question_id=?", (qid,)).fetchone()[0]
        assert conn.execute("SELECT flagged FROM questions WHERE id=?", (qid,)).fetchone()[0] == 0
    admin.post(f"/reports/{rid}/resolve")
    assert "в ответе опечатка" not in admin.get("/flagged").text


def test_inference_api(monkeypatch):
    from app import llm

    c = TestClient(app)
    h = c.get("/health")
    assert h.status_code == 200 and h.json()["db"] is True
    with db() as conn:
        row = conn.execute("SELECT id, data FROM questions WHERE type='open' AND active=1 LIMIT 1").fetchone()
    qid, rubric = row["id"], json.loads(row["data"])["rubric"]
    body = {"question_id": qid, "answer": "Сначала проверю данные, затем метрику."}
    assert c.post("/api/v1/grade", json=body).status_code == 401
    assert c.post("/api/v1/token", json={"login": "boss", "password": "wrong"}).status_code == 401
    token = c.post("/api/v1/token", json={"login": "boss", "password": ADMIN_PW}).json()["token"]
    head = {"Authorization": f"Bearer {token}"}
    assert qid in [q["id"] for q in c.get("/api/v1/questions", headers=head).json()]

    async def fake_chat(messages, model, max_tokens=1800):
        assert "quote" in messages[0]["content"]
        points = [
            {"status": "hit", "quote": "сначала проверю данные"},
            {"status": "partial", "quote": "такого в ответе нет"},
        ]
        points += [{"status": "miss", "quote": "лишнее"}] * (len(rubric) - 2)
        return json.dumps({"points": points, "feedback": "ок"}), 0.0, False

    monkeypatch.setattr(llm, "_chat", fake_chat)
    r = c.post("/api/v1/grade", json=body, headers=head).json()
    assert [p["quote"] for p in r["points"]] == ["сначала проверю данные"] + [""] * (len(rubric) - 1)
    assert r["fraction"] == round(1.5 / len(rubric), 4) and r["seconds"] >= 0
    assert c.post("/api/v1/grade", json=body | {"question_id": "нет"}, headers=head).status_code == 404


def test_overload_is_rejected_not_queued(monkeypatch):
    from app import llm

    monkeypatch.setattr(config, "openrouter_key", lambda: "test")
    monkeypatch.setattr(config, "MAX_LLM_IN_FLIGHT", 0)
    c = TestClient(app)
    token = c.post("/api/v1/token", json={"login": "boss", "password": ADMIN_PW}).json()["token"]
    with db() as conn:
        qid = conn.execute("SELECT id FROM questions WHERE type='open' AND active=1 LIMIT 1").fetchone()[0]
    r = c.post(
        "/api/v1/grade", json={"question_id": qid, "answer": "ответ"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 503 and r.headers["retry-after"] == "5" and llm._in_flight == 0
