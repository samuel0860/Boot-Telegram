#!/usr/bin/env bash
# Teste de restauração: restaura o último backup num Postgres TEMPORÁRIO (sem rede, sem volume) e confere
# se ele realmente volta: tabelas, versão das migrations e linhas das tabelas principais.
# NÃO toca no banco de verdade (só lê a contagem de tabelas dele para comparar).
#
# Uso: ./scripts/restore-check.sh [arquivo.dump]     (sem argumento: o backup mais novo de backups/)
#      MAX_AGE_HOURS=36 ./scripts/restore-check.sh   (avisa se o backup for mais velho que isso)
# Sai com 0 se está tudo certo, 1 se o backup não restaura ou veio vazio. Bom para rodar no cron toda semana.
set -euo pipefail

cd "$(dirname "$0")/.."
LIVE="${PG_CONTAINER:-telegram_postgres}"
IMAGE="${PG_IMAGE:-postgres:16-alpine}"
MAX_AGE_HOURS="${MAX_AGE_HOURS:-36}"
FILE="${1:-$(ls -1t backups/auto_*.dump backups/telegram_vendas_*.dump 2>/dev/null | head -n 1 || true)}"

if [[ -z "$FILE" || ! -f "$FILE" ]]; then
  echo "✗ Nenhum backup encontrado em backups/. Rode ./scripts/backup.sh primeiro." >&2
  exit 1
fi

TMP="restore_check_$$"
cleanup() { docker rm -f "$TMP" >/dev/null 2>&1 || true; }
trap cleanup EXIT

AGE_H=$(( ( $(date +%s) - $(stat -c %Y "$FILE") ) / 3600 ))
echo "→ Backup: $FILE ($(du -h "$FILE" | cut -f1), ${AGE_H}h atrás)"
WARN=0
if (( AGE_H > MAX_AGE_HOURS )); then
  echo "⚠ O backup é mais velho que ${MAX_AGE_HOURS}h: o backup automático das 03h pode ter parado (docker compose logs backup)."
  WARN=1
fi

echo "→ Subindo um Postgres temporário (sem rede, só em memória)..."
docker run -d --rm --name "$TMP" --network none --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=check "$IMAGE" >/dev/null
# a imagem sobe um servidor provisório para criar o banco e reinicia: só vale quando "ready" aparece 2 vezes
for _ in $(seq 1 90); do
  [[ "$(docker logs "$TMP" 2>&1 | grep -c 'ready to accept connections')" -ge 2 ]] && docker exec "$TMP" pg_isready -U postgres -d check -q 2>/dev/null && break
  sleep 1
done
docker exec "$TMP" pg_isready -U postgres -d check -q || { echo "✗ O Postgres temporário não subiu." >&2; exit 1; }

echo "→ Restaurando..."
if ! docker exec -i "$TMP" pg_restore -U postgres -d check --no-owner --exit-on-error < "$FILE" 2>"/tmp/$TMP.err"; then
  echo "✗ A restauração falhou — este backup NÃO serve:" >&2
  head -n 5 "/tmp/$TMP.err" >&2
  rm -f "/tmp/$TMP.err"
  exit 1
fi
rm -f "/tmp/$TMP.err"

q() { docker exec "$1" sh -c "psql -U \"\${POSTGRES_USER:-postgres}\" -d \"\${POSTGRES_DB:-check}\" -Atc \"$2\""; }
TABLES_SQL="select count(*) from information_schema.tables where table_schema='public'"
RESTORED_TABLES=$(q "$TMP" "$TABLES_SQL")
LIVE_TABLES=$(q "$LIVE" "$TABLES_SQL" 2>/dev/null || echo "?")
REVISION=$(q "$TMP" "select version_num from alembic_version" 2>/dev/null || echo "")
LIVE_REVISION=$(q "$LIVE" "select version_num from alembic_version" 2>/dev/null || echo "?")

echo "→ Conferindo..."
FAIL=0
if [[ "$RESTORED_TABLES" -lt 1 ]]; then echo "✗ Nenhuma tabela voltou."; FAIL=1; fi
if [[ -z "$REVISION" ]]; then echo "✗ Sem alembic_version: o backup não tem a versão do banco."; FAIL=1; fi
if [[ "$LIVE_TABLES" != "?" && "$RESTORED_TABLES" -lt "$LIVE_TABLES" ]]; then
  echo "⚠ O backup tem $RESTORED_TABLES tabelas e o banco atual tem $LIVE_TABLES (backup de uma versão anterior; o restore.sh roda as migrations)."
  WARN=1
fi
if [[ "$LIVE_REVISION" != "?" && -n "$REVISION" && "$REVISION" != "$LIVE_REVISION" ]]; then
  echo "⚠ Versão das migrations do backup ($REVISION) é diferente da atual ($LIVE_REVISION)."
  WARN=1
fi
for t in accounts admin_users offer_bots promo_offers offer_posts users orders; do
  n=$(q "$TMP" "select count(*) from $t" 2>/dev/null || echo "faltando")
  printf '   %-14s %s linha(s)\n' "$t" "$n"
  if [[ "$n" == "faltando" ]]; then echo "✗ Tabela $t não voltou."; FAIL=1; fi
done
ACCOUNTS=$(q "$TMP" "select count(*) from accounts" 2>/dev/null || echo 0)
if [[ "$ACCOUNTS" -lt 1 ]]; then echo "✗ Nenhuma conta no backup (veio vazio?)."; FAIL=1; fi

if (( FAIL )); then echo "✗ TESTE DE RESTAURAÇÃO FALHOU."; exit 1; fi
if (( WARN )); then echo "✓ Restaurou ($RESTORED_TABLES tabelas, migrations $REVISION), com avisos acima."; else echo "✓ Restaurou direitinho ($RESTORED_TABLES tabelas, migrations $REVISION)."; fi
