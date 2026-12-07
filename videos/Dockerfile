# Robô de vídeos (Pegue a Promo): gera vídeos verticais 9:16 das ofertas para TikTok e Instagram.
# Imagem própria (ffmpeg + fontes), separada do resto do sistema: não pesa nos bots.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

CMD ["python", "gerar.py"]
