"""Busca manual ("Buscar ofertas agora") sem estourar o tempo do servidor web.

Um ciclo com muitas palavras-chave pode levar mais de 2 minutos, e o nginx corta a página em 120 s (erro 504).
Aqui o ciclo roda numa thread própria; quem pediu espera até `wait` segundos pelo resultado. Se ainda não
terminou, a página volta na hora e o ciclo continua em segundo plano (o resultado aparece em "Última busca").
Se já houver uma busca manual rodando para o mesmo bot, não começa outra: espera a que está em andamento.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from offers import collector

logger = logging.getLogger(__name__)
DEFAULT_WAIT = 90.0          # abaixo do limite de 120 s do nginx

_lock = threading.Lock()
_running: dict[int, _Job] = {}


class _Job:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: collector.CycleResult | None = None


def run(bot_id: int, *, wait: float = DEFAULT_WAIT, runner: Callable[..., collector.CycleResult] | None = None,
        **kwargs) -> collector.CycleResult | None:
    """Roda (ou acompanha) o ciclo do bot. Devolve o resultado, ou None se ainda estiver rodando."""
    runner = runner or collector.run_cycle
    with _lock:
        job = _running.get(bot_id)
        if job is None:
            job = _Job()
            _running[bot_id] = job
            threading.Thread(target=_work, args=(bot_id, job, runner, kwargs), daemon=True,
                             name=f"busca-manual-{bot_id}").start()
    return job.result if job.done.wait(wait) else None


def is_running(bot_id: int) -> bool:
    with _lock:
        return bot_id in _running


def _work(bot_id: int, job: _Job, runner, kwargs) -> None:
    try:
        job.result = runner(bot_id, **kwargs)
    except Exception:  # noqa: BLE001
        logger.exception("Busca manual do bot %s falhou", bot_id)
        res = collector.CycleResult()
        res.errors.append("a busca falhou; veja o histórico")
        job.result = res
    finally:
        with _lock:
            _running.pop(bot_id, None)
        job.done.set()
