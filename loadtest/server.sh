#!/bin/bash
# Нагрузочный тест на сервере: bash loadtest/server.sh pages:1,3,5 grade:1,3 (из корня копии кода, от root).
# Рабочий сайт, его база и чужие службы не затрагиваются. Лимиты копии — как у рабочей службы; низкий приоритет,
# остановка через 10 минут даже при обрыве связи.
set -eu
CODE=$(cd "$(dirname "$0")/.." && pwd); PY=/opt/ml-trainer/venv/bin/python; DATA=$CODE/loaddata
LOW="-p User=trainer -p Nice=10 -p CPUWeight=20 -p RuntimeMaxSec=600 -p WorkingDirectory=$CODE -p MemorySwapMax=0"
GEN="$LOW -p CPUQuota=25% -p CPUQuotaPeriodSec=10ms -p MemoryMax=300M"
stop() { systemctl stop trainer-load-app trainer-load-stub trainer-load-gen 2>/dev/null || true; systemctl reset-failed 'trainer-load-*' 2>/dev/null || true; rm -rf "$DATA"; }
trap stop EXIT
stop; install -d -o trainer -g trainer "$DATA"
systemd-run -q --unit trainer-load-gen --wait --pipe $GEN $PY loadtest/run.py prepare "$DATA"
systemd-run -q --unit trainer-load-stub $GEN $PY -m uvicorn loadtest.stub:app --port 8094 --no-access-log --log-level warning
systemd-run -q --unit trainer-load-app $LOW -p CPUQuota=50% -p MemoryMax=300M \
  -E TRAINER_AUTH=1 -E TRAINER_DATA="$DATA" -E TRAINER_QUESTIONS="$CODE/questions" -E OPENROUTER_API_KEY=stub \
  -E OPENROUTER_BASE_URL=http://127.0.0.1:8094 -E TRAINER_USER_DAILY_LLM_LIMIT=1000 -E TZ=Europe/Moscow \
  $PY -m uvicorn app.main:app --host 127.0.0.1 --port 8093 --no-access-log --log-level warning
for kind in "$@"; do
  systemd-run -q --unit trainer-load-gen --wait --pipe $GEN $PY loadtest/run.py load "$DATA" "${kind%%:*}" "${kind#*:}"
done
