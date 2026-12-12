#!/bin/sh
# Comando principal do box no BoxLite Cloud (e do teste local em Docker).
# Sobe os dois processos e reinicia qualquer um que cair:
#   - spendproof-server (MCP + /health + /r/{id}) na porta 8000
#   - spendproof-api    (agente + UI em GET /)      na porta 8080
# Segredos e URLs vêm de /app/.env (copiado pelo deploy/boxlite.sh, fora do git);
# os dois apps chamam load_dotenv() com cwd=/app.
set -eu

cd "${APP_DIR:-/app}"
mkdir -p data

# `boxlite logs` não lê boxes da nuvem: tudo vai para data/start.log (no disco do box).
# Mantém só as últimas ~5000 linhas entre um boot e outro.
if [ -f data/start.log ]; then tail -n 5000 data/start.log > data/start.log.tmp && mv data/start.log.tmp data/start.log; fi
exec >>data/start.log 2>&1
echo "[start] boot $(date -u +%Y-%m-%dT%H:%M:%SZ)"

export UV_LINK_MODE=copy
export UV_PYTHON_DOWNLOADS=never
export PYTHONUNBUFFERED=1

echo "[start] uv sync"
uv sync --frozen --no-dev

run_forever() {
    name="$1"; shift
    while true; do
        echo "[start] $name: iniciando"
        "$@" || true
        echo "[start] $name: saiu; reiniciando em 2s"
        sleep 2
    done
}

run_forever server uv run --no-sync spendproof-server &

# Espera o MCP responder antes de subir o agente (até ~60 s).
i=0
until python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)" 2>/dev/null; do
    i=$((i + 1))
    [ "$i" -ge 60 ] && { echo "[start] MCP não respondeu em 60 s; subindo o agente mesmo assim"; break; }
    sleep 1
done

PORT="${PORT:-8080}" run_forever api uv run --no-sync spendproof-api &

wait
