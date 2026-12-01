# Развёртывание на сервере

Сервер Ubuntu 24.04, на нём же работает VPN (TCP 443, UDP 443 и 8443 заняты), поэтому сайт работает на TCP 8443:
https://mltrainer.duckdns.org:8443.

| Файл | Куда | Что делает |
|---|---|---|
| `ml-trainer.service` | `/etc/systemd/system/` | приложение (uvicorn) на `127.0.0.1:8090` от пользователя `trainer` |
| `ml-trainer-caddy.service`, `Caddyfile` | `/etc/systemd/system/`, `/opt/ml-trainer/` | HTTPS (Let's Encrypt) на 8443, порт 80 — выдача сертификата и перенаправление |
| `ml-trainer-backup.service`, `.timer`, `backup.py` | `/etc/systemd/system/`, `/opt/ml-trainer/` | ночной бэкап базы и вопросов, 14 дней |

Папки: `/opt/ml-trainer/{app, venv, data, questions, backups, caddy}`. Секреты — в `/opt/ml-trainer/trainer.env`
(права 600), в репозиторий не попадают.

Обновить код:

```bash
sudo -u trainer git -C /opt/ml-trainer/app pull
sudo -u trainer /opt/ml-trainer/venv/bin/pip install -q -r /opt/ml-trainer/app/requirements.txt
systemctl restart ml-trainer
```

Первый админ: `python -m app.cli create-admin LOGIN` (с переменными `TRAINER_DATA`, `TRAINER_QUESTIONS`), пароль
вводится в терминале. HTTP/3 в Caddy выключен: UDP 8443 занят.
