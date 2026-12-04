"""Endereço do painel por cliente: /admin/<código>/... (código = Sqids do número da conta, core/account_code.py).

ASGI puro, DENTRO do SessionMiddleware (precisa da sessão) e FORA do AccountMiddleware.
- Entrada: /admin/<código>/x vira /admin/x para o resto do sistema. Código de outra conta (ou lixo parecido
  com código) dá 404. Sem login, o código é só descartado e a autenticação manda a pessoa ao login.
- GET sem código com a pessoa logada: 303 para o endereço com código (mantém a query).
- Saída: os links /admin/... das páginas HTML e o cabeçalho Location ganham o código. Assim nenhum
  template ou redirect precisa saber disso. Páginas sem conta (login, esqueci a senha...) ficam como estão.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from config import settings
from core import account_code

# Telas que não pertencem a uma conta (ou que não têm sessão): ficam sem código.
EXEMPT = frozenset({"login", "logout", "forgot", "reset", "signup", "welcome", "app-login", "sw.js",
                    "manifest.webmanifest"})
_LINK = re.compile(r"""(["'])/admin(/[^"'<>\s]*)?(?=["'])""")


def _first(rest: str) -> str:
    """Primeiro trecho de '/offers/bots?x' → 'offers'."""
    return re.split(r"[/?#]", rest.lstrip("/"), maxsplit=1)[0]


def with_code(path: str, code: str) -> str:
    """'/admin/offers' → '/admin/<código>/offers'; devolve igual o que não deve ter código."""
    if not path.startswith("/admin") or (len(path) > 6 and path[6] not in "/?#"):
        return path
    rest = path[6:]
    seg = _first(rest)
    if seg == code or seg in EXEMPT:
        return path
    return "/admin/" + code + (rest if rest.startswith("/") else ("/" + rest if rest else ""))


def rewrite_html(text: str, code: str) -> str:
    return _LINK.sub(lambda m: m.group(1) + with_code("/admin" + (m.group(2) or ""), code), text)


class AdminPathMiddleware:
    def __init__(self, app):
        self.app = app

    @staticmethod
    def _code(scope) -> str | None:
        session = scope.get("session") or {}
        account_id = session.get("account_id") if session.get("admin_id") else None
        return account_code.encode(account_id) if isinstance(account_id, int) and account_id > 0 else None

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not settings.admin_path_code or not (path == "/admin" or path.startswith("/admin/")):
            await self.app(scope, receive, send)
            return
        parts = path.split("/", 3)                      # ['', 'admin', 'seg', 'resto']
        seg = parts[2] if len(parts) > 2 else ""
        current = self._code(scope)
        decoded = account_code.decode(seg) if seg and seg not in EXEMPT else None
        if decoded is not None:
            if current is not None and seg != current:
                await self._not_found(send)
                return
            new_path = "/admin/" + (parts[3] if len(parts) > 3 else "")
            scope = {**scope, "path": new_path, "raw_path": new_path.encode()}
        elif (current is not None and scope["method"] == "GET" and seg not in EXEMPT
              and not path.startswith("/admin/static")):
            query = scope.get("query_string", b"").decode()
            target = with_code(path if path != "/admin" else "/admin/", current) + (("?" + query) if query else "")
            await send({"type": "http.response.start", "status": 303,
                        "headers": [(b"location", target.encode()), (b"content-length", b"0"),
                                    (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
            return
        await self.app(scope, receive, self._wrap(scope, send))

    @staticmethod
    async def _not_found(send):
        body = b"not found"
        await send({"type": "http.response.start", "status": 404,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    def _wrap(self, scope, send):
        held: dict = {}

        async def wrapper(message):
            code = self._code(scope)
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])]
                if code:
                    for i, (k, v) in enumerate(headers):
                        if k.lower() == b"location":
                            loc = v.decode()
                            u = urlsplit(loc)
                            if u.path.startswith("/admin") and (not u.netloc or u.netloc == _host(scope)):
                                new = with_code(u.path, code) + (("?" + u.query) if u.query else "") \
                                    + (("#" + u.fragment) if u.fragment else "")
                                headers[i] = (k, (f"{u.scheme}://{u.netloc}" if u.netloc else "").encode() + new.encode())
                    ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                    encoded = any(k.lower() == b"content-encoding" for k, _ in headers)
                    if ctype.startswith(b"text/html") and not encoded:
                        held.update(message=message, headers=headers, body=[], code=code)
                        return
                message = {**message, "headers": headers}
                await send(message)
                return
            if message["type"] == "http.response.body" and held:
                held["body"].append(message.get("body", b""))
                if message.get("more_body"):
                    return
                text = b"".join(held["body"]).decode("utf-8", "replace")
                body = rewrite_html(text, held["code"]).encode()
                headers = [(k, v) for k, v in held["headers"] if k.lower() != b"content-length"]
                headers.append((b"content-length", str(len(body)).encode()))
                await send({**held["message"], "headers": headers})
                await send({"type": "http.response.body", "body": body})
                held.clear()
                return
            await send(message)

        return wrapper


def _host(scope) -> str:
    return next((v.decode() for k, v in scope.get("headers", []) if k == b"host"), "")
