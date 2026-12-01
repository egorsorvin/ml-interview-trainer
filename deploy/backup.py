"""Ночной бэкап: копия базы (через sqlite backup, согласованная) и архив вопросов; хранится 14 дней."""

import gzip
import shutil
import sqlite3
import tarfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path("/opt/ml-trainer")
OUT = ROOT / "backups"
KEEP_DAYS = 14

stamp = datetime.now().strftime("%Y%m%d-%H%M")
tmp = OUT / f"trainer-{stamp}.db"
src = sqlite3.connect(ROOT / "data" / "trainer.db")
dst = sqlite3.connect(tmp)
src.backup(dst)
dst.close()
src.close()
with open(tmp, "rb") as f, gzip.open(f"{tmp}.gz", "wb") as g:
    shutil.copyfileobj(f, g)
tmp.unlink()
with tarfile.open(OUT / f"questions-{stamp}.tgz", "w:gz") as t:
    t.add(ROOT / "questions", arcname="questions")
for p in OUT.iterdir():
    if p.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
        p.unlink()
