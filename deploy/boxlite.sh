#!/usr/bin/env bash
# Deploy do SpendProof no BoxLite Cloud: um box só, dois processos (deploy/start.sh).
#
# Pré-requisito: CLI instalada e autenticada (`boxlite auth status`).
#
#   deploy/boxlite.sh create     cria e liga o box (1 vCPU / 1 GiB / 5 GB, sem auto-stop)
#   deploy/boxlite.sh urls       abre os túneis 8000 e 8080 e mostra as URLs públicas
#   deploy/boxlite.sh push       envia o código + .env do box e reinicia
#   deploy/boxlite.sh logs [N]   últimas N linhas de data/start.log no box (padrão 200)
#   deploy/boxlite.sh backup     copia o SQLite dos recibos para ./data/backup/
#   deploy/boxlite.sh stop|start liga/desliga (o disco e os recibos ficam)
#   deploy/boxlite.sh rm         apaga o box (APAGA os recibos; faça backup antes)
#
# Usados também no teste local:
#   deploy/boxlite.sh bundle <arquivo.tar.gz>
#   deploy/boxlite.sh envfile <arquivo> <SPENDPROOF_PUBLIC_BASE_URL>
#
# Segredos: o .env do box é gerado a partir do .env local, só com as chaves
# listadas em SECRET_KEYS, num arquivo temporário 0600 que é apagado em seguida.
# Nenhum valor é impresso.
set -euo pipefail

BOX="${SPENDPROOF_BOX:-spendproof}"
IMAGE="${SPENDPROOF_IMAGE:-ghcr.io/astral-sh/uv:python3.12-bookworm-slim}"
CPUS="${SPENDPROOF_CPUS:-1}"
MEMORY_MIB="${SPENDPROOF_MEMORY_MIB:-1024}"
DISK_GB="${SPENDPROOF_DISK_GB:-5}"
REMOTE_DIR=/app
SECRET_KEYS=(GEMINI_API_KEY GEMINI_MODEL PORTAL_TRANSPARENCIA_API_KEY SANDCOVERY_API_KEY WELLKNOWN_VERIFY_TOKEN)
URLS_FILE="${URLS_FILE:-deploy/.urls}"   # gitignored; guarda as URLs dos túneis

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

die() { echo "erro: $*" >&2; exit 1; }

make_bundle() {   # tar.gz com os arquivos versionados + novos não ignorados (nunca o .env)
    local out="$1"
    git ls-files -co --exclude-standard -z \
        | grep -zv -e '^\.env' -e '^data/' \
        | tar --null -T - -czf "$out"
}

make_envfile() {  # <saida> <public_base_url>
    local out="$1" base_url="$2" key
    [ -f .env ] || die ".env local não encontrado"
    ( umask 077; : >"$out" )
    for key in "${SECRET_KEYS[@]}"; do
        grep -E "^${key}=" .env | tail -n1 >>"$out" || true
    done
    {
        echo "SPENDPROOF_PUBLIC_BASE_URL=${base_url}"
        echo "SPENDPROOF_MCP_URL=http://127.0.0.1:8000/mcp"
        echo "SPENDPROOF_DB_PATH=${REMOTE_DIR}/data/receipts.db"
        # Cache das APIs públicas (USAspending, Portal, PTAX) com TTL: a demo repete
        # as mesmas perguntas e o recibo continua com o mesmo response_sha256.
        echo "SPENDPROOF_HTTP_CACHE=1"
        echo "SPENDPROOF_HTTP_CACHE_TTL=21600"
        # Limite por IP DESLIGADO no box: o proxy do BoxLite não repassa o IP do
        # cliente. Medido em 2026-12-12: o X-Forwarded-For chega com 1 entrada só,
        # o IP de um balanceador do Google (35.191.0.0/16, muda a cada pedido), e
        # o IP real não aparece em nenhum cabeçalho; um XFF forjado é descartado.
        # Por IP, o limite separaria balanceadores, não pessoas. No lugar dele:
        # teto global das perguntas que chamam o Gemini (cache hit não conta) e
        # um limite por navegador via cookie (fácil de burlar; camada extra).
        echo "SPENDPROOF_RATE_LIMIT=0"
        echo "SPENDPROOF_DEMO_LIMIT_PER_MINUTE=6"
        echo "SPENDPROOF_DEMO_LIMIT_PER_HOUR=40"
        echo "SPENDPROOF_BROWSER_RATE_LIMIT=10"
        echo "PORT=8080"
        # O proxy do BoxLite já responde CORS; a app não pode repetir o cabeçalho.
        echo "SPENDPROOF_CORS_ORIGINS=off"
    } >>"$out"
    for key in "${SECRET_KEYS[@]}"; do
        grep -qE "^${key}=." "$out" || echo "aviso: $key ausente ou vazia no .env local" >&2
    done
}

tunnel_url() {    # <porta> -> imprime a URL https do túnel
    boxlite network tunnel "$BOX" "$1" 2>&1 | grep -Eo 'https://[^[:space:]]+' | head -n1
}

case "${1:-}" in
create)
    command -v boxlite >/dev/null || die "boxlite CLI não instalada"
    boxlite create --name "$BOX" \
        --cpus "$CPUS" --memory "$MEMORY_MIB" --disk-size "$DISK_GB" \
        --inbound enabled --auto-stop 0 \
        --entrypoint sh "$IMAGE" -- -c \
        "until [ -f ${REMOTE_DIR}/deploy/start.sh ]; do sleep 2; done; exec sh ${REMOTE_DIR}/deploy/start.sh"
    boxlite start "$BOX"
    echo "box '$BOX' criado. Próximo: deploy/boxlite.sh urls && deploy/boxlite.sh push"
    ;;
urls)
    mcp_url="$(tunnel_url 8000)"; ui_url="$(tunnel_url 8080)"
    [ -n "$mcp_url" ] && [ -n "$ui_url" ] || die "não consegui ler as URLs dos túneis"
    printf 'MCP_PUBLIC=%s\nUI_PUBLIC=%s\n' "${mcp_url%/}" "${ui_url%/}" | tee "$URLS_FILE"
    ;;
push)
    [ -f "$URLS_FILE" ] || die "rode 'deploy/boxlite.sh urls' antes"
    # shellcheck disable=SC1090
    . "$URLS_FILE"
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    make_bundle "$tmp/app.tar.gz"
    make_envfile "$tmp/box.env" "$MCP_PUBLIC"
    grep -qE '^GEMINI_API_KEY=.' "$tmp/box.env" || die "GEMINI_API_KEY vazia: o agente não funcionaria"
    boxlite exec "$BOX" -- mkdir -p "$REMOTE_DIR/data" /var/deploy
    boxlite cp "$tmp/app.tar.gz" "$BOX:/var/deploy/app.tar.gz"
    boxlite cp "$tmp/box.env" "$BOX:$REMOTE_DIR/.env"
    boxlite exec "$BOX" -- sh -c "chmod 600 $REMOTE_DIR/.env && tar -xzf /var/deploy/app.tar.gz -C $REMOTE_DIR && rm -f /var/deploy/app.tar.gz"
    echo "código e .env enviados; reiniciando para aplicar"
    boxlite restart "$BOX"
    echo "MCP:  $MCP_PUBLIC/mcp   health: $MCP_PUBLIC/health"
    echo "UI:   $UI_PUBLIC/"
    ;;
logs)    # `boxlite logs` não acha boxes da nuvem (CLI 0.16.4); o start.sh grava em data/start.log
         boxlite exec "$BOX" -- tail -n "${2:-200}" "$REMOTE_DIR/data/start.log" ;;
backup)
    mkdir -p data/backup
    out="data/backup/receipts-$(date -u +%Y%m%dT%H%M%SZ).db"
    boxlite cp "$BOX:$REMOTE_DIR/data/receipts.db" "$out" && echo "backup em $out"
    ;;
stop)    boxlite stop "$BOX" ;;
start)   boxlite start "$BOX" ;;
rm)      boxlite rm -f "$BOX" ;;
bundle)  make_bundle "${2:?arquivo}" ;;
envfile) make_envfile "${2:?arquivo}" "${3:?public_base_url}" ;;
*)       sed -n '2,20p' "$0"; exit 1 ;;
esac
