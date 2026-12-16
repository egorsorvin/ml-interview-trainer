import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    type TEXT NOT NULL,
    difficulty INTEGER NOT NULL DEFAULT 2,
    tags TEXT NOT NULL DEFAULT '[]',
    data TEXT NOT NULL,
    hash TEXT NOT NULL,
    source TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    flagged INTEGER NOT NULL DEFAULT 0,
    flag_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_questions_topic ON questions(topic);

CREATE TABLE IF NOT EXISTS cards(
    user_id INTEGER NOT NULL,
    question_id TEXT NOT NULL REFERENCES questions(id),
    fsrs TEXT NOT NULL,
    due TEXT NOT NULL,
    reps INTEGER NOT NULL DEFAULT 0,
    lapses INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_review TEXT,
    PRIMARY KEY(user_id, question_id)
);
CREATE INDEX IF NOT EXISTS ix_cards_due ON cards(user_id, due);

CREATE TABLE IF NOT EXISTS reviews(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    session_id INTEGER,
    ts TEXT NOT NULL,
    rating INTEGER NOT NULL,          -- 1 Again, 2 Hard, 3 Good, 4 Easy
    score REAL NOT NULL,              -- 0 / 0.5 / 1 для статистики
    scheduled INTEGER NOT NULL,       -- 1 = обновил расписание FSRS
    next_due TEXT,
    time_ms INTEGER,
    answer TEXT
);
CREATE INDEX IF NOT EXISTS ix_reviews_q ON reviews(question_id);
CREATE INDEX IF NOT EXISTS ix_reviews_ts ON reviews(ts);
CREATE INDEX IF NOT EXISTS ix_reviews_user ON reviews(user_id, question_id);

-- обращения к платным API (распознавание речи и проверка ответов): учёт расходов + сохранённые результаты проверки
CREATE TABLE IF NOT EXISTS api_calls(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    user_id INTEGER,
    kind TEXT NOT NULL,               -- 'stt' | 'grade'
    model TEXT NOT NULL,
    cost REAL NOT NULL DEFAULT 0,     -- USD
    estimated INTEGER NOT NULL DEFAULT 0,
    session_id INTEGER,
    question_id TEXT,
    detail TEXT                       -- JSON: для 'grade' результат проверки, для 'stt' длительность и текст
);
CREATE INDEX IF NOT EXISTS ix_api_calls_ts ON api_calls(ts);

-- общие настройки (модели и лимит проверки); личные — в user_settings
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings(
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(user_id, key)
);

CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    login TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    invite_code TEXT,
    created_at TEXT NOT NULL
);

-- вход: в cookie лежит случайный токен, в базе только его sha256
CREATE TABLE IF NOT EXISTS auth_tokens(
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites(
    code TEXT PRIMARY KEY,
    max_uses INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- сообщения пользователей об ошибке в вопросе; вопрос при этом ни у кого не скрывается, решает админ
CREATE TABLE IF NOT EXISTS reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    note TEXT NOT NULL,
    ts TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0
);

-- батчи (файлы вопросов), которые видят обычные пользователи; админ видит всё
CREATE TABLE IF NOT EXISTS published_sources(
    source TEXT PRIMARY KEY,
    published_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    topic TEXT,
    tag TEXT,
    items TEXT NOT NULL,              -- JSON: [[question_id, is_retry], ...]
    idx INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Соединение живёт один запрос, но FastAPI открывает его в пуле потоков, а async-обработчик работает в другом.
    # autocommit (isolation_level=None): зависимость с yield закрывается уже ПОСЛЕ отправки ответа, и браузер
    # успел бы пойти по редиректу до коммита. Многошаговые записи делаем в явной транзакции — см. tx().
    conn = sqlite3.connect(config.DB_PATH, timeout=15, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection):
    """Атомарная группа записей."""
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def get_db():
    """FastAPI-зависимость."""
    with db() as conn:
        yield conn


ADMIN_ID = 1  # вся история, накопленная до появления аккаунтов, принадлежит первому (админскому) пользователю


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_to_users(conn: sqlite3.Connection) -> None:
    """База без аккаунтов → история, расписание и личные настройки переходят пользователю ADMIN_ID."""
    if "cards" in _tables(conn) and "user_id" not in _columns(conn, "cards"):
        conn.execute("ALTER TABLE cards RENAME TO cards_old")
        conn.execute("DROP INDEX IF EXISTS ix_cards_due")
    for table in ("reviews", "sessions", "api_calls"):
        if table in _tables(conn) and "user_id" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER NOT NULL DEFAULT {ADMIN_ID}")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def init_db() -> None:
    with db() as conn:
        tables = _tables(conn)
        if "cards" in tables and "user_id" not in _columns(conn, "cards"):
            backup = config.DATA_DIR / f"trainer-before-accounts-{utcnow():%Y%m%d-%H%M%S}.db"
            conn.execute("VACUUM INTO ?", (str(backup),))  # копия на случай, если миграция что-то испортит
            with tx(conn):
                _migrate_to_users(conn)
        conn.executescript(SCHEMA)
        with tx(conn):
            if "cards_old" in _tables(conn):
                conn.execute(
                    "INSERT INTO cards(user_id, question_id, fsrs, due, reps, lapses, created_at, last_review)"
                    f" SELECT {ADMIN_ID}, question_id, fsrs, due, reps, lapses, created_at, last_review FROM cards_old"
                )
                conn.execute("DROP TABLE cards_old")
            for key in ("paused_topics", "srs"):  # личные настройки уходят из общей таблицы
                row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                if row:
                    conn.execute(
                        "INSERT OR IGNORE INTO user_settings(user_id, key, value) VALUES(?,?,?)",
                        (ADMIN_ID, key, row[0]),
                    )
                    conn.execute("DELETE FROM settings WHERE key=?", (key,))


# --- время: в БД всё в UTC, формат сортируется как строка ---


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_month_start() -> str:
    """Начало текущего календарного месяца (локального) в UTC-строке."""
    now = datetime.now().astimezone()
    return iso(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))


def local_day_start(offset_days: int = 0) -> str:
    """Начало локального дня (с учётом сдвига) в UTC-строке."""
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=offset_days)
    return iso(start)
