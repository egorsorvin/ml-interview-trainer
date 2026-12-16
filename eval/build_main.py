"""Основной оценочный набор: все открытые вопросы с чек-листом, кроме 10 пробных, × 6 сценариев.

Генератор — GPT (основной по итогам пробного прогона), промпт тот же, что в generate.py. Затем оба судьи (v0, v1).
Запросы идут параллельно. Пишет eval/main/{cards,answers,judge_v0,judge_v1}.jsonl.

    python eval/build_main.py
"""

import asyncio
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

import generate as g  # noqa: E402
import judge_v1 as j1  # noqa: E402

from app import llm  # noqa: E402

OUT = ROOT / "eval" / "main"
GENERATOR = "openai/gpt-6.1-terra"
PARALLEL = 12


def build_cards(bank: dict) -> list[dict]:
    rng = random.Random(g.SEED + 1)
    cards = []
    for qid in sorted(bank):
        q = bank[qid]
        if q.type != "open" or not q.rubric or qid in g.QUESTION_IDS:
            continue
        n = len(q.rubric)
        for s in g.SCENARIOS:
            statuses = ["hit"] * n if s == 1 else ["miss"] * n if s == 2 else g.mixed_statuses(q.rubric, rng)
            cards.append(
                {
                    "card_id": f"{qid}#s{s}",
                    "question_id": qid,
                    "topic": q.topic,
                    "scenario": s,
                    "scenario_name": g.SCENARIOS[s],
                    "generator": GENERATOR,
                    "factual_error": s == 6,
                    "statuses": statuses,
                }
            )
    return cards


def write(name: str, rows: list[dict]) -> None:
    (OUT / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


async def judge(sem, bank, a, system: str) -> dict:
    q = bank[a["question_id"]]
    qd = {"id": q.id, "question": q.question, "answer": q.answer, "rubric": q.rubric}
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": llm._build_user_message(qd, a["answer"])},
    ]
    async with sem:
        try:
            content, _cost, _est = await llm._chat(messages, g.JUDGE_MODEL)
            out = llm._parse_grade(content, qd)
            return {"card_id": a["card_id"], "ok": True, "statuses": [p.status for p in out.points]}
        except Exception as e:  # noqa: BLE001
            return {"card_id": a["card_id"], "ok": False, "error": str(e)[:300]}


async def main() -> None:
    OUT.mkdir(exist_ok=True)
    bank = g.load_questions()
    cards = build_cards(bank)
    write("cards.jsonl", cards)
    print("карточек:", len(cards), "вопросов:", len({c["question_id"] for c in cards}))
    sem = asyncio.Semaphore(PARALLEL)

    async def gen(card):
        async with sem:
            try:
                return await g.generate_one(bank[card["question_id"]], card)
            except Exception as e:  # noqa: BLE001
                return {
                    "card_id": card["card_id"],
                    "question_id": card["question_id"],
                    "ok": False,
                    "error": str(e)[:300],
                }

    answers = await asyncio.gather(*(gen(c) for c in cards))
    write("answers.jsonl", [{k: v for k, v in a.items() if k not in ("raw", "prompt")} for a in answers])
    ok = [a for a in answers if a["ok"]]
    print("ответов ок:", len(ok), "из", len(answers))
    for name, system in (("judge_v0", llm.SYSTEM_PROMPT), ("judge_v1", llm.SYSTEM_PROMPT + j1.RULE)):
        rows = await asyncio.gather(*(judge(sem, bank, a, system) for a in ok))
        write(f"{name}.jsonl", rows)
        print(name, "ок:", sum(r["ok"] for r in rows))


if __name__ == "__main__":
    asyncio.run(main())
