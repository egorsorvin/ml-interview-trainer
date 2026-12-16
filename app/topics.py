"""Русские названия тем. Ключ — код темы из YAML (раздел или раздел/подтема).

Новая тема без названия показывается кодом с пробелами вместо подчёркиваний — добавь её сюда.
"""

from __future__ import annotations

NAMES = {
    "stats": "Статистика и A/B-тесты",
    "stats/ab_analysis": "Анализ A/B-тестов",
    "stats/ab_design": "Дизайн A/B-тестов",
    "stats/cases": "Кейсы",
    "stats/descriptive": "Описательная статистика",
    "stats/hypothesis_testing": "Проверка гипотез",
    "stats/inference": "Статистический вывод",
    "stats/probability": "Теория вероятностей",
    "stats/problems": "Задачи",
    "stats/sample_size": "Размер выборки",
    "stats/tests": "Статистические критерии",
    "stats/variance_reduction": "Снижение дисперсии",
    "ml": "Классический ML",
    "ml/interpretability": "Интерпретируемость",
    "ml/linear_models": "Линейные модели",
    "ml/losses": "Функции потерь",
    "ml/metrics": "Метрики",
    "ml/regularization": "Регуляризация",
    "ml/trees_boosting": "Деревья и бустинг",
    "ml/validation": "Валидация",
    "nlp": "NLP и LLM",
    "nlp/agents": "Агенты",
    "nlp/classic": "Классический NLP",
    "nlp/embeddings": "Эмбеддинги",
    "nlp/llm": "LLM",
    "nlp/llm_tuning": "Дообучение LLM",
    "nlp/metrics": "Метрики NLP",
    "nlp/rag": "RAG",
    "nlp/search": "Поиск",
    "dl": "Глубокое обучение",
    "dl/backprop": "Обратное распространение",
    "dl/basics": "Основы",
    "dl/optimizers": "Оптимизаторы",
    "dl/rnn": "RNN",
    "dl/training_tricks": "Приёмы обучения",
    "dl/transformers": "Трансформеры",
    "math": "Математика",
    "math/calculus": "Матанализ",
    "math/linalg": "Линейная алгебра",
    "python": "Python",
    "python/numpy_pandas": "NumPy и pandas",
}


def name(code: str | None) -> str:
    """Название темы; для подтемы — только её часть («Метрики», а не «Классический ML · Метрики»)."""
    if not code:
        return ""
    if code in NAMES:
        return NAMES[code]
    return code.rsplit("/", 1)[-1].replace("_", " ")


def full_name(code: str | None) -> str:
    """«Раздел · Подтема»."""
    if not code:
        return ""
    if "/" not in code:
        return name(code)
    return f"{name(code.split('/')[0])} · {name(code)}"
