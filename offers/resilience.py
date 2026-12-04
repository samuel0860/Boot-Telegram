"""Nova tentativa com espera e disjuntor por loja (Mercado Livre, Shopee, Amazon, TikTok Shop).

- `RetryTransport` fica por baixo do cliente HTTP de cada loja: erro de rede, tempo esgotado, 5xx e 429 são
  tentados de novo poucas vezes, com espera crescente (respeita `Retry-After`, no máximo 10 s).
- Disjuntor: várias falhas seguidas de UMA loja (rede/5xx, depois das novas tentativas) abrem o disjuntor só
  dela por alguns minutos. Enquanto aberto, o ciclo do bot pula essa loja e segue com as outras; passado o
  tempo, a próxima chamada é uma prova: se passar, fecha; se falhar, abre de novo.
- 429 (limite de uso) é tentado de novo, mas NÃO conta para o disjuntor: é limite da credencial de quem
  chamou, não queda da loja.
- O estado fica em memória do processo (sem tabela nova). O resultado de cada ciclo guarda `stores_down`,
  que é o que o painel, o alerta e o endpoint de saúde mostram.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable

import httpx

logger = logging.getLogger(__name__)

STORE_NAMES = {"mercadolivre": "Mercado Livre", "shopee": "Shopee", "amazon": "Amazon", "tiktok": "TikTok Shop",
               "aliexpress": "AliExpress"}
RETRY_STATUS = {500, 502, 503, 504}        # + 429, tratado à parte
MAX_RETRY_AFTER = 10.0


class StoreDown(httpx.ConnectError):
    """Disjuntor aberto: a chamada nem sai."""


class Breaker:
    def __init__(self, *, threshold: int = 5, cooldown: float = 300.0, clock: Callable[[], float] = time.monotonic):
        self.threshold, self.cooldown, self._clock = threshold, cooldown, clock
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def allow(self, store: str) -> bool:
        with self._lock:
            opened = self._opened_at.get(store)
            return opened is None or self._clock() - opened >= self.cooldown

    def is_open(self, store: str) -> bool:
        return not self.allow(store)

    def retry_in(self, store: str) -> float:
        with self._lock:
            opened = self._opened_at.get(store)
            return 0.0 if opened is None else max(0.0, self.cooldown - (self._clock() - opened))

    def success(self, store: str) -> None:
        with self._lock:
            self._failures.pop(store, None)
            self._opened_at.pop(store, None)

    def failure(self, store: str) -> bool:
        """Conta uma falha. Devolve True se esta falha abriu (ou reabriu) o disjuntor."""
        with self._lock:
            n = self._failures.get(store, 0) + 1
            self._failures[store] = n
            probing = store in self._opened_at
            if n >= self.threshold or probing:
                self._opened_at[store] = self._clock()
                return True
            return False

    def down(self) -> list[str]:
        """Chaves das lojas com o disjuntor aberto agora."""
        return [s for s in list(self._opened_at) if self.is_open(s)]

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._opened_at.clear()


breaker = Breaker()


def name_of(store: str) -> str:
    return STORE_NAMES.get(store, store)


def down_message(store: str, in_seconds: float | None = None) -> str:
    wait = breaker.retry_in(store) if in_seconds is None else in_seconds
    minutes = max(1, round(wait / 60))
    return (f"{name_of(store)} está fora do ar no momento (várias falhas seguidas). "
            f"O bot segue com as outras lojas e tenta a {name_of(store)} de novo em cerca de {minutes} min.")


class RetryTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport, store: str, *, attempts: int = 3,
                 delays: tuple[float, ...] = (1.0, 3.0), sleep: Callable[[float], None] = time.sleep,
                 brk: Breaker | None = None):
        self.inner, self.store, self.attempts, self.delays, self._sleep = inner, store, attempts, delays, sleep
        self._breaker = brk or breaker

    def _wait(self, attempt: int, response: httpx.Response | None) -> float:
        base = self.delays[min(attempt, len(self.delays) - 1)] if self.delays else 0.0
        if response is not None and response.status_code == 429:
            try:
                base = max(base, min(float(response.headers.get("retry-after", "")), MAX_RETRY_AFTER))
            except ValueError:
                pass
        return base + random.uniform(0, base * 0.2)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self._breaker.allow(self.store):
            raise StoreDown(f"{name_of(self.store)} fora do ar (disjuntor aberto)", request=request)
        response: httpx.Response | None = None
        error: Exception | None = None
        for attempt in range(self.attempts):
            response, error = None, None
            try:
                response = self.inner.handle_request(request)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                error = exc
            else:
                if response.status_code != 429 and response.status_code not in RETRY_STATUS:
                    self._breaker.success(self.store)
                    return response
            if attempt < self.attempts - 1:
                delay = self._wait(attempt, response)
                if response is not None:
                    response.close()
                logger.warning("%s: falha temporária (%s), nova tentativa em %.1fs", name_of(self.store),
                               error.__class__.__name__ if error else response.status_code, delay)
                self._sleep(delay)
        # esgotou as tentativas
        if response is not None and response.status_code == 429:
            return response                      # limite de uso da credencial: não é queda da loja
        if self._breaker.failure(self.store):
            logger.error("Disjuntor aberto: %s com falhas seguidas (rede/5xx). Pausa de %d min só nessa loja.",
                         name_of(self.store), round(self._breaker.cooldown / 60))
        if response is not None:
            return response
        raise error  # type: ignore[misc]

    def close(self) -> None:
        self.inner.close()


def wrap(transport: httpx.BaseTransport | None, store: str) -> httpx.BaseTransport | None:
    """Rede de verdade (transport=None): com nova tentativa e disjuntor. Transporte de teste: como veio."""
    if transport is not None:
        return transport
    return RetryTransport(httpx.HTTPTransport(), store)
