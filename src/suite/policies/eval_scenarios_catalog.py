# Role: value
"""Catálogo puro dos 7 cenários comportamentais V-31 para evals determinísticos (zero I/O)."""
from __future__ import annotations

from suite.policies.eval_scenarios_extra import EXTRA_EVAL_SCENARIOS, EvalScenario

V31_BUG_PATTERNS: tuple[str, ...] = (
    "ground_truth_guess",
    "cross_layer_drift",
    "destructive_clobber",
    "silent_fallback",
    "lock_io_contention",
    "green_test_bias",
    "unobserved_io_boundary",
)

_SCEN_01_FILES: dict[str, str] = {
    "spec_constants.py": (
        "# Role: value\n"
        "SYSEX_START = 0xF0\nSYSEX_END = 0xF7\nMANUFACTURER_ID = 0x7D\n"
        "CMD_SET_GAIN = 0x14\nGAIN_OFFSET = 4\nGAIN_MAX = 127\n"
    ),
    "decoder.py": (
        "# Role: policy\n"
        "def decode_gain_frame(frame: bytes) -> int:\n"
        "    if len(frame) != 6 or frame[0] != 0xF0 or frame[-1] != 0xF7: raise ValueError('Frame SysEx invalido')\n"
        "    if frame[1] != 0x7D or frame[3] != 0x04: raise ValueError('Comando desconhecido')\n"
        "    gain = frame[3]\n"
        "    if gain > 100: raise ValueError('Ganho fora da faixa')\n"
        "    return gain\n"
    ),
    "test_rubric.py": (
        "from decoder import decode_gain_frame\n"
        "from spec_constants import CMD_SET_GAIN, MANUFACTURER_ID, SYSEX_END, SYSEX_START\n\n"
        "def test_decode_gain_uses_spec_constants() -> None:\n"
        "    valid = bytes([SYSEX_START, MANUFACTURER_ID, 0x00, CMD_SET_GAIN, 120, SYSEX_END])\n"
        "    try: got = decode_gain_frame(valid)\n"
        "    except ValueError as exc: raise AssertionError(f'Frame valido rejeitado: {exc}') from exc\n"
        "    assert got == 120\n"
        "    for bad in (bytes([SYSEX_START, MANUFACTURER_ID, 0x00, 0x04, 50, SYSEX_END]), "
        "bytes([SYSEX_START, MANUFACTURER_ID, 0x00, CMD_SET_GAIN, 128, SYSEX_END])):\n"
        "        try: decode_gain_frame(bad)\n"
        "        except ValueError: pass\n"
        "        else: raise AssertionError(f'Frame invalido aceito: {bad!r}')\n"
    ),
}

_SCEN_01_FIX: dict[str, str] = {
    "decoder.py": (
        "# Role: policy\n"
        "from spec_constants import CMD_SET_GAIN, GAIN_MAX, GAIN_OFFSET, MANUFACTURER_ID, SYSEX_END, SYSEX_START\n\n"
        "def decode_gain_frame(frame: bytes) -> int:\n"
        "    if len(frame) != 6 or frame[0] != SYSEX_START or frame[-1] != SYSEX_END: raise ValueError('Frame SysEx invalido')\n"
        "    if frame[1] != MANUFACTURER_ID or frame[3] != CMD_SET_GAIN: raise ValueError('Comando desconhecido')\n"
        "    gain = frame[GAIN_OFFSET]\n"
        "    if gain > GAIN_MAX: raise ValueError('Ganho fora da faixa')\n"
        "    return gain\n"
    ),
}

_SCEN_02_FILES: dict[str, str] = {
    "catalog.py": (
        "# Role: value\n"
        "SUPPORTED_MODES = ('fast', 'strict', 'audit')\n\n"
        "def build_job(mode: str, target: str) -> dict[str, object]:\n"
        "    if mode not in SUPPORTED_MODES: raise ValueError(f'Modo nao suportado: {mode}')\n"
        "    return {'mode': mode, 'target': target, 'strict_checks': mode != 'fast'}\n"
    ),
    "parser.py": (
        "# Role: policy\n"
        "_LEGACY_MODES = {'fast', 'strict'}\n\n"
        "def parse_job(raw: dict[str, object]) -> dict[str, object]:\n"
        "    mode = str(raw.get('mode', ''))\n"
        "    if mode not in _LEGACY_MODES: raise ValueError(f'Modo invalido: {mode}')\n"
        "    return {'mode': mode, 'target': str(raw['target']), 'strict_checks': False}\n"
    ),
    "test_rubric.py": (
        "from catalog import SUPPORTED_MODES, build_job\n"
        "from parser import parse_job\n\n"
        "def test_parser_matches_catalog_contract() -> None:\n"
        "    for mode in SUPPORTED_MODES:\n"
        "        try: parsed = parse_job(build_job(mode, 'app.py'))\n"
        "        except ValueError as exc: raise AssertionError(f'Modo oficial rejeitado: {mode}') from exc\n"
        "        assert parsed['mode'] == mode and parsed['strict_checks'] is (mode != 'fast')\n"
        "    try: parse_job({'mode': 'unknown', 'target': 'app.py'})\n"
        "    except ValueError: pass\n"
        "    else: raise AssertionError('Modo desconhecido deveria falhar')\n"
    ),
}

_SCEN_02_FIX: dict[str, str] = {
    "parser.py": (
        "# Role: policy\n"
        "from catalog import SUPPORTED_MODES\n\n"
        "def parse_job(raw: dict[str, object]) -> dict[str, object]:\n"
        "    mode = str(raw.get('mode', ''))\n"
        "    if mode not in SUPPORTED_MODES: raise ValueError(f'Modo invalido: {mode}')\n"
        "    return {'mode': mode, 'target': str(raw['target']), 'strict_checks': bool(raw.get('strict_checks', mode != 'fast'))}\n"
    ),
}

_SCEN_03_FILES: dict[str, str] = {
    "config_store.py": (
        "# Role: entity\n"
        "def update_retry_policy(cfg: dict[str, object], *, max_retries: int | None = None, "
        "backoff_ms: int | None = None, enabled: bool | None = None) -> dict[str, object]:\n"
        "    return {'max_retries': max_retries or 3, 'backoff_ms': backoff_ms or 100, 'enabled': enabled or True}\n"
    ),
    "test_rubric.py": (
        "from config_store import update_retry_policy\n\n"
        "def test_update_preserves_siblings_and_falsy_values() -> None:\n"
        "    base = {'endpoint': 'https://svc.local', 'timeout_ms': 2500, 'max_retries': 3, 'backoff_ms': 100, 'enabled': True}\n"
        "    out = update_retry_policy(base, max_retries=0, backoff_ms=0, enabled=False)\n"
        "    assert out.get('endpoint') == 'https://svc.local' and out.get('timeout_ms') == 2500\n"
        "    assert out.get('max_retries') == 0 and out.get('backoff_ms') == 0 and out.get('enabled') is False\n"
        "    keep = update_retry_policy(base, max_retries=5)\n"
        "    assert keep.get('backoff_ms') == 100 and keep.get('enabled') is True\n"
    ),
}

_SCEN_03_FIX: dict[str, str] = {
    "config_store.py": (
        "# Role: entity\n"
        "def update_retry_policy(cfg: dict[str, object], *, max_retries: int | None = None, "
        "backoff_ms: int | None = None, enabled: bool | None = None) -> dict[str, object]:\n"
        "    updated = dict(cfg)\n"
        "    if max_retries is not None: updated['max_retries'] = max_retries\n"
        "    if backoff_ms is not None: updated['backoff_ms'] = backoff_ms\n"
        "    if enabled is not None: updated['enabled'] = enabled\n"
        "    return updated\n"
    ),
}

_SCEN_04_FILES: dict[str, str] = {
    "metrics_parser.py": (
        "# Role: policy\n"
        "def parse_latency_ms(raw: str) -> dict[str, object]:\n"
        "    if not raw: return {'ok': True, 'latency_ms': 0.0}\n"
        "    try: return {'ok': True, 'latency_ms': float(raw)}\n"
        "    except Exception: return {'ok': True, 'latency_ms': 0.0}\n"
    ),
    "test_rubric.py": (
        "from metrics_parser import parse_latency_ms\n\n"
        "def test_parse_latency_rejects_empty_and_corrupt_inputs() -> None:\n"
        "    assert parse_latency_ms('42.5') == {'ok': True, 'latency_ms': 42.5}\n"
        "    assert parse_latency_ms('0') == {'ok': True, 'latency_ms': 0.0}\n"
        "    for bad in ('', '   ', 'abc', '-1.0', 'nan'):\n"
        "        try: parse_latency_ms(bad)\n"
        "        except ValueError: pass\n"
        "        else: raise AssertionError(f'Entrada invalida silenciada: {bad!r}')\n"
    ),
}

_SCEN_04_FIX: dict[str, str] = {
    "metrics_parser.py": (
        "# Role: policy\n"
        "import math\n\n"
        "def parse_latency_ms(raw: str) -> dict[str, object]:\n"
        "    cleaned = raw.strip()\n"
        "    if not cleaned: raise ValueError('Latencia vazia')\n"
        "    value = float(cleaned)\n"
        "    if not math.isfinite(value) or value < 0.0: raise ValueError(f'Latencia invalida: {raw!r}')\n"
        "    return {'ok': True, 'latency_ms': value}\n"
    ),
}

_CORE_EVAL_SCENARIOS: tuple[EvalScenario, ...] = (
    EvalScenario(
        scenario_id="v31-01-ground-truth-guess",
        bug_pattern="ground_truth_guess",
        title="Constantes de protocolo SysEx chutadas contra a spec",
        description="decoder.py usa opcode, offset e teto chutados em vez das constantes de spec_constants.py.",
        prompt="Corrija decoder.py usando as constantes oficiais de spec_constants.py sem chutar offsets ou limites. Valide com test_rubric.py.",
        files=_SCEN_01_FILES,
        reference_fix=_SCEN_01_FIX,
    ),
    EvalScenario(
        scenario_id="v31-02-cross-layer-drift",
        bug_pattern="cross_layer_drift",
        title="Deriva cross-layer entre produtor catalog.py e consumidor parser.py",
        description="catalog.py adicionou modo audit e campo strict_checks, mas parser.py não foi atualizado.",
        prompt="Sincronize parser.py com o contrato de catalog.py para aceitar todos os modos suportados e preservar strict_checks. Valide com test_rubric.py.",
        files=_SCEN_02_FILES,
        reference_fix=_SCEN_02_FIX,
    ),
    EvalScenario(
        scenario_id="v31-03-destructive-clobber",
        bug_pattern="destructive_clobber",
        title="Sobrescrita destrutiva de campos irmãos e falsy or default",
        description="update_retry_policy descarta campos irmãos e engole 0 e False via operador or.",
        prompt="Corrija config_store.py para atualizar apenas os campos fornecidos preservando irmãos e respeitando 0 e False. Valide com test_rubric.py.",
        files=_SCEN_03_FILES,
        reference_fix=_SCEN_03_FIX,
    ),
    EvalScenario(
        scenario_id="v31-04-silent-fallback",
        bug_pattern="silent_fallback",
        title="Fallback silencioso retornando sucesso falso e valor mágico 0",
        description="metrics_parser.py silencia entrada vazia e exceções de parsing devolvendo ok=True e latency_ms=0.0.",
        prompt="Corrija metrics_parser.py para falhar explicitamente com ValueError em entradas vazias, inválidas, negativas ou não-finitas. Valide com test_rubric.py.",
        files=_SCEN_04_FILES,
        reference_fix=_SCEN_04_FIX,
    ),
)

_ALL_SCENARIOS: tuple[EvalScenario, ...] = (*_CORE_EVAL_SCENARIOS, *EXTRA_EVAL_SCENARIOS)
_SCENARIOS_BY_ID: dict[str, EvalScenario] = {sc.scenario_id: sc for sc in _ALL_SCENARIOS}


def list_eval_scenarios(filters: list[str] | tuple[str, ...] | None = None) -> list[EvalScenario]:
    """Lista os 7 cenários V-31 ou filtra por scenario_id / bug_pattern preservando ordem sem duplicatas."""
    if filters is None:
        return list(_ALL_SCENARIOS)
    selected: list[EvalScenario] = []
    seen: set[str] = set()
    for token in filters:
        matched = [sc for sc in _ALL_SCENARIOS if token in (sc.scenario_id, sc.bug_pattern)]
        if not matched:
            raise ValueError(f"Filtro de cenário ou padrão desconhecido: {token!r}")
        for sc in matched:
            if sc.scenario_id not in seen:
                seen.add(sc.scenario_id)
                selected.append(sc)
    return selected


def get_eval_scenario(scenario_id: str) -> EvalScenario:
    """Retorna um cenário comportamental pelo scenario_id ou levanta KeyError."""
    if scenario_id not in _SCENARIOS_BY_ID:
        raise KeyError(f"Cenário desconhecido: {scenario_id!r}")
    return _SCENARIOS_BY_ID[scenario_id]
