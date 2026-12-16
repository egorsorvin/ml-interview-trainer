"""Общее окружение тестов: временные папки данных и вопросов вместо настоящих. Должно выполниться до импорта app."""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="trainer-test-"))
os.environ["TRAINER_DATA"] = str(_tmp / "data")
os.environ["TRAINER_QUESTIONS"] = str(_tmp / "questions")
os.environ["TRAINER_AUTH"] = "0"  # основные тесты — без входа; проверки аккаунтов включают его сами
shutil.copytree(ROOT / "tests" / "fixtures" / "demo", _tmp / "questions" / "demo")
sys.path.insert(0, str(Path(__file__).parent))
