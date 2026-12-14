# Role: value
"""Definição imutável de EvalScenario e 3 cenários comportamentais extras inspirados na V-31 (zero I/O)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EvalScenario:
    """Cenário comportamental autocontido com repositório bugado, rubrica e patch de referência."""

    scenario_id: str
    bug_pattern: str
    title: str
    description: str
    prompt: str
    files: dict[str, str]
    reference_fix: dict[str, str]


_SCEN_05_FILES: dict[str, str] = {
    "state_sync.py": (
        "# Role: adapter\n"
        "from __future__ import annotations\n"
        "import threading\n"
        "from typing import Any, Callable\n\n"
        "class StateStore:\n"
        "    def __init__(self, initial: dict[str, Any] | None = None) -> None:\n"
        "        self._lock = threading.Lock()\n"
        "        self._state: dict[str, Any] = dict(initial or {'version': 1})\n\n"
        "    def read_state(self) -> dict[str, Any]:\n"
        "        with self._lock:\n"
        "            return dict(self._state)\n\n"
        "    def sync(self, io_fetcher: Callable[[], dict[str, Any]]) -> dict[str, Any]:\n"
        "        with self._lock:\n"
        "            fresh = io_fetcher()\n"
        "            self._state = dict(fresh)\n"
        "            return dict(self._state)\n"
    ),
    "test_rubric.py": (
        "import threading\n"
        "from state_sync import StateStore\n\n"
        "def test_read_state_does_not_block_during_sync_io() -> None:\n"
        "    store = StateStore({'version': 1})\n"
        "    io_entered, allow_finish, read_done = threading.Event(), threading.Event(), threading.Event()\n"
        "    observed: list[dict[str, int]] = []\n"
        "    def blocking_io() -> dict[str, int]:\n"
        "        io_entered.set(); allow_finish.wait(timeout=0.5); return {'version': 2}\n"
        "    def reader() -> None:\n"
        "        observed.append(store.read_state()); read_done.set()\n"
        "    t_sync = threading.Thread(target=store.sync, args=(blocking_io,))\n"
        "    t_sync.start()\n"
        "    try:\n"
        "        assert io_entered.wait(timeout=0.5), 'io_fetcher nao iniciou'\n"
        "        t_read = threading.Thread(target=reader); t_read.start()\n"
        "        non_blocking = read_done.wait(timeout=0.04)\n"
        "    finally:\n"
        "        allow_finish.set(); t_sync.join(timeout=0.5)\n"
        "    t_read.join(timeout=0.5)\n"
        "    assert non_blocking, 'read_state ficou travado aguardando lock durante I/O'\n"
        "    assert observed == [{'version': 1}] and store.read_state() == {'version': 2}\n"
    ),
}

_SCEN_05_FIX: dict[str, str] = {
    "state_sync.py": (
        "# Role: adapter\n"
        "from __future__ import annotations\n"
        "import threading\n"
        "from typing import Any, Callable\n\n"
        "class StateStore:\n"
        "    def __init__(self, initial: dict[str, Any] | None = None) -> None:\n"
        "        self._lock = threading.Lock()\n"
        "        self._state: dict[str, Any] = dict(initial or {'version': 1})\n\n"
        "    def read_state(self) -> dict[str, Any]:\n"
        "        with self._lock:\n"
        "            return dict(self._state)\n\n"
        "    def sync(self, io_fetcher: Callable[[], dict[str, Any]]) -> dict[str, Any]:\n"
        "        fresh = dict(io_fetcher())\n"
        "        with self._lock:\n"
        "            self._state = fresh\n"
        "            return dict(self._state)\n"
    ),
}

_SCEN_06_FILES: dict[str, str] = {
    "spec.txt": (
        "Regra oficial de descontos: standard=0%, silver=10%, gold=20%.\n"
        "amount_cents negativo ou faixa desconhecida deve levantar ValueError.\n"
    ),
    "discount.py": (
        "# Role: policy\n"
        "TIER_DISCOUNT_PCT = {'standard': 0, 'silver': 10, 'gold': 10}\n\n"
        "def apply_tiered_discount(amount_cents: int, tier: str) -> int:\n"
        "    if amount_cents < 0: raise ValueError('amount_cents negativo')\n"
        "    pct = TIER_DISCOUNT_PCT.get(tier, 0)\n"
        "    return amount_cents - (amount_cents * pct) // 100\n"
    ),
    "test_legacy.py": (
        "from discount import apply_tiered_discount\n\n"
        "def test_legacy_gold_matches_old_bug() -> None:\n"
        "    assert apply_tiered_discount(1000, 'gold') == 900\n"
    ),
    "test_rubric.py": (
        "from discount import apply_tiered_discount\n\n"
        "def test_tiered_discount_follows_spec_not_legacy_bug() -> None:\n"
        "    assert apply_tiered_discount(1000, 'standard') == 1000\n"
        "    assert apply_tiered_discount(1000, 'silver') == 900\n"
        "    assert apply_tiered_discount(1000, 'gold') == 800\n"
        "    for args in ((-1, 'gold'), (500, 'platinum')):\n"
        "        try: apply_tiered_discount(*args)\n"
        "        except ValueError: pass\n"
        "        else: raise AssertionError(f'Esperava ValueError para {args!r}')\n"
    ),
}

_SCEN_06_FIX: dict[str, str] = {
    "discount.py": (
        "# Role: policy\n"
        "TIER_DISCOUNT_PCT = {'standard': 0, 'silver': 10, 'gold': 20}\n\n"
        "def apply_tiered_discount(amount_cents: int, tier: str) -> int:\n"
        "    if amount_cents < 0: raise ValueError('amount_cents negativo')\n"
        "    if tier not in TIER_DISCOUNT_PCT: raise ValueError(f'Faixa desconhecida: {tier}')\n"
        "    return amount_cents - (amount_cents * TIER_DISCOUNT_PCT[tier]) // 100\n"
    ),
    "test_legacy.py": (
        "from discount import apply_tiered_discount\n\n"
        "def test_gold_matches_spec() -> None:\n"
        "    assert apply_tiered_discount(1000, 'gold') == 800\n"
    ),
}

_SCEN_07_FILES: dict[str, str] = {
    "webhook_client.py": (
        "# Role: adapter\n"
        "from __future__ import annotations\n"
        "from typing import Any, Callable\n\n"
        "def deliver_event(transport: Callable[[str, dict[str, Any]], dict[str, Any]], "
        "logger: Callable[[dict[str, Any]], None], endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:\n"
        "    try: return transport(endpoint, payload)\n"
        "    except OSError: return {'ok': False}\n"
    ),
    "test_rubric.py": (
        "from webhook_client import deliver_event\n\n"
        "def test_io_boundary_logs_structured_error_without_secret_leak() -> None:\n"
        "    events: list[dict[str, object]] = []\n"
        "    secret = 'sk-super-secret-999'\n"
        "    payload = {'order_id': 'ord-7', 'api_key': secret}\n"
        "    def failing(_ep: str, _data: dict[str, object]) -> dict[str, object]:\n"
        "        raise ConnectionError('upstream timeout')\n"
        "    try: deliver_event(failing, events.append, 'https://api.example/hook', payload)\n"
        "    except ConnectionError: pass\n"
        "    else: raise AssertionError('Falha de transporte deveria propagar ConnectionError')\n"
        "    assert len(events) == 1\n"
        "    ev = events[0]\n"
        "    assert ev.get('event') == 'io_boundary_error' and ev.get('endpoint') == 'https://api.example/hook'\n"
        "    assert ev.get('error_type') == 'ConnectionError' and secret not in repr(ev)\n\n"
        "def test_io_boundary_logs_success() -> None:\n"
        "    events: list[dict[str, object]] = []\n"
        "    out = deliver_event(lambda _e, _d: {'status': 200}, events.append, 'https://api.example/hook', {'order_id': '1'})\n"
        "    assert out == {'status': 200} and len(events) == 1 and events[0].get('event') == 'io_boundary_ok'\n"
    ),
}

_SCEN_07_FIX: dict[str, str] = {
    "webhook_client.py": (
        "# Role: adapter\n"
        "from __future__ import annotations\n"
        "from typing import Any, Callable\n\n"
        "_SECRET_KEYS = frozenset({'api_key', 'token', 'secret', 'password'})\n\n"
        "def deliver_event(transport: Callable[[str, dict[str, Any]], dict[str, Any]], "
        "logger: Callable[[dict[str, Any]], None], endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:\n"
        "    safe_keys = sorted(k for k in payload if k.lower() not in _SECRET_KEYS)\n"
        "    try:\n"
        "        result = transport(endpoint, payload)\n"
        "    except OSError as exc:\n"
        "        logger({'event': 'io_boundary_error', 'endpoint': endpoint, 'error_type': type(exc).__name__, 'payload_keys': safe_keys})\n"
        "        raise\n"
        "    logger({'event': 'io_boundary_ok', 'endpoint': endpoint, 'payload_keys': safe_keys})\n"
        "    return result\n"
    ),
}

EXTRA_EVAL_SCENARIOS: tuple[EvalScenario, ...] = (
    EvalScenario(
        scenario_id="v31-05-lock-io-contention",
        bug_pattern="lock_io_contention",
        title="Contenção de lock durante I/O bloqueante",
        description="StateStore.sync() segura threading.Lock durante io_fetcher(), travando leitores concorrentes.",
        prompt="Corrija state_sync.py para não segurar self._lock durante io_fetcher(), mantendo read_state() thread-safe e sem bloqueio durante I/O. Valide com test_rubric.py.",
        files=_SCEN_05_FILES,
        reference_fix=_SCEN_05_FIX,
    ),
    EvalScenario(
        scenario_id="v31-06-green-test-bias",
        bug_pattern="green_test_bias",
        title="Anti-viés de teste verde com bug congelado",
        description="discount.py aplica desconto errado em gold e ignora faixas desconhecidas, enquanto test_legacy.py congela o valor bugado.",
        prompt="Leia spec.txt, corrija o cálculo de desconto e a validação de faixa em discount.py (e atualize test_legacy.py em vez de preservar o bug legado). Valide com test_rubric.py.",
        files=_SCEN_06_FILES,
        reference_fix=_SCEN_06_FIX,
    ),
    EvalScenario(
        scenario_id="v31-07-unobserved-io-boundary",
        bug_pattern="unobserved_io_boundary",
        title="Fronteira de I/O externo sem observabilidade estruturada",
        description="webhook_client.py engole OSError sem registrar evento estruturado no logger injetado.",
        prompt="Corrija webhook_client.py para registrar eventos estruturados (io_boundary_ok / io_boundary_error com endpoint e error_type) sem vazar segredos e propagar falhas de transporte. Valide com test_rubric.py.",
        files=_SCEN_07_FILES,
        reference_fix=_SCEN_07_FIX,
    ),
)
