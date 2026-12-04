"""Cliente da API de afiliados da AliExpress (Affiliate Open Platform / Portals).

ATENÇÃO — o que foi e o que NÃO foi verificado: os nomes de métodos, parâmetros e campos abaixo vêm de
documentação e exemplos de terceiros (a documentação oficial não abriu na pesquisa). Os testes usam respostas
SIMULADAS. Antes de depender disto, rode "Testar conexão" no painel com credenciais reais; se algum campo
tiver outro nome, o ajuste é só neste arquivo.

Credenciais (portals.aliexpress.com → Ferramentas → API de afiliados → criar app):
- App Key e App Secret;
- Tracking ID = o ID de rastreio do SEU portal de afiliado. É ele que garante a comissão.

Fluxo (API "sync", sem login OAuth: o app de afiliado assina cada chamada):
1. GET/POST https://api-sg.aliexpress.com/sync com method=aliexpress.affiliate.product.query;
2. assinatura = HMAC-SHA256(secret, chaves ordenadas "chave+valor" juntas) em hex maiúsculo;
3. cada produto já traz promotion_link (link de afiliado com o seu tracking_id); se faltar, usa
   aliexpress.affiliate.link.generate.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx

from offers import resilience
from offers.mercadolivre import Product

API = "https://api-sg.aliexpress.com/sync"
PLATFORM = "aliexpress"
CENT = Decimal("0.01")
CURRENCY = "BRL"
COUNTRY = "BR"
LANGUAGE = "PT"

# ordenação aceita pela busca (valores do campo sort); "relevance" = não envia
SORT_PARAMS = {"relevance": None, "orders": "LAST_VOLUME_DESC", "price_asc": "SALE_PRICE_ASC",
               "price_desc": "SALE_PRICE_DESC", "commission": "COMMISSION_RATE_DESC"}
SORT_LABELS = {"relevance": "Relevância", "orders": "Mais vendidos", "price_asc": "Menor preço",
               "price_desc": "Maior preço", "commission": "Maior comissão"}
FIELDS = ("product_id,product_title,product_main_image_url,product_detail_url,promotion_link,target_sale_price,"
          "target_original_price,discount,commission_rate,second_level_category_id,first_level_category_id,"
          "evaluate_rate,lastest_volume")


class AliExpressError(Exception):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


class AliExpressAuthError(AliExpressError):
    pass


ERRORS = {
    "InvalidAppKey": "App Key inválida (confira no portal de afiliados da AliExpress)",
    "IncompleteSignature": "assinatura incompleta — confira o App Secret",
    "InvalidSignature": "assinatura inválida — confira o App Secret",
    "IllegalAccessToken": "acesso recusado pela AliExpress — confira as credenciais",
    "AppCallLimit": "limite de chamadas da AliExpress atingido — aumente o intervalo de busca",
    "ApiCallLimit": "limite de chamadas da AliExpress atingido — aumente o intervalo de busca",
    "InvalidTrackingId": "Tracking ID inválido (confira o ID de rastreio do seu portal de afiliado)",
    "MissingParameter": "parâmetro obrigatório ausente",
    "InvalidParameter": "parâmetro inválido",
}
AUTH_CODES = {"InvalidAppKey", "IncompleteSignature", "InvalidSignature", "IllegalAccessToken",
              "InvalidTrackingId", "25", "26", "27", "29"}
LIMIT_CODES = {"AppCallLimit", "ApiCallLimit", "7", "ApiCallLimit.Minute", "ApiCallLimit.Day"}


def sign(params: dict[str, Any], secret: str) -> str:
    """HMAC-SHA256 das chaves ordenadas (chave+valor, sem separador), hex maiúsculo."""
    base = "".join(f"{k}{params[k]}" for k in sorted(params) if k != "sign" and params[k] is not None)
    return hmac.new(secret.encode(), base.encode(), hashlib.sha256).hexdigest().upper()


def _money(value: Any) -> Decimal | None:
    try:
        v = Decimal(str(value).replace(",", ".").strip()).quantize(CENT)
        return v if v > 0 else None
    except (InvalidOperation, TypeError, ValueError, AttributeError):
        return None


def _discount(value: Any) -> int:
    try:
        return int(str(value).replace("%", "").strip() or 0)
    except ValueError:
        return 0


def _get(d: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(d, dict):
            return None
        d = d.get(key)
    return d


def to_product(item: dict, source: str | None = None) -> Product | None:
    pid = item.get("product_id")
    price = _money(item.get("target_sale_price") or item.get("target_app_sale_price"))
    if not pid or price is None:
        return None
    original = _money(item.get("target_original_price"))
    if original is None:
        pct = _discount(item.get("discount"))
        if 0 < pct < 100:
            original = (price / (Decimal(100 - pct) / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
    url = item.get("product_detail_url") or f"https://pt.aliexpress.com/item/{pid}.html"
    cat = item.get("second_level_category_id") or item.get("first_level_category_id")
    return Product(
        external_id=str(pid),
        title=str(item.get("product_title") or "")[:300] or "Produto AliExpress",
        url=url,
        image=item.get("product_main_image_url"),
        price=price,
        original_price=original if original and original > price else None,
        category_id=str(cat) if cat else None,
        free_shipping=False,
        source=source,
        raw=item,
        platform=PLATFORM,
        affiliate_url=item.get("promotion_link") or None,
    )


class AliExpressClient:
    def __init__(self, app_key: str, app_secret: str, tracking_id: str, *, timeout: float = 20.0,
                 transport: httpx.BaseTransport | None = None, clock=time.time):
        if not app_key or not app_secret or not tracking_id:
            raise AliExpressAuthError("Informe a App Key, o App Secret e o Tracking ID da AliExpress no painel.")
        self.app_key = app_key.strip()
        self._secret = app_secret.strip()
        self.tracking_id = tracking_id.strip()
        self._clock = clock
        self._http = httpx.Client(timeout=timeout, transport=resilience.wrap(transport, "aliexpress"),
                                  headers={"User-Agent": "telegram-vendas/1.0"})

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _call(self, method: str, params: dict[str, Any]) -> dict:
        # a AliExpress espera o horário em milissegundos (a doc de terceiros cita também "yyyy-MM-dd HH:mm:ss")
        body: dict[str, Any] = {"app_key": self.app_key, "method": method, "sign_method": "sha256",
                                "timestamp": str(int(self._clock() * 1000)), "v": "2.0",
                                "tracking_id": self.tracking_id, **{k: v for k, v in params.items() if v is not None}}
        body["sign"] = sign(body, self._secret)
        try:
            r = self._http.post(API, data=body)
        except httpx.HTTPError as exc:
            raise AliExpressError(f"Falha de conexão com a AliExpress: {exc.__class__.__name__}") from exc
        try:
            data = r.json()
        except ValueError:
            data = {}
        err = data.get("error_response") if isinstance(data, dict) else None
        if err or r.status_code >= 400:
            err = err or {}
            code = str(err.get("sub_code") or err.get("code") or "") or None
            raw_msg = err.get("sub_msg") or err.get("msg") or err.get("message") or f"HTTP {r.status_code}"
            msg = ERRORS.get(code or "") or raw_msg
            tail = f" (código {code})" if code else ""
            if code in AUTH_CODES or r.status_code in (401, 403):
                raise AliExpressAuthError(f"AliExpress: {msg}{tail}", code)
            raise AliExpressError(f"AliExpress: {msg}{tail}", code)
        return data

    @staticmethod
    def _result(data: dict, method: str) -> dict:
        resp = data.get(method.replace(".", "_") + "_response") or {}
        res = resp.get("resp_result") or {}
        code = str(res.get("resp_code", "200"))
        if code != "200":
            msg = ERRORS.get(code) or res.get("resp_msg") or "erro desconhecido"
            cls = AliExpressAuthError if code in AUTH_CODES else AliExpressError
            raise cls(f"AliExpress: {msg} (código {code})", code)
        return res.get("result") or {}

    # --------------------------------------------------------------- fontes
    def search(self, *, keywords: str | None = None, category_ids: str | None = None, sort: str = "orders",
               min_price: Decimal | None = None, page: int = 1, source: str | None = None) -> list[Product]:
        method = "aliexpress.affiliate.product.query"
        params: dict[str, Any] = {
            "fields": FIELDS, "page_no": max(1, min(int(page), 50)), "page_size": 20, "target_currency": CURRENCY,
            "target_language": LANGUAGE, "ship_to_country": COUNTRY, "keywords": (keywords or "")[:200] or None,
            "category_ids": category_ids or None, "sort": SORT_PARAMS.get(sort),
            "min_sale_price": int(min_price * 100) if min_price else None}
        result = self._result(self._call(method, params), method)
        items = _get(result, "products", "product") or []
        out = [to_product(i, source) for i in items if isinstance(i, dict)]
        found = [p for p in out if p]
        missing = [p for p in found if not p.affiliate_url]
        if missing:
            links = self.links([p.url for p in missing])
            for p in missing:
                p.affiliate_url = links.get(p.url)
        return [p for p in found if p.affiliate_url]    # sem link de afiliado não vale postar

    def links(self, urls: list[str]) -> dict[str, str]:
        method = "aliexpress.affiliate.link.generate"
        result = self._result(self._call(method, {"promotion_link_type": 0, "source_values": ",".join(urls[:50])}),
                              method)
        out: dict[str, str] = {}
        for x in _get(result, "promotion_links", "promotion_link") or []:
            if isinstance(x, dict) and x.get("source_value") and x.get("promotion_link"):
                out[str(x["source_value"])] = str(x["promotion_link"])
        return out

    def test_connection(self) -> list[tuple[str, bool, str]]:
        steps: list[tuple[str, bool, str]] = []
        try:
            found = self.search(keywords="fone bluetooth")
        except AliExpressError as exc:
            steps.append(("Autenticação e busca de ofertas", False, str(exc)))
            return steps
        steps.append(("Autenticação e busca de ofertas", bool(found), f"{len(found)} produtos"))
        if found:
            p = found[0]
            steps.append(("Link de afiliado", bool(p.affiliate_url),
                          f"{p.title[:50]} — R$ {p.price} · {p.affiliate_url}"))
        return steps
