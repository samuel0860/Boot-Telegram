# Robô de vídeos — Pegue a Promo

Gera vídeos verticais (9:16, ~13 s) das ofertas reais para TikTok e Instagram Reels e salva numa pasta do servidor.
**Só gera os arquivos**; quem posta e cria os anúncios é você.

- Pasta: `/opt/videos-pegue-a-promo/AAAA-MM-DD/` (um `.mp4` e uma legenda `.txt` pronta por vídeo).
- Container: `telegram_videos` (1 CPU, 1 GB no máximo, `nice` 19). Só lê o banco.
- Ritmo: `VIDEOS_PER_DAY` (6), 1 a cada `VIDEO_SPACING_MINUTES` (90), entre 06h e 22h de Brasília.
- Ofertas: com foto, desconto entre `VIDEO_MIN_DISCOUNT` (30) e `VIDEO_MAX_DISCOUNT` (75), vistas nas últimas 48 h.
- Link do grupo: defina `VIDEO_GROUP_LINK` no `.env` e rode `docker compose up -d videos`. Sem link, o vídeo diz "Link na bio".
- Apaga vídeos com mais de `VIDEO_KEEP_DAYS` (14) dias.
- Gerar agora: `docker compose run --rm --no-deps videos python gerar.py --agora 3`
- Ver o visual sem banco: `... python gerar.py --teste`
