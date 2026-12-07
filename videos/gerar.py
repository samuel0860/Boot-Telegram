#!/usr/bin/env python3
"""Robô de vídeos do "Pegue a Promo": transforma ofertas reais em vídeos verticais (1080x1920, ~12 s)
para TikTok e Instagram Reels. Só GERA os arquivos numa pasta do servidor; quem posta é você.

Como funciona
- lê do banco (somente leitura) as ofertas que o bot já achou: com foto, desconto de verdade e vistas há pouco;
- monta 3 cenas com Pillow (gancho, produto e convite para o grupo) e junta tudo com o ffmpeg;
- salva em  SAIDA/AAAA-MM-DD/HHMM_<id>_<produto>.mp4  e uma legenda pronta (.txt) ao lado;
- apaga vídeos com mais de VIDEO_KEEP_DAYS dias, para o disco não encher.

Uso
    python gerar.py                 # fica rodando: gera VIDEOS_PER_DAY por dia, entre 06h e 22h (Brasília)
    python gerar.py --agora 3       # gera 3 vídeos agora e encerra
    python gerar.py --teste         # vídeo de exemplo (sem banco), para ver o visual
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

log = logging.getLogger("videos")
HERE = Path(__file__).parent
TZ = ZoneInfo("America/Sao_Paulo")
W, H, FPS = 1080, 1920, 30

# ---- configuração (variáveis de ambiente) ----------------------------------------------------------------
SAIDA = Path(os.environ.get("VIDEO_OUT_DIR", "/saida"))
GROUP_NAME = os.environ.get("VIDEO_GROUP_NAME", "Pegue a Promo")
GROUP_LINK = os.environ.get("VIDEO_GROUP_LINK", "").strip()      # vazio = "link na bio"
PER_DAY = int(os.environ.get("VIDEOS_PER_DAY", "6"))
SPACING_MIN = int(os.environ.get("VIDEO_SPACING_MINUTES", "90"))
MIN_DISCOUNT = int(os.environ.get("VIDEO_MIN_DISCOUNT", "30"))
MAX_DISCOUNT = int(os.environ.get("VIDEO_MAX_DISCOUNT", "75"))     # acima disso o "de" costuma ser inflado: anúncio reprovado
MAX_AGE_H = int(os.environ.get("VIDEO_MAX_AGE_HOURS", "48"))
KEEP_DAYS = int(os.environ.get("VIDEO_KEEP_DAYS", "14"))
HOURS = (int(os.environ.get("VIDEO_FROM_HOUR", "6")), int(os.environ.get("VIDEO_TO_HOUR", "22")))

# ---- visual (cores da logo) ------------------------------------------------------------------------------
NAVY, ORANGE, YELLOW, WHITE = (18, 32, 107), (255, 152, 0), (255, 213, 79), (255, 255, 255)
RED, GREEN, GRAY = (229, 57, 53), (22, 163, 74), (120, 126, 150)
FONT_BOLD = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"


@dataclass
class Offer:
    id: int
    title: str
    image_url: str
    price: Decimal
    original_price: Decimal
    discount: int
    link: str
    platform: str = ""


def font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)


def brl(v: Decimal) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def slug(text: str, n: int = 40) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n] or "oferta"


# ---------------------------------------------------------------------------------------------------------
# Cenas (imagens 1080x1920 feitas com Pillow)
# ---------------------------------------------------------------------------------------------------------
def background() -> Image.Image:
    """Degradê laranja → amarelo, como a logo, com raios de sol suaves."""
    img = Image.new("RGB", (W, H))
    px = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        px.line([(0, y), (W, y)], fill=tuple(int(ORANGE[i] + (YELLOW[i] - ORANGE[i]) * t) for i in range(3)))
    rays = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(rays)
    cx, cy = W // 2, int(H * 0.42)
    for k in range(18):
        a0, a1 = k * 20, k * 20 + 10
        import math
        pts = [(cx, cy)] + [(cx + 2600 * math.cos(math.radians(a)), cy + 2600 * math.sin(math.radians(a)))
                            for a in (a0, a1)]
        d.polygon(pts, fill=(255, 255, 255, 38))
    return Image.alpha_composite(img.convert("RGBA"), rays).convert("RGB")


def logo(size: int) -> Image.Image:
    img = Image.open(HERE / "assets" / "logo.png").convert("RGBA")
    img = img.resize((size, int(size * img.height / img.width)), Image.LANCZOS)
    mask = Image.new("L", (img.width * 3, img.height * 3), 0)          # recorta só o círculo (tira o fundo branco)
    ImageDraw.Draw(mask).ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
    img.putalpha(mask.resize(img.size, Image.LANCZOS))
    return img


def paste_logo(img: Image.Image, size: int, center_y: int) -> None:
    lg = logo(size)
    img.paste(lg, ((W - lg.width) // 2, center_y - lg.height // 2), lg)


def centered(d: ImageDraw.ImageDraw, y: int, text: str, f, fill, shadow: bool = True, max_w: int = W - 100) -> int:
    size = f.size
    while d.textlength(text, font=f) > max_w and size > 20:     # encolhe a letra até caber na tela
        size -= 2
        f = f.font_variant(size=size)
    box = d.textbbox((0, 0), text, font=f)
    x = (W - (box[2] - box[0])) // 2
    if shadow:
        d.text((x + 4, y + 5), text, font=f, fill=(0, 0, 0, 70))
    d.text((x, y), text, font=f, fill=fill)
    return box[3] - box[1]


def wrap(d: ImageDraw.ImageDraw, text: str, f, width: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if d.textlength(trial, font=f) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .,;-") + "…"
    return lines


def badge(img: Image.Image, cx: int, cy: int, r: int, text: str, sub: str = "") -> None:
    d = ImageDraw.Draw(img)
    d.ellipse([cx - r + 6, cy - r + 8, cx + r + 6, cy + r + 8], fill=(0, 0, 0, 60))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=RED, outline=WHITE, width=10)
    f = font(int(r * 0.78))
    box = d.textbbox((0, 0), text, font=f)
    d.text((cx - (box[2] - box[0]) / 2, cy - (box[3] - box[1]) / 2 - (r * 0.12 if sub else 0) - box[1] / 2),
           text, font=f, fill=WHITE)
    if sub:
        fs = font(int(r * 0.26))
        sb = d.textbbox((0, 0), sub, font=fs)
        d.text((cx - (sb[2] - sb[0]) / 2, cy + r * 0.38), sub, font=fs, fill=WHITE)


def scene_hook(o: Offer) -> Image.Image:
    img = background()
    paste_logo(img, 620, 330)
    d = ImageDraw.Draw(img, "RGBA")
    centered(d, 650, "ACHOU PROMO!", font(150), NAVY)
    badge(img, W // 2, 1130, 300, f"-{o.discount}%", "DE DESCONTO")
    d = ImageDraw.Draw(img, "RGBA")
    centered(d, 1540, "Olha o que o Pombo achou", font(62), NAVY, shadow=False)
    centered(d, 1630, "para você hoje", font(62), NAVY, shadow=False)
    return img


def fetch_image(url: str) -> Image.Image | None:
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        if len(r.content) > 15_000_000:
            return None
        return ImageOps.exif_transpose(Image.open(BytesIO(r.content))).convert("RGB")
    except Exception as exc:  # noqa: BLE001
        log.warning("imagem indisponível (%s): %s", url[:80], exc)
        return None


def scene_product(o: Offer, photo: Image.Image) -> Image.Image:
    img = background()
    d = ImageDraw.Draw(img, "RGBA")
    # cartão branco com a foto
    card = (60, 150, W - 60, 1010)
    d.rounded_rectangle((card[0] + 6, card[1] + 10, card[2] + 6, card[3] + 10), 48, fill=(0, 0, 0, 55))
    d.rounded_rectangle(card, 48, fill=WHITE)
    box = (card[2] - card[0] - 60, card[3] - card[1] - 60)
    ph = ImageOps.contain(photo, box, Image.LANCZOS)
    img.paste(ph, (card[0] + 30 + (box[0] - ph.width) // 2, card[1] + 30 + (box[1] - ph.height) // 2))
    badge(img, card[2] - 90, card[1] + 40, 130, f"-{o.discount}%")
    d = ImageDraw.Draw(img, "RGBA")
    # título
    ft = font(58)
    y = 1070
    for line in wrap(d, o.title, ft, W - 160, 2):
        centered(d, y, line, ft, NAVY, shadow=False)
        y += 74
    # preços
    old = f"de {brl(o.original_price)}"
    fo = font(54, bold=False)
    ow = d.textlength(old, font=fo)
    ox, oy = (W - ow) / 2, 1250
    d.text((ox, oy), old, font=fo, fill=GRAY)
    d.line([(ox, oy + 36), (ox + ow, oy + 36)], fill=RED, width=6)
    centered(d, 1330, "por apenas", font(52, bold=False), NAVY, shadow=False)
    centered(d, 1400, brl(o.price), font(170), NAVY)
    centered(d, 1640, "Link do grupo no final do vídeo", font(46, bold=False), NAVY, shadow=False)
    centered(d, 1800, "Preço e estoque sujeitos a alteração.", font(34, bold=False), (90, 70, 20), shadow=False)
    return img


def scene_cta() -> Image.Image:
    img = background()
    paste_logo(img, 760, 520)
    d = ImageDraw.Draw(img, "RGBA")
    centered(d, 960, "Quer promoções assim", font(78), NAVY)
    centered(d, 1055, "todo dia? É de graça!", font(78), NAVY)
    d.rounded_rectangle((70, 1220, W - 70, 1440), 70, fill=NAVY)
    centered(d, 1262, f"Entre no grupo {GROUP_NAME}", font(60), WHITE, shadow=False, max_w=W - 220)
    if GROUP_LINK:
        centered(d, 1352, GROUP_LINK.replace("https://", ""), font(46), YELLOW, shadow=False, max_w=W - 220)
    else:
        centered(d, 1352, "Link na bio", font(50), YELLOW, shadow=False)
    centered(d, 1560, "Ofertas verificadas todos os dias", font(52, bold=False), NAVY, shadow=False)
    return img


# ---------------------------------------------------------------------------------------------------------
# Vídeo (ffmpeg)
# ---------------------------------------------------------------------------------------------------------
SCENES = (3.0, 6.0, 4.0)     # segundos de cada cena
FADE = 0.4


def render_video(scenes: list[Image.Image], out: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for i, im in enumerate(scenes):
            p = Path(tmp) / f"s{i}.png"
            im.save(p)
            paths.append(p)
        cmd = ["nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-threads", "1"]
        for p, dur in zip(paths, SCENES):
            cmd += ["-i", str(p)]   # 1 quadro: o zoompan gera todos os demais
        parts, labels = [], []
        for i, dur in enumerate(SCENES):
            frames = int((dur + FADE) * FPS)
            zoom = "min(zoom+0.0006,1.07)" if i != 1 else "min(zoom+0.0004,1.05)"
            parts.append(f"[{i}:v]zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},"
                         f"setsar=1,format=yuv420p[v{i}]")
            labels.append(f"[v{i}]")
        off1 = SCENES[0]
        off2 = off1 + SCENES[1]
        parts.append(f"[v0][v1]xfade=transition=slideleft:duration={FADE}:offset={off1}[x1]")
        parts.append(f"[x1][v2]xfade=transition=fade:duration={FADE}:offset={off2}[vout]")
        cmd += ["-filter_complex", ";".join(parts), "-map", "[vout]", "-r", str(FPS), "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
        subprocess.run(cmd, check=True, timeout=600)


def caption(o: Offer) -> str:
    link = GROUP_LINK or "(link do grupo na bio)"
    return (f"🔥 {o.title[:90]}\n"
            f"De {brl(o.original_price)} por {brl(o.price)} ({o.discount}% OFF)\n\n"
            f"👉 Quer promoções assim todo dia? Entre no grupo {GROUP_NAME}: {link}\n\n"
            "#promocao #oferta #achadinhos #desconto #economia #shopee #pegueapromo\n"
            "(Preço e estoque sujeitos a alteração.)\n")


def make(o: Offer, folder: Path, now: datetime) -> Path | None:
    photo = fetch_image(o.image_url)
    if photo is None:
        return None
    day = folder / now.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    out = day / f"{now.strftime('%H%M')}_{o.id}_{slug(o.title)}.mp4"
    render_video([scene_hook(o), scene_product(o, photo), scene_cta()], out)
    out.with_suffix(".txt").write_text(caption(o), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------------------------------------
# Escolha das ofertas e rotina
# ---------------------------------------------------------------------------------------------------------
def db_url() -> str:
    return os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")


def candidates(done: set[int]) -> list[Offer]:
    import psycopg
    sql = """select id, title, image_url, price, original_price, discount_pct, coalesce(affiliate_url, product_url), platform
             from promo_offers
             where image_url is not null and original_price is not null and price_note is null
               and discount_pct between %s and %s and last_seen_at > now() - make_interval(hours => %s)
             order by discount_pct desc, coalesce(sold, 0) desc limit 60"""
    with psycopg.connect(db_url(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("set default_transaction_read_only = on")
        cur.execute(sql, (MIN_DISCOUNT, MAX_DISCOUNT, MAX_AGE_H))
        rows = cur.fetchall()
    return [Offer(*r) for r in rows if r[0] not in done]


def load_state() -> dict:
    f = SAIDA / ".estado.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {"done": [], "last": None}


def save_state(st: dict) -> None:
    SAIDA.mkdir(parents=True, exist_ok=True)
    (SAIDA / ".estado.json").write_text(json.dumps({"done": st["done"][-2000:], "last": st["last"]}))


def cleanup() -> None:
    cutoff = datetime.now(TZ).date() - timedelta(days=KEEP_DAYS)
    for d in SAIDA.glob("20??-??-??"):
        try:
            if datetime.strptime(d.name, "%Y-%m-%d").date() < cutoff:
                shutil.rmtree(d)
                log.info("apagado %s (mais de %s dias)", d.name, KEEP_DAYS)
        except ValueError:
            pass


def generate(n: int) -> int:
    st = load_state()
    made = 0
    seen_titles: set[str] = set()
    for o in candidates(set(st["done"])):
        if made >= n:
            break
        key = slug(o.title, 25)
        if key in seen_titles:      # evita o mesmo produto de vários vendedores no mesmo lote
            continue
        seen_titles.add(key)
        started = time.time()
        try:
            out = make(o, SAIDA, datetime.now(TZ))
        except Exception:  # noqa: BLE001
            log.exception("falha ao gerar o vídeo da oferta %s", o.id)
            out = None
        st["done"].append(o.id)     # mesmo se falhar, não tenta de novo a mesma oferta
        if out:
            made += 1
            log.info("vídeo pronto: %s (%.0f s)", out, time.time() - started)
    st["last"] = datetime.now(TZ).isoformat() if made else st["last"]
    save_state(st)
    return made


def today_count() -> int:
    d = SAIDA / datetime.now(TZ).strftime("%Y-%m-%d")
    return len(list(d.glob("*.mp4"))) if d.exists() else 0


def loop() -> None:
    log.info("Robô de vídeos ligado: %s/dia, 1 a cada %s min, entre %sh e %sh. Pasta: %s",
             PER_DAY, SPACING_MIN, HOURS[0], HOURS[1], SAIDA)
    while True:
        try:
            now = datetime.now(TZ)
            st = load_state()
            last = datetime.fromisoformat(st["last"]) if st.get("last") else None
            due = last is None or now - last >= timedelta(minutes=SPACING_MIN)
            if HOURS[0] <= now.hour < HOURS[1] and today_count() < PER_DAY and due:
                generate(1)
            cleanup()
        except Exception:  # noqa: BLE001
            log.exception("erro no ciclo do robô de vídeos")
        time.sleep(300)


def sample_offer() -> Offer:
    return Offer(0, "Fone de Ouvido Bluetooth sem fio com cancelamento de ruído", "", Decimal("59.90"),
                 Decimal("149.90"), 60, "https://exemplo.com")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [videos] %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--agora", type=int, metavar="N", help="gera N vídeos agora e encerra")
    ap.add_argument("--teste", action="store_true", help="vídeo de exemplo, sem banco")
    a = ap.parse_args()
    if a.teste:
        o = sample_offer()
        ph = Image.new("RGB", (900, 900), (230, 235, 250))
        ImageDraw.Draw(ph).ellipse((150, 150, 750, 750), fill=(18, 32, 107))
        out = SAIDA / "teste" / "exemplo.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        render_video([scene_hook(o), scene_product(o, ph), scene_cta()], out)
        print(out)
    elif a.agora:
        print(f"{generate(a.agora)} vídeo(s) gerado(s) em {SAIDA}")
    else:
        loop()
