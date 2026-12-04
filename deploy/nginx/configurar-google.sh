#!/usr/bin/env bash
# Liga o "Entrar com Google" no servidor. Rodar na VPS:  bash /root/nginx/configurar-google.sh
# Pergunta os valores (a chave secreta não aparece na tela), grava no .env e reinicia só o backend.
set -euo pipefail
ENV=/opt/projetos/Boot-Telegram/.env
[ -f "$ENV" ] || { echo "Não achei $ENV"; exit 1; }

echo "Cole os valores do Google (console.cloud.google.com > Credenciais)."
read -r -p "ID do cliente WEB (termina em .apps.googleusercontent.com): " CID
read -r -s -p "Chave secreta do cliente WEB (não aparece ao colar): " CSEC; echo
read -r -p "IDs do cliente ANDROID e iOS, separados por vírgula (Enter para pular): " APPIDS

case "$CID" in *.apps.googleusercontent.com) ;; *) echo "ID do cliente web inválido."; exit 1;; esac
[ -n "$CSEC" ] || { echo "Chave secreta vazia."; exit 1; }

cp "$ENV" "$ENV.bak-google"
setvar() {  # troca a linha CHAVE=... ou acrescenta no fim
  if grep -q "^$1=" "$ENV"; then
    python3 - "$1" "$2" "$ENV" <<'PY'
import sys,re
k,v,p=sys.argv[1:4]
s=open(p).read()
s=re.sub(rf"^{re.escape(k)}=.*$", lambda m: f"{k}={v}", s, flags=re.M)
open(p,"w").write(s)
PY
  else
    printf '%s=%s\n' "$1" "$2" >> "$ENV"
  fi
}
setvar GOOGLE_CLIENT_ID "$CID"
setvar GOOGLE_CLIENT_SECRET "$CSEC"
[ -n "$APPIDS" ] && setvar GOOGLE_APP_CLIENT_IDS "$APPIDS"
chmod 600 "$ENV"

cd /opt/projetos/Boot-Telegram
docker compose up -d backend
sleep 20
curl -s -o /dev/null -w "backend: HTTP %{http_code}\n" http://127.0.0.1:8000/health
echo "✓ Google configurado. Teste: https://bot.salesstack.tech/admin/login (deve aparecer o botão do Google)."
echo "  (cópia do .env anterior: $ENV.bak-google)"
