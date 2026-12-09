"""Busca manual em segundo plano: não deixa a página estourar o tempo do nginx (504)."""
import threading
import time

from offers import collector, manual_run


def _result():
    r = collector.CycleResult()
    r.collected = 5
    return r


def test_fast_cycle_returns_result():
    res = manual_run.run(901, wait=5, runner=lambda bot_id, **kw: _result())
    assert res is not None and res.collected == 5 and not manual_run.is_running(901)


def test_slow_cycle_returns_none_and_keeps_running_without_starting_a_second_one():
    gate, calls = threading.Event(), []

    def slow(bot_id, **kw):
        calls.append(bot_id)
        gate.wait(5)
        return _result()

    assert manual_run.run(902, wait=0.1, runner=slow) is None      # a página volta na hora
    assert manual_run.is_running(902)
    assert manual_run.run(902, wait=0.1, runner=slow) is None      # clique repetido: não começa outro ciclo
    assert calls == [902]
    gate.set()
    for _ in range(50):
        if not manual_run.is_running(902):
            break
        time.sleep(0.1)
    assert not manual_run.is_running(902)


def test_failure_in_cycle_is_reported_not_raised():
    def boom(bot_id, **kw):
        raise RuntimeError("x")

    res = manual_run.run(903, wait=5, runner=boom)
    assert res is not None and res.errors and not manual_run.is_running(903)
