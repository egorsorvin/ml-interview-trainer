"""Сравнение подходов к проверке на оценочном наборе (этап 2 дизайн-дока).

Правильные вердикты — из сценариев (cards.jsonl). Разбиение по вопросам: 5 вопросов для подбора порогов,
5 — отложенная часть (используется один раз). Интервалы — бутстреп по вопросам.

Подходы:
- keywords — доля слов тезиса, найденных в ответе (основы слов: нижний регистр, обрезка до 5 букв), два порога;
- tfidf — наибольшее косинусное сходство тезиса с предложениями ответа (TF-IDF по символьным 3–5-граммам), два порога;
- judge_v0 — LLM-судья с промптом приложения;
- judge_v1 — тот же судья + правило разметки «раскрыт / частично / не раскрыт» в промпте.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import confusion_matrix, f1_score

ROOT = Path(__file__).resolve().parent.parent
TRIAL = ROOT / "eval" / "trial"
MAIN = ROOT / "eval" / "main"
DATA = TRIAL
LABELS = ["hit", "partial", "miss"]
SEED = 20261206


def read(name: str, base: Path = TRIAL) -> list[dict]:
    p = base / name
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def load(base: Path = TRIAL) -> list[dict]:
    """Строка = тезис одного ответа: вопрос, тезис, ответ, правильный вердикт, вердикты судей."""
    cards = {c["card_id"]: c for c in read("cards.jsonl", base)}
    answers = {a["card_id"]: a for a in read("answers.jsonl", base) if a.get("ok")}
    judges = {name: {r["card_id"]: r for r in read(f"{name}.jsonl", base)} for name in ("judge_v0", "judge_v1")}
    blind = {r["card_id"]: r["statuses"] for r in read("review.jsonl", base)}
    sys_path = str(ROOT)
    import sys

    sys.path.insert(0, sys_path)
    from eval.generate import load_questions

    bank = load_questions()
    rows = []
    for cid, a in answers.items():
        c = cards[cid]
        q = bank[c["question_id"]]
        for i, (thesis, truth) in enumerate(zip(q.rubric, c["statuses"], strict=True)):
            row = {
                "card_id": cid,
                "question_id": c["question_id"],
                "thesis": thesis,
                "answer": a["answer"],
                "truth": truth,
            }
            row["blind"] = blind[cid][i] if cid in blind else None
            row["topic"] = q.topic
            for name, res in judges.items():
                r = res.get(cid)
                row[name] = r["statuses"][i] if r and r.get("ok") and len(r["statuses"]) == len(q.rubric) else None
            if any(row[name] is None for name in judges):  # судья не ответил (сеть, формат) — ответ не сравниваем
                continue
            rows.append(row)
    return rows


# ---------- бейзлайны ----------

_WORD = re.compile(r"[a-zа-яё0-9]+", re.I)
STOP = set(
    [
        "это",
        "как",
        "что",
        "для",
        "при",
        "или",
        "если",
        "его",
        "она",
        "они",
        "при",
        "также",
        "чтобы",
        "который",
        "которая",
        "которые",
    ]
)


def stems(text: str) -> set[str]:
    return {w.lower()[:5] for w in _WORD.findall(text) if len(w) >= 4 and w.lower() not in STOP}


def keyword_score(thesis: str, answer: str) -> float:
    t = stems(thesis)
    return len(t & stems(answer)) / len(t) if t else 0.0


_SENT = re.compile(r"(?<=[.!?;:])\s+|\n+")


def tfidf_scores(rows: list[dict]) -> list[float]:
    texts = [r["thesis"] for r in rows] + [s for r in rows for s in _SENT.split(r["answer"]) if s.strip()]
    vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), lowercase=True).fit(texts)
    out = []
    for r in rows:
        sents = [s for s in _SENT.split(r["answer"]) if s.strip()] or [r["answer"]]
        m = vec.transform([r["thesis"]]) @ vec.transform(sents).T
        out.append(float(m.max()))
    return out


def by_thresholds(scores: list[float], lo: float, hi: float) -> list[str]:
    return ["hit" if s >= hi else ("partial" if s >= lo else "miss") for s in scores]


def fit_thresholds(scores: list[float], truth: list[str]) -> tuple[float, float]:
    """Два порога, дающие лучший macro-F1 на части для подбора."""
    grid = np.unique(np.quantile(scores, np.linspace(0, 1, 41)))
    best, arg = -1.0, (0.0, 1.0)
    for i, lo in enumerate(grid):
        for hi in grid[i:]:
            f = macro_f1(truth, by_thresholds(scores, lo, hi))
            if f > best:
                best, arg = f, (float(lo), float(hi))
    return arg


# ---------- метрики ----------


def macro_f1(truth: list[str], pred: list[str]) -> float:
    return float(f1_score(truth, pred, labels=LABELS, average="macro", zero_division=0))


def bootstrap(rows: list[dict], key: str, n: int = 2000) -> tuple[float, float]:
    """95%-интервал macro-F1, ресэмплинг вопросов (тезисы одного ответа зависимы)."""
    rng = np.random.default_rng(SEED)
    qs = sorted({r["question_id"] for r in rows})
    groups = {q: [r for r in rows if r["question_id"] == q] for q in qs}
    vals = []
    for _ in range(n):
        sample = [r for q in rng.choice(qs, size=len(qs)) for r in groups[q]]
        vals.append(macro_f1([r["truth"] for r in sample], [r[key] for r in sample]))
    return float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))


def split(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    qs = sorted({r["question_id"] for r in rows})
    rng = np.random.default_rng(SEED)
    hold = set(rng.choice(qs, size=len(qs) // 2, replace=False))
    return [r for r in rows if r["question_id"] not in hold], [r for r in rows if r["question_id"] in hold]


def split_main(trial: list[dict], main: list[dict]) -> tuple[list[dict], list[dict]]:
    """Пробные вопросы — только подбор. Новые делятся по подтемам: половина подтем — отложенная часть."""
    topics = sorted({r["topic"] for r in main})
    rng = np.random.default_rng(SEED)
    hold = set(rng.choice(topics, size=len(topics) // 2, replace=False))
    return trial + [r for r in main if r["topic"] not in hold], [r for r in main if r["topic"] in hold]


def run(use_main: bool = False) -> dict:
    trial_rows = load(TRIAL)
    main_rows = load(MAIN) if use_main else []
    rows = trial_rows + main_rows
    for r in rows:
        r["s_kw"] = keyword_score(r["thesis"], r["answer"])
    for r, s in zip(rows, tfidf_scores(rows), strict=True):
        r["s_tfidf"] = s
    dev, hold = split_main(trial_rows, main_rows) if use_main else split(rows)
    thresholds = {}
    for name, s in (("keywords", "s_kw"), ("tfidf", "s_tfidf")):
        lo, hi = fit_thresholds([r[s] for r in dev], [r["truth"] for r in dev])
        thresholds[name] = (lo, hi)
        for r in rows:
            r[name] = by_thresholds([r[s]], lo, hi)[0]
    methods = ["keywords", "tfidf", "judge_v0", "judge_v1"]
    table = []
    for m in methods:
        lo, hi = bootstrap(hold, m)
        per_class = f1_score(
            [r["truth"] for r in hold], [r[m] for r in hold], labels=LABELS, average=None, zero_division=0
        )
        table.append(
            {
                "подход": m,
                "macro-F1 подбор": round(macro_f1([r["truth"] for r in dev], [r[m] for r in dev]), 3),
                "macro-F1 отложенная": round(macro_f1([r["truth"] for r in hold], [r[m] for r in hold]), 3),
                "95% интервал": f"{lo:.2f}–{hi:.2f}",
                "F1 раскрыт": round(float(per_class[0]), 2),
                "F1 частично": round(float(per_class[1]), 2),
                "F1 не раскрыт": round(float(per_class[2]), 2),
                "macro-F1 подбор, против слепой разметки": round(
                    macro_f1([r["blind"] for r in dev if r["blind"]], [r[m] for r in dev if r["blind"]]), 3
                ),
            }
        )
    conf = {m: confusion_matrix([r["truth"] for r in hold], [r[m] for r in hold], labels=LABELS) for m in methods}
    return {"rows": rows, "dev": dev, "hold": hold, "table": table, "thresholds": thresholds, "confusion": conf}


if __name__ == "__main__":
    res = run(use_main=MAIN.joinpath("judge_v1.jsonl").exists())
    print(f"тезисов: подбор {len(res['dev'])}, отложенная {len(res['hold'])}")
    for t in res["table"]:
        print(t)
