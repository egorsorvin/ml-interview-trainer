"""Нагрузочный тест: копия сервиса с временной базой, заглушка вместо OpenRouter, отдельный генератор запросов.

На сервере запускается через loadtest/server.sh (ограничения процессора и памяти, автоматическая остановка).

    python loadtest/run.py prepare DIR            # временная база: 50 пользователей с начатыми сессиями
    python loadtest/run.py load DIR KIND RATES    # KIND: pages | grade, RATES через запятую; печатает JSON по ступеням
    python loadtest/run.py plot                   # график по loadtest/results.json

Запросы идут с заданной частотой независимо от того, успевает ли сервис отвечать (открытая модель нагрузки).
"""

import asyncio
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = os.environ.get("LOAD_URL", "http://127.0.0.1:8093")
CGROUP = Path("/sys/fs/cgroup/system.slice/trainer-load-app.service")
USERS, SECONDS, TIMEOUT = 50, 20, 30.0
P95_LIMIT = {"pages": 1.0, "grade": 10.0}  # требования к p95, с; при превышении следующие ступени не запускаются
GUARD = ("xray", "hysteria-server@nl", "hysteria-server@ee", "ml-trainer")  # соседи по серверу: упал хоть один — стоп
MIN_FREE_MB = 400


def prepare(data: Path) -> None:
    os.environ |= {"TRAINER_DATA": str(data), "TRAINER_QUESTIONS": str(ROOT / "questions"), "TRAINER_AUTH": "1"}
    sys.path.insert(0, str(ROOT))
    from app import auth, importer, planner, settings
    from app.db import db, init_db

    init_db()
    tokens, sessions = [], []
    with db() as conn:
        importer.sync_files(conn)
        importer.set_published(conn, {b["source"] for b in importer.batches(conn)})
        settings.set_llm_cfg(conn, monthly_limit=0)
        for i in range(USERS):
            uid = auth.create_user(conn, f"load{i}", "load-password", is_admin=i == 0)
            settings.set_onboarded(conn, uid)
            tokens.append(auth.issue_token(conn, uid))
            sid = planner.create_session(conn, auth.User(uid, f"load{i}", i == 0), "daily", None, None, None)
            sessions.append(f"/s/{sid}")
        qids = [r[0] for r in conn.execute("SELECT id FROM questions WHERE type='open' AND active=1")]
    (data / "ctx.json").write_text(json.dumps({"tokens": tokens, "sessions": sessions, "qids": qids}))


def cpu_seconds() -> float:
    return int((CGROUP / "cpu.stat").read_text().split()[1]) / 1e6


def safe() -> str | None:
    """Причина остановить тест или None."""
    for s in GUARD:
        if subprocess.run(["systemctl", "is-active", "--quiet", s]).returncode:
            return f"служба {s} не активна"
    free = int(
        next(x for x in Path("/proc/meminfo").read_text().splitlines() if x.startswith("MemAvailable")).split()[1]
    )
    return f"свободно {free // 1024} МБ памяти" if free < MIN_FREE_MB * 1024 else None


def pct(values: list[float], q: float) -> float | None:
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))], 3) if v else None


async def step(client, kind: str, rate: int, ctx: dict) -> dict:
    answer = (ROOT / "loadtest" / "answer.txt").read_text(encoding="utf-8")
    lat, errors, rejected = [], {}, 0

    async def one() -> None:
        nonlocal rejected
        i = random.randrange(USERS)
        head = {"Authorization": f"Bearer {ctx['tokens'][i]}"}
        t0 = time.perf_counter()
        try:
            if kind == "grade":
                body = {"question_id": random.choice(ctx["qids"]), "answer": answer}
                r = await client.post("/api/v1/grade", json=body, headers=head)
            else:  # смесь страниц: вопрос в сессии, главная, каталог
                path = random.choices([ctx["sessions"][i], "/", "/questions"], weights=[70, 20, 10])[0]
                r = await client.get(path, headers=head)
            ok, name = r.status_code == 200, str(r.status_code)
        except Exception as e:  # noqa: BLE001 — любой сбой считаем ошибкой запроса
            ok, name = False, type(e).__name__
        if name == "503":  # осознанный отказ при перегрузке
            rejected += 1
        elif ok:
            lat.append(time.perf_counter() - t0)
        else:
            errors[name] = errors.get(name, 0) + 1

    cpu0, t0, tasks = cpu_seconds(), time.perf_counter(), []
    for k in range(rate * SECONDS):
        await asyncio.sleep(max(0.0, t0 + k / rate - time.perf_counter()))
        tasks.append(asyncio.create_task(one()))
    sent_in = time.perf_counter() - t0
    cpu = (cpu_seconds() - cpu0) / sent_in
    await asyncio.gather(*tasks)
    return {
        "kind": kind,
        "rate": rate,
        "sent": len(tasks),
        "sent_rate": round(len(tasks) / sent_in, 1),
        "rejected": rejected,
        "errors": errors,
        "p50": pct(lat, 0.5),
        "p95": pct(lat, 0.95),
        "p99": pct(lat, 0.99),
        "cpu_core": round(cpu, 2),
        "mem_mb": int((CGROUP / "memory.current").read_text()) // 2**20,
    }


async def load(data: Path, kind: str, rates: list[int]) -> None:
    import httpx

    random.seed(0)
    ctx = json.loads((data / "ctx.json").read_text())
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=BASE, timeout=TIMEOUT, limits=limits, verify=False) as client:
        for _ in range(60):
            try:
                if (await client.get("/health")).status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(1)
        for _ in range(10):  # прогрев
            await client.get("/", headers={"Authorization": f"Bearer {ctx['tokens'][0]}"})
        for rate in rates:
            if stop := safe():
                print(json.dumps({"stop": stop}, ensure_ascii=False), flush=True)
                return
            row = await step(client, kind, rate, ctx)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            if row["errors"] or row["p95"] is None or row["p95"] > P95_LIMIT[kind]:
                return  # предел найден
            await asyncio.sleep(3)


def plot() -> None:
    import matplotlib.pyplot as plt

    rows = json.loads((ROOT / "loadtest" / "results.json").read_text(encoding="utf-8"))
    fig, axes = plt.subplots(1, 2, figsize=(11, 3.8))
    for ax, kind, title in ((axes[0], "pages", "Страницы"), (axes[1], "grade", "Проверка ответа (вместе с моделью)")):
        # ступени, где генератор не успевал слать запросы, не показываем: это предел генератора, а не сервиса
        part = [r for r in rows if r["kind"] == kind and r["p95"] and r["sent_rate"] > 0.9 * r["rate"]]
        for q, color in (("p50", "#3b7dd8"), ("p95", "#d8663b")):
            ax.plot([r["rate"] for r in part], [r[q] for r in part], "o-", color=color, label=q)
        ax.axhline(P95_LIMIT[kind], color="#999", lw=1, label=f"требование к p95: {P95_LIMIT[kind]:g} с")
        ax.set(title=title, xlabel="запросов в секунду", ylabel="время ответа, с", ylim=(0, P95_LIMIT[kind] * 2.2))
        ax.grid(alpha=0.3)
        ax.legend(fontsize=8)
    fig.tight_layout()
    out = ROOT / "docs" / "img" / "loadtest.png"
    out.parent.mkdir(exist_ok=True)
    fig.savefig(out, dpi=130)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "prepare":
        prepare(Path(sys.argv[2]))
    elif cmd == "load":
        asyncio.run(load(Path(sys.argv[2]), sys.argv[3], [int(x) for x in sys.argv[4].split(",")]))
    else:
        plot()
