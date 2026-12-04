#!/usr/bin/env bash
# Troca o Caddy pelo Nginx no host da VPS. Rodar como root, na VPS, dentro desta pasta:
#   bash instalar-nginx.sh
# Pode rodar de novo depois: ele só ativa os sites cujo DNS já aponta para este servidor.
set -euo pipefail
cd "$(dirname "$0")"
# E-mail dos avisos de vencimento do certificado: fica no arquivo email.txt ao lado deste script
# (só na VPS, fora do Git). Também aceita CERTBOT_EMAIL=... se preferir.
EMAIL="${CERTBOT_EMAIL:-$(cat email.txt 2>/dev/null || true)}"
[ -n "$EMAIL" ] || { echo "Crie o arquivo email.txt com o seu e-mail (ex.: echo voce@exemplo.com > email.txt)"; exit 1; }

# arquivo -> domínios do certificado (o primeiro nome é o que dá nome à pasta do certificado)
declare -A SITES=(
  [bot.salesstack.tech.conf]="bot.salesstack.tech"
  [bootpromo.salesstack.tech.conf]="bootpromo.salesstack.tech"
  [salesstack.tech.conf]="salesstack.tech www.salesstack.tech"
)

echo "→ Instalando nginx e certbot"
apt-get update -qq && apt-get install -y -qq nginx certbot

if docker ps --format '{{.Names}}' | grep -qx caddy_proxy; then
  echo "→ Parando o Caddy (libera as portas 80 e 443)"
  (cd /opt/proxy && docker compose down)
fi

echo "→ Containers passam a publicar só em 127.0.0.1 (8000 painel, 8081 site)"
for d in /opt/projetos/Boot-Telegram /opt/projetos/site-vendas-bot; do
  rm -f "$d/docker-compose.override.yml"
  (cd "$d" && if [ "$d" = /opt/projetos/Boot-Telegram ]; then docker compose up -d backend; else docker compose up -d; fi)
done

echo "→ Nginx base (desafio do Let's Encrypt)"
mkdir -p /var/www/certbot
rm -f /etc/nginx/sites-enabled/default
cp conf.d/00-acme.conf /etc/nginx/conf.d/00-acme.conf
# arquivos de apoio do TLS (o certbot os cria junto do plugin; aqui garantimos que existem)
if [ ! -f /etc/letsencrypt/options-ssl-nginx.conf ]; then
  mkdir -p /etc/letsencrypt
  cat > /etc/letsencrypt/options-ssl-nginx.conf <<'TLS'
ssl_session_cache shared:le_nginx_SSL:10m;
ssl_session_timeout 1440m;
ssl_session_tickets off;
ssl_protocols TLSv1.2 TLSv1.3;
ssl_prefer_server_ciphers off;
ssl_ciphers "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384";
TLS
fi
[ -f /etc/letsencrypt/ssl-dhparams.pem ] || openssl dhparam -out /etc/letsencrypt/ssl-dhparams.pem 2048 2>/dev/null
nginx -t
systemctl enable --now nginx
systemctl reload nginx

IP=$(curl -s -4 https://ifconfig.me || true)
echo "→ Sites (este servidor: $IP)"
for conf in "${!SITES[@]}"; do
  names=(${SITES[$conf]})
  ok=1
  for n in "${names[@]}"; do
    [ "$(getent ahostsv4 "$n" | awk 'NR==1{print $1}')" = "$IP" ] || ok=0
  done
  if [ "$ok" = 0 ]; then
    echo "  - ${names[*]}: DNS ainda não aponta para $IP -> pulado (rode este script de novo depois)"
    continue
  fi
  args=(); for n in "${names[@]}"; do args+=(-d "$n"); done
  if [ ! -d "/etc/letsencrypt/live/${names[0]}" ]; then
    certbot certonly --webroot -w /var/www/certbot -n --agree-tos -m "$EMAIL" "${args[@]}"
  fi
  cp "conf.d/$conf" "/etc/nginx/conf.d/$conf"
  echo "  ✓ ${names[*]}"
done
nginx -t
systemctl reload nginx
echo "✓ Pronto. Renovação automática: systemctl list-timers | grep certbot"
