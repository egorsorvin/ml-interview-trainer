"""Команды обслуживания (запускать из корня проекта):

python -m app.cli create-admin LOGIN      # пароль спросит без отображения на экране
python -m app.cli batches                 # список батчей и статус публикации
python -m app.cli publish ФАЙЛ...         # опубликовать батчи (пути относительно папки вопросов, можно *)
"""

from __future__ import annotations

import fnmatch
import getpass
import os
import sys

from . import auth, importer
from .db import db, init_db


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    init_db()
    cmd, args = argv[0], argv[1:]
    with db() as conn:
        importer.sync_files(conn)
        if cmd == "create-admin" and len(args) == 1:
            login = args[0]
            password = os.environ.get("TRAINER_ADMIN_PASSWORD") or getpass.getpass("Пароль: ")
            err = auth.check_new_credentials(login, password)
            if err:
                print(err)
                return 1
            if conn.execute("SELECT 1 FROM users WHERE login=?", (login,)).fetchone():
                print("Такой логин уже есть")
                return 1
            uid = auth.create_user(conn, login, password, is_admin=True)
            print(f"Админ {login} создан (id {uid})")
            return 0
        if cmd == "batches":
            for b in importer.batches(conn):
                print(f"{'+' if b['published'] else ' '} {b['source']}  ({b['n']})")
            return 0
        if cmd == "publish" and args:
            all_batches = importer.batches(conn)
            current = {b["source"] for b in all_batches if b["published"]}
            chosen = {b["source"] for b in all_batches if any(fnmatch.fnmatch(b["source"], p) for p in args)}
            importer.set_published(conn, current | chosen)
            print(f"Опубликовано батчей: {len(current | chosen)} (новых {len(chosen - current)})")
            return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
