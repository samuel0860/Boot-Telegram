"""Campos da configuração de um bot de ofertas, para quem edita fora do painel (API do app).

Os nomes, limites e textos de ajuda são os mesmos da página do bot no site (aba "Busca e filtros",
"Modelo do post" e "WhatsApp"); os limites são os mesmos que `offers.config.parse` aplica.
Aqui também ficam a leitura dos valores salvos (já no formato do app) e a validação do que o app envia:
o resultado é o dicionário de `offer_bots.config` que o painel gravaria.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from offers import aliexpress, amazon, post_template, shopee
from offers import config as offer_config

# --------------------------------------------------------------------------- #
# Lojas (ordem e nomes iguais aos do fluxo do bot)
# --------------------------------------------------------------------------- #
STORES = (
    # chave, nome, sigla, nome curto, chave da config
    ("shopee", "Shopee", "S", "Shopee", "src_shopee"),
    ("mercadolivre", "Mercado Livre", "ML", "M. Livre", "src_mercadolivre"),
    ("amazon", "Amazon", "a", "Amazon", "src_amazon"),
    ("tiktok", "TikTok Shop", "T", "TikTok", "src_tiktok"),
    ("aliexpress", "AliExpress", "Ali", "AliExpress", "src_aliexpress"),
)
STORE_KEYS = {key: cfg_key for key, _, _, _, cfg_key in STORES}

MODES = [
    {"value": "auto", "label": "Automático — publica as melhores",
     "help": "O bot escolhe as melhores ofertas e publica sozinho."},
    {"value": "manual", "label": "Manual — você aprova cada uma",
     "help": "As ofertas ficam em “Aguardando” até você tocar em Publicar."},
]
RANK_BY = [
    {"value": "discount", "label": "Maior desconto primeiro",
     "help": "Sai primeiro o maior % de desconto."},
    {"value": "score", "label": "Pontuação: desconto + comissão + nota + vendas",
     "help": "Soma desconto, comissão, nota e vendas — tende a dar mais comissão por post. Teste em 1 bot e compare."},
]


def choices(labels: dict[str, str]) -> list[dict]:
    return [{"value": k, "label": v} for k, v in labels.items()]


SORTS = {"shopee": shopee.SORT_LABELS, "amazon": amazon.SORT_LABELS, "tiktok": offer_config.TIKTOK_SORTS,
         "aliexpress": aliexpress.SORT_LABELS}

# --------------------------------------------------------------------------- #
# Campos numéricos (mín./máx. = os de offer_config.parse)
# --------------------------------------------------------------------------- #
INT_FIELDS: dict[str, dict[str, Any]] = {
    "interval_minutes": {"label": "Buscar a cada", "unit": "minutos", "min": 10, "max": 1440,
                         "help": "De quanto em quanto tempo o bot procura ofertas novas nas lojas."},
    "max_posts_per_cycle": {"label": "Posts por busca", "unit": "máximo", "min": 1, "max": 20,
                            "help": "Quantas ofertas, no máximo, vão para a fila a cada busca "
                                    "(as de maior desconto primeiro)."},
    "spacing_seconds": {"label": "Intervalo entre posts", "unit": "segundos", "min": 15, "max": 3600,
                        "help": "Tempo mínimo entre um post e outro no Telegram, para o grupo não ficar lotado "
                                "de uma vez."},
    "no_repeat_days": {"label": "Não repetir produto", "unit": "dias", "min": 0, "max": 365,
                       "help": "Depois de publicar um produto, espera esses dias antes de poder publicá-lo de novo."},
    "repost_min_drop": {"label": "Repetir só se o preço cair", "unit": "%", "min": 0, "max": 90,
                        "help": "Passado o prazo de “Não repetir produto”, o produto só volta se o preço estiver pelo "
                                "menos essa porcentagem abaixo do preço do último post. 0 = volta sempre."},
    "diverse_hours": {"label": "Comparar com o que saiu nas últimas", "unit": "horas", "min": 1, "max": 720,
                      "help": "Usado por “Produtos diversos”: não publica nada parecido com o que saiu neste "
                              "período."},
    "min_discount": {"label": "Desconto mínimo", "unit": "%", "min": 0, "max": 95,
                     "help": "Só entram ofertas com pelo menos esse desconto."},
    "tiktok_min_commission": {"label": "Comissão mínima (TikTok Shop)", "unit": "%", "min": 0, "max": 80,
                              "help": "Só entram produtos do TikTok Shop com pelo menos essa comissão."},
}
WA_FIELDS: dict[str, dict[str, Any]] = {
    "warmup_days": {"key": "wa_warmup_days", "label": "Dias de aquecimento", "unit": "dias", "min": 0, "max": 30,
                    "help": "0 = direto no ritmo normal."},
    "warmup_per_day": {"key": "wa_warmup_per_day", "label": "Ofertas por dia no aquecimento", "unit": "ofertas",
                       "min": 1, "max": 10, "help": "Máximo 10."},
    "max_per_window": {"key": "wa_max_per_window", "label": "Depois: quantas ofertas…", "unit": "ofertas",
                       "min": 1, "max": 10, "help": "Máximo 10."},
    "window_hours": {"key": "wa_window_hours", "label": "…a cada quantas horas", "unit": "horas", "min": 1,
                     "max": 12, "help": "Antigo: use o campo em minutos."},   # mantido para apps já publicados
    "window_minutes": {"key": "wa_window_minutes", "label": "…a cada quantos minutos", "unit": "minutos", "min": 5,
                       "max": 720, "help": "Mínimo 5 · 30 = meia hora."},
    "max_per_day": {"key": "wa_max_per_day", "label": "Limite por dia", "unit": "ofertas", "min": 1, "max": 60,
                    "help": "Máximo 60."},
    "group_delay_seconds": {"key": "wa_group_delay_seconds", "label": "Espera entre grupos", "unit": "segundos",
                            "min": 5, "max": 120, "help": "Mínimo 5."},
    "max_age_hours": {"key": "wa_max_age_hours", "label": "Descartar oferta parada há mais de", "unit": "horas",
                      "min": 1, "max": 48, "help": "Oferta que espera mais que isso na fila do WhatsApp não é enviada "
                                                   "(o preço pode ter mudado)."},
}
PRICE_FIELDS = {
    "min_price": {"label": "Preço mínimo", "unit": "R$", "help": "0 = sem limite."},
    "max_price": {"label": "Preço máximo", "unit": "R$", "help": "0 = sem limite."},
}
BOOL_FIELDS = {
    "diverse": {"label": "Produtos diversos",
                "help": "Não publica produtos iguais ou parecidos (mesmo de lojas ou vendedores diferentes): nem na "
                        "mesma busca, nem parecidos com o que já saiu nas últimas horas. Também alterna entre as "
                        "palavras-chave, categorias e lojas, em vez de só a de maior desconto."},
    "skip_fake": {"label": "Detector de desconto falso",
                  "help": "Não publica sozinho quando o preço “com desconto” é o mesmo que a loja já cobrava nos "
                          "últimos dias (o “De” foi inflado). A oferta continua na lista com o aviso, e você pode "
                          "publicar manualmente."},
    "track_links": {"label": "Medir por grupo e horário (Shopee)",
                    "help": "O link de afiliado sai com marcações (sub_id) do bot, do canal (tg/wa) e da hora "
                            "(ex.: h20). No relatório de conversões da Shopee você vê o que cada grupo e horário "
                            "vendeu. A comissão não muda; se a Shopee falhar, sai o link normal."},
    "ml_require_affiliate": {"label": "Mercado Livre só com o meu link de afiliado",
                             "help": "Oferta do Mercado Livre sem o seu meli.la fica em “Aguardando” em vez de sair "
                                     "sozinha (sem ele a venda não paga comissão)."},
}
# Listas: (chave da config, máximo de itens, regra de cada item, texto do erro)
LIST_FIELDS: dict[str, dict[str, Any]] = {
    "blocked_words": {"label": "Palavras bloqueadas", "max_items": None, "max_chars": 2000,
                      "placeholder": "capinha, película, usado",
                      "help": "Produtos com essas palavras no nome são ignorados (ex.: capinha, usado, "
                              "recondicionado)."},
    "categories": {"label": "Categorias do Mercado Livre", "max_items": None, "max_chars": 500,
                   "pattern": r"^MLB\d+$", "placeholder": "MLB1234",
                   "help": "Mais vendidos das categorias. Use as da lista ou outros IDs MLB. Sem seleção, usa "
                           "categorias populares."},
    "keywords": {"label": "Palavras-chave (Mercado Livre)", "max_items": 10, "max_chars": 1000,
                 "placeholder": "air fryer, fone bluetooth", "help": "Até 10."},
    "shopee_keywords": {"label": "Palavras-chave (Shopee)", "max_items": 30, "max_chars": 1000,
                        "placeholder": "fone bluetooth, air fryer",
                        "help": "Até 30. Sem palavras nem categorias, pega as ofertas mais vendidas."},
    "shopee_categories": {"label": "Categorias da Shopee", "max_items": 10, "max_chars": 300,
                          "pattern": r"^\d+$", "placeholder": "100636, 100013",
                          "help": "IDs numéricos das categorias da Shopee (opcional)."},
    "amazon_keywords": {"label": "Palavras-chave (Amazon)", "max_items": 10, "max_chars": 1000,
                        "placeholder": "echo dot, kindle, air fryer",
                        "help": "Até 10. Sem nada preenchido, procura “oferta”."},
    "amazon_nodes": {"label": "Categorias da Amazon", "max_items": 10, "max_chars": 300,
                     "pattern": r"^\d+$", "placeholder": "16209062011, 16243890011",
                     "help": "Números do browse node da Amazon (opcional)."},
    "tiktok_keywords": {"label": "Palavras-chave (TikTok Shop)", "max_items": 10, "max_chars": 1000,
                        "placeholder": "fone bluetooth, skincare", "help": "Até 10. Vazio = maior comissão."},
    "aliexpress_keywords": {"label": "Palavras-chave (AliExpress)", "max_items": 10, "max_chars": 1000,
                            "placeholder": "fone bluetooth, relógio inteligente",
                            "help": "Até 10. Sem nada preenchido, procura “oferta”."},
}
CHOICE_FIELDS = {
    "mode": [m["value"] for m in MODES],
    "rank_by": [r["value"] for r in RANK_BY],
    "shopee_sort": list(SORTS["shopee"]),
    "amazon_sort": list(SORTS["amazon"]),
    "tiktok_sort": list(SORTS["tiktok"]),
    "aliexpress_sort": list(SORTS["aliexpress"]),
}
ACTIVE_HOURS = {"label": "Horário ativo", "placeholder": "08:00-23:00",
                "help": "Fora desse horário o bot não busca nem publica (ex.: não manda nada de madrugada). "
                        "Vazio = 24 horas. Formato 08:00-23:00."}
TEMPLATE_FIELDS = {
    "template": {"label": "Modelo", "max_length": 1500,
                 "help": "*negrito* · _itálico_ · ~riscado~ · linhas com marcador vazio somem. "
                         "Vale para o Telegram e o WhatsApp deste bot."},
    "default_headline": {"label": "Chamada fixa", "max_length": 120, "placeholder": "Automática",
                         "help": "Vazio = automática: o bot monta com o nome do produto e o desconto "
                                 "(ex.: “ECHO DOT COM 40% OFF”)."},
    "footer": {"label": "Rodapé", "max_length": 500, "help": "Marcador {rodape} · aviso de link de afiliado."},
}

SEARCH_KEYS = (set(INT_FIELDS) | set(PRICE_FIELDS) | set(BOOL_FIELDS) | set(LIST_FIELDS) | set(CHOICE_FIELDS)
               | {"active_hours", "stores"})


def field_specs() -> dict:
    """Tudo o que o formulário precisa para montar os campos (para GET /bots/options)."""
    defaults = offer_config.DEFAULT_CONFIG
    ints = {k: {**v, "default": int(defaults[k])} for k, v in INT_FIELDS.items()}
    prices = {k: {**v, "min": "0.00", "default": str(Decimal(defaults[k]).quantize(Decimal("0.01")))}
              for k, v in PRICE_FIELDS.items()}
    bools = {k: {**v, "default": defaults[k] == "1"} for k, v in BOOL_FIELDS.items()}
    lists = {k: {kk: vv for kk, vv in v.items()} for k, v in LIST_FIELDS.items()}
    wa = {k: {kk: vv for kk, vv in v.items() if kk != "key"} | {"default": int(defaults[v["key"]])}
          for k, v in WA_FIELDS.items()}
    return {"search": {"int": ints, "price": prices, "bool": bools, "list": lists,
                       "choice": {k: {"values": v, "default": defaults[k]} for k, v in CHOICE_FIELDS.items()},
                       "active_hours": {**ACTIVE_HOURS, "default": defaults["active_hours"]}},
            "whatsapp": wa, "template": TEMPLATE_FIELDS}


# --------------------------------------------------------------------------- #
# Leitura (valores salvos → formato do app)
# --------------------------------------------------------------------------- #
def _money(value: Decimal) -> str:
    return str(Decimal(value).quantize(Decimal("0.01")))


def search_values(cfg: offer_config.BotConfig, values: dict[str, str]) -> dict:
    """Busca e filtros do bot como o app mostra (listas em vez de texto separado por vírgula)."""
    return {
        "stores": {"mercadolivre": cfg.use_mercadolivre, "shopee": cfg.use_shopee, "amazon": cfg.use_amazon,
                   "tiktok": cfg.use_tiktok, "aliexpress": cfg.use_aliexpress},
        "mode": cfg.mode, "interval_minutes": cfg.interval_minutes, "max_posts_per_cycle": cfg.max_posts_per_cycle,
        "spacing_seconds": cfg.spacing_seconds, "no_repeat_days": cfg.no_repeat_days,
        "repost_min_drop": cfg.repost_min_drop, "diverse": cfg.diverse, "diverse_hours": cfg.diverse_hours,
        "active_hours": values.get("active_hours", "").strip(),
        "min_discount": cfg.min_discount, "min_price": _money(cfg.min_price), "max_price": _money(cfg.max_price),
        "blocked_words": offer_config.split_list(values.get("blocked_words", "")),
        "skip_fake": cfg.skip_fake, "rank_by": cfg.rank_by, "track_links": cfg.track_links,
        "ml_require_affiliate": cfg.ml_require_affiliate,
        "categories": list(cfg.categories), "keywords": list(cfg.keywords),
        "shopee_keywords": list(cfg.shopee_keywords), "shopee_categories": [str(c) for c in cfg.shopee_categories],
        "shopee_sort": cfg.shopee_sort,
        "amazon_keywords": list(cfg.amazon_keywords), "amazon_nodes": list(cfg.amazon_nodes),
        "amazon_sort": cfg.amazon_sort,
        "tiktok_keywords": list(cfg.tiktok_keywords), "tiktok_sort": cfg.tiktok_sort,
        "tiktok_min_commission": cfg.tiktok_min_commission,
        "aliexpress_keywords": list(cfg.aliexpress_keywords), "aliexpress_sort": cfg.aliexpress_sort,
    }


def whatsapp_values(cfg: offer_config.BotConfig) -> dict:
    vals = {k: getattr(cfg, v["key"]) for k, v in WA_FIELDS.items()}
    minutes = cfg.wa_window_minutes or cfg.wa_window_hours * 60   # 0 = vale a janela em horas
    vals["window_minutes"] = minutes
    vals["window_hours"] = max(1, min(12, -(-minutes // 60)))
    return vals


# --------------------------------------------------------------------------- #
# Validação (app → config do bot)
# --------------------------------------------------------------------------- #
def _int_value(raw: Any, spec: dict) -> tuple[int | None, str | None]:
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        return None, "Use um número inteiro."
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None, "Use um número inteiro."
    if not spec["min"] <= value <= spec["max"]:
        return None, f"Use um valor de {spec['min']} a {spec['max']}."
    return value, None


def _list_value(raw: Any, spec: dict) -> tuple[list[str] | None, str | None]:
    if isinstance(raw, str):
        items = offer_config.split_list(raw)
    elif isinstance(raw, list) and all(isinstance(i, str | int) and not isinstance(i, bool) for i in raw):
        items = [str(i).strip() for i in raw if str(i).strip()]
    else:
        return None, "Use uma lista de textos."
    items = list(dict.fromkeys(items))
    if any("," in i or "\n" in i for i in items):
        return None, "Cada item não pode ter vírgula."
    pattern = spec.get("pattern")
    if pattern:
        if pattern.startswith("^MLB"):
            items = [i.upper() for i in items]
        bad = [i for i in items if not re.fullmatch(pattern, i)]
        if bad:
            hint = "formato MLB1234" if pattern.startswith("^MLB") else "use os números das categorias"
            return None, f"Inválido: {', '.join(bad[:5])} ({hint})."
    if spec.get("max_items") and len(items) > spec["max_items"]:
        return None, f"No máximo {spec['max_items']} itens."
    if len(", ".join(items)) > spec["max_chars"]:
        return None, f"Texto muito longo (máx. {spec['max_chars']} caracteres)."
    return items, None


def parse_search(body: dict[str, Any], current: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Valida a parte da busca/filtros enviada (só os campos presentes mudam).

    Retorna (valores para offer_bots.config, erros por campo). Com erro, nada deve ser salvo.
    """
    out: dict[str, str] = {}
    errors: dict[str, str] = {}
    for key in body:
        if key not in SEARCH_KEYS:
            errors[key] = "Campo desconhecido."
    for key, spec in INT_FIELDS.items():
        if key in body:
            value, error = _int_value(body[key], spec)
            if error:
                errors[key] = error
            else:
                out[key] = str(value)
    for key in PRICE_FIELDS:
        if key in body:
            raw = body[key]
            try:
                if isinstance(raw, bool) or not isinstance(raw, int | float | str):
                    raise InvalidOperation
                value = Decimal(str(raw).replace(",", ".").strip() or "0")
                if not value.is_finite() or value < 0 or value > Decimal("9999999"):
                    raise InvalidOperation
                out[key] = str(value.quantize(Decimal("0.01")))
            except InvalidOperation:
                errors[key] = "Use um valor em reais, 0 ou maior (ex.: 49.90)."
    for key in BOOL_FIELDS:
        if key in body:
            if isinstance(body[key], bool):
                out[key] = "1" if body[key] else "0"
            else:
                errors[key] = "Use true ou false."
    for key, spec in LIST_FIELDS.items():
        if key in body:
            items, error = _list_value(body[key], spec)
            if error:
                errors[key] = error
            else:
                out[key] = ", ".join(items)
    for key, allowed in CHOICE_FIELDS.items():
        if key in body:
            if body[key] in allowed:
                out[key] = body[key]
            else:
                errors[key] = "Escolha uma das opções: " + ", ".join(allowed) + "."
    if "active_hours" in body:
        raw = body["active_hours"]
        if raw is None:
            raw = ""
        if not isinstance(raw, str) or (raw.strip() and offer_config.parse_hours(raw) == (None, None)):
            errors["active_hours"] = "Horário inválido: use o formato 08:00-23:00 (ou deixe vazio para 24h)."
        else:
            out["active_hours"] = raw.strip()
    if "stores" in body:
        stores = body["stores"]
        if not isinstance(stores, dict) or any(k not in STORE_KEYS or not isinstance(v, bool)
                                               for k, v in stores.items()):
            errors["stores"] = "Use {\"shopee\": true, \"mercadolivre\": false, \"amazon\": false, \"tiktok\": false, \"aliexpress\": false}."
        else:
            for key, on in stores.items():
                out[STORE_KEYS[key]] = "1" if on else "0"
    if "stores" not in errors:
        merged = {**current, **out}
        if not any(merged.get(cfg_key) == "1" for cfg_key in STORE_KEYS.values()):
            errors["stores"] = "Marque pelo menos uma loja (Mercado Livre, Shopee, Amazon, TikTok Shop ou AliExpress)."
    return out, errors


def parse_whatsapp(body: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Ritmo de envio do WhatsApp (só os campos presentes mudam)."""
    out: dict[str, str] = {}
    body = dict(body)
    if "window_hours" in body and "window_minutes" not in body:   # apps antigos: horas viram minutos
        try:
            body["window_minutes"] = int(str(body.pop("window_hours")).strip()) * 60
        except ValueError:
            body["window_minutes"] = "x"
    errors: dict[str, str] = {k: "Campo desconhecido." for k in body if k not in WA_FIELDS}
    for key, spec in WA_FIELDS.items():
        if key in body:
            value, error = _int_value(body[key], spec)
            if error:
                errors[key] = error
            else:
                out[spec["key"]] = str(value)
    return out, errors


def template_help() -> dict:
    return {
        "default_template": post_template.DEFAULT_TEMPLATE,
        "placeholders": [{"name": n, "token": "{" + n + "}", "description": d}
                         for n, d in post_template.PLACEHOLDERS.items()],
        "formatting": [{"syntax": "*texto*", "label": "negrito"}, {"syntax": "_texto_", "label": "itálico"},
                       {"syntax": "~texto~", "label": "riscado"}],
        "rules": ["O modelo precisa ter o marcador {link}.",
                  "Uma linha com marcador vazio some (ex.: sem cupom, some a linha do cupom).",
                  "Vale para o Telegram e o WhatsApp deste bot."],
        "fields": TEMPLATE_FIELDS,
    }
