"""Судья v1: промпт приложения + правило разметки «раскрыт / частично / не раскрыт» (этап 2, шаг «правило в промпте»).

python eval/judge_v1.py        # проверяет ответы eval/trial/answers.jsonl, пишет eval/trial/judge_v1.jsonl
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

import generate as g  # noqa: E402

from app import llm  # noqa: E402

OUT = g.OUT / "judge_v1.jsonl"

RULE = """

Правило разметки для каждого пункта (строго):
- hit — в ответе названы ВСЕ части пункта (каждый элемент перечисления, условие, следствие);
- partial — названа только часть: не все элементы перечисления, или суть без ключевого условия/следствия;
- miss — ничего из пункта не названо, или сказано неверно.
Суть без точного термина засчитывается. Если пункт требует «хотя бы один» пример, partial не ставь:
один верный пример — hit, ни одного — miss. Не завышай: общие слова без конкретики — miss."""


async def judge_one(sem: asyncio.Semaphore, bank: dict, a: dict) -> dict:
    q = bank[a["question_id"]]
    qd = {"id": q.id, "question": q.question, "answer": q.answer, "rubric": q.rubric}
    messages = [
        {"role": "system", "content": llm.SYSTEM_PROMPT + RULE},
        {"role": "user", "content": llm._build_user_message(qd, a["answer"])},
    ]
    async with sem:
        content, cost, est = await llm._chat(messages, g.JUDGE_MODEL)
    try:
        out = llm._parse_grade(content, qd)
        row = {"ok": True, "statuses": [p.status for p in out.points], "points": [p.model_dump() for p in out.points]}
        row |= {"mistakes": out.mistakes, "major_error": out.major_error}
    except Exception as e:  # noqa: BLE001 — сбой формата сохраняем как результат
        row = {"ok": False, "error": str(e)[:300]}
    return row | {"card_id": a["card_id"], "model": g.JUDGE_MODEL, "raw": content}


async def main() -> None:
    bank = g.load_questions()
    done = {r["card_id"] for r in g.read_jsonl(OUT)} if OUT.exists() else set()
    todo = [a for a in g.read_jsonl(g.ANSWERS) if a["ok"] and a["card_id"] not in done]
    sem = asyncio.Semaphore(8)
    for row in await asyncio.gather(*(judge_one(sem, bank, a) for a in todo)):
        g.append_jsonl(OUT, row)
    print("готово:", len(todo))


if __name__ == "__main__":
    asyncio.run(main())
