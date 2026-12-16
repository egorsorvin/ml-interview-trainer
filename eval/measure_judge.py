"""Замеры судьи по правилу выбора из 2.1: F1, цена, задержка, стабильность, доля цитат. Только часть для подбора.

    python eval/measure_judge.py run      # запросы к модели, пишет eval/main/measure.jsonl (досчитывает недостающее)
    python eval/measure_judge.py report   # таблица по сохранённым ответам

v2 = v1 + дословная цитата для каждого засчитанного тезиса. 50 ответов проверяются трижды каждым вариантом
(стабильность), v2 — ещё по одному разу на остальных ответах части для подбора (F1 на тех же данных, что у v0 и v1).
"""

import asyncio
import random
import re
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

import compare  # noqa: E402
import generate as g  # noqa: E402
import judge_v1 as j1  # noqa: E402

from app import llm  # noqa: E402

OUT = ROOT / "eval" / "main" / "measure.jsonl"
N_STABLE, RUNS, PARALLEL = 50, 3, 12

QUOTE = """

В каждый элемент points добавь поле "quote": для hit и partial — дословный непрерывный фрагмент из <user_answer> \
(от 3 до 15 слов, без изменений и пропусков), который подтверждает вердикт; для miss — пустая строка."""

PROMPTS = {"v0": llm.SYSTEM_PROMPT, "v1": llm.SYSTEM_PROMPT + j1.RULE, "v2": llm.SYSTEM_PROMPT + j1.RULE + QUOTE}


def norm(s: str) -> str:
    return " ".join(re.findall(r"\w+", s.lower()))


def tuning_answers() -> list[dict]:
    """Ответы части для подбора из основного и пробного наборов, с правильными вердиктами."""
    dev, _ = compare.split_main(compare.load(compare.TRIAL), compare.load(compare.MAIN))
    by_card: dict[str, dict] = {}
    for r in dev:
        a = by_card.setdefault(r["card_id"], {k: r[k] for k in ("card_id", "question_id", "answer")} | {"truth": []})
        a["truth"].append(r["truth"])
    return [by_card[c] for c in sorted(by_card)]


async def run() -> None:
    bank = g.load_questions()
    answers = tuning_answers()
    stable = random.Random(compare.SEED).sample(answers, N_STABLE)
    ids = {a["card_id"] for a in stable}
    tasks = [(v, n, a) for a in stable for v in PROMPTS for n in range(RUNS)]
    tasks += [("v2", 0, a) for a in answers if a["card_id"] not in ids]
    done = {(r["variant"], r["run"], r["card_id"]) for r in g.read_jsonl(OUT) if r["ok"]} if OUT.exists() else set()
    tasks = [t for t in tasks if (t[0], t[1], t[2]["card_id"]) not in done]
    random.Random(1).shuffle(tasks)  # варианты вперемешку, чтобы задержка не зависела от времени запуска
    print("запросов:", len(tasks), flush=True)
    sem = asyncio.Semaphore(PARALLEL)

    async def one(variant: str, n: int, a: dict) -> None:
        q = bank[a["question_id"]]
        qd = {"id": q.id, "question": q.question, "answer": q.answer, "rubric": q.rubric}
        messages = [
            {"role": "system", "content": PROMPTS[variant]},
            {"role": "user", "content": llm._build_user_message(qd, a["answer"])},
        ]
        row = {"variant": variant, "run": n, "card_id": a["card_id"]}
        async with sem:
            t0 = time.perf_counter()
            try:
                content, cost, _ = await llm._chat(messages, g.JUDGE_MODEL)
                row |= {"seconds": round(time.perf_counter() - t0, 2), "cost": cost}
                out = llm._parse_grade(content, qd)
                row |= {"ok": True, "statuses": [p.status for p in out.points]}
                if variant == "v2":
                    row["quotes"] = [str(p.get("quote") or "") for p in llm._extract_json(content)["points"]]
            except Exception as e:  # noqa: BLE001 — сбой сохраняем как результат
                row |= {"ok": False, "error": str(e)[:200]}
        g.append_jsonl(OUT, row)

    await asyncio.gather(*(one(*t) for t in tasks))


def report() -> list[dict]:
    answers = {a["card_id"]: a for a in tuning_answers()}
    last = {(r["variant"], r["run"], r["card_id"]): r for r in g.read_jsonl(OUT)}
    rows = [r for r in last.values() if r["ok"]]
    saved = [r for r in compare.load(compare.TRIAL) + compare.load(compare.MAIN) if r["card_id"] in answers]
    table = []
    for v in PROMPTS:
        mine = [r for r in rows if r["variant"] == v]
        if v == "v2":
            once = [r for r in mine if r["run"] == 0]
            truth = [t for r in once for t in answers[r["card_id"]]["truth"]]
            pred = [s for r in once for s in r["statuses"]]
        else:
            truth, pred = [r["truth"] for r in saved], [r[f"judge_{v}"] for r in saved]
        f1 = compare.f1_score(truth, pred, labels=compare.LABELS, average=None, zero_division=0)
        runs: dict[str, list] = {}
        for r in mine:
            runs.setdefault(r["card_id"], []).append(r["statuses"])
        same = [len(set(x)) == 1 for st in runs.values() if len(st) == RUNS for x in zip(*st, strict=True)]
        quotes = [
            norm(q) != "" and norm(q) in norm(answers[r["card_id"]]["answer"])
            for r in mine
            for s, q in zip(r["statuses"], r.get("quotes", []), strict=False)
            if s != "miss"
        ]
        table.append(
            {
                "вариант": v,
                "тезисов": len(truth),
                "macro-F1": round(float(np.mean(f1)), 3),
                "F1 раскрыт / частично / не раскрыт": " / ".join(f"{x:.2f}" for x in f1),
                "цена за проверку, $": round(float(np.mean([r["cost"] for r in mine])), 5),
                "задержка p50 / p95, с": "{:.1f} / {:.1f}".format(
                    *np.percentile([r["seconds"] for r in mine], [50, 95])
                ),
                "стабильность (3 из 3)": round(float(np.mean(same)), 3),
                "цитаты найдены": round(float(np.mean(quotes)), 3) if quotes else None,
                "сбоев": sum(1 for r in last.values() if r["variant"] == v and not r["ok"]),
            }
        )
    return table


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        asyncio.run(run())
    for t in report():
        print(t)
