#!/usr/bin/env bash
# Troca o Caddy pelo Nginx no host da VPS. Rodar como root, na VPS:  bash instalar-nginx.sh
# Antes: o DNS de cada subdomínio precisa apontar para este servidor (senão o certbot não emite o HTTPS).
set -euo pipefail
cd "$(dirname "$0")"
EMAIL="${CERTBOT_EMAIL:?Defina CERTBOT_EMAIL, ex.: CERTBOT_EMAIL=voce@salesstack.tech bash instalar-nginx.sh}"
DOMINIOS=(bot.salesstack.tech bootpromo.salesstack.tech salesstack.tech www.salesstack.tech)

echo "→ Instalando nginx e certbot"
apt-get update -qq && apt-get install -y -qq nginx certbot python3-certbot-nginx

echo "→ Liberando as portas 80/443 (parando o Caddy)"
(cd /opt/proxy && docker compose down) || true

echo "→ Containers passam a publicar em 127.0.0.1 (o Nginx fala com eles pelas portas locais)"
for d in /opt/projetos/Boot-Telegram /opt/projetos/site-vendas-bot; do
  rm -f "$d/docker-compose.override.yml"
  (cd "$d" && docker compose up -d $( [ "$d" = /opt/projetos/Boot-Telegram ] && echo backend ))
done

echo "→ Configuração do Nginx"
cp salesstack.conf /etc/nginx/conf.d/salesstack.conf
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable --now nginx
systemctl reload nginx

echo "→ HTTPS (só para nomes que já resolvem para este servidor)"
IP=$(curl -s -4 ifconfig.me || true)
for d in "${DOMINIOS[@]}"; do
  if [ "$(getent ahostsv4 "$d" | awk 'NR==1{print $1}')" = "$IP" ]; then
    certbot --nginx -n --agree-tos -m "$EMAIL" --redirect -d "$d" || echo "  ! falhou para $d"
  else
    echo "  - $d ainda não aponta para $IP: pulado (rode certbot depois)"
  fi
done
systemctl reload nginx
echo "✓ Pronto. Renovação automática do certificado: systemctl list-timers | grep certbot"
