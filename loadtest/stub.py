"""Заглушка OpenRouter: отвечает корректным разбором с задержкой, взятой из реальных замеров судьи (measure.jsonl)."""

import asyncio
import json
import random
import re
from pathlib import Path

from fastapi import FastAPI, Request

MEASURE = Path(__file__).resolve().parent.parent / "eval" / "main" / "measure.jsonl"
ROWS = [json.loads(x) for x in MEASURE.read_text(encoding="utf-8").splitlines()]
SECONDS = [r["seconds"] for r in ROWS if r["ok"] and r["variant"] == "v2"]
app = FastAPI()


@app.post("/chat/completions")
async def chat(request: Request):
    body = await request.json()
    user = body["messages"][-1]["content"]
    n = int(re.search(r"Верни ровно (\d+)", user).group(1))
    quote = " ".join(user.split("<user_answer>\n")[1].split()[:5])
    await asyncio.sleep(random.choice(SECONDS))
    points = [{"status": "hit", "quote": quote, "comment": "Названо верно."}] * n
    content = json.dumps(
        {"points": points, "mistakes": [], "major_error": False, "feedback": "Хорошо."}, ensure_ascii=False
    )
    return {"choices": [{"message": {"content": content}}], "usage": {"cost": 0.0}}
