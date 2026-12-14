# Role: adapter
"""Adaptador de filesystem e subprocessos silenciosos para runs e scorecards de evals comportamentais."""
from __future__ import annotations

import inspect, json, math, os, secrets, shlex, sys, time
from pathlib import Path
from typing import Any, Callable, Sequence

from suite.adapters.plugin_data_paths import (
    append_diagnostic_log, atomic_write_json_text, eval_runs_dir, eval_scorecards_dir,
)
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.eval_scenarios_catalog import EvalScenario
from suite.policies.eval_scoring_policy import validate_agent_command, validate_run_id

_FORBIDDEN_PATH_CHARS = ("\x00", "\r", "\n", "\u2028", "\u2029")
_FORBIDDEN_UNICODE_BREAKS = frozenset({"\u0085", "\u2028", "\u2029"})


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_UNICODE_BREAKS for ch in text)


def _is_finite_non_negative(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and float(value) >= 0.0


def _validate_scorecard_schema(data: Any, source: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("run_id"), str) or not data["run_id"].strip():
        raise ValueError(f"Scorecard de referência inválido (run_id): {source}")
    results = data.get("results")
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise ValueError(f"Scorecard de referência inválido (results): {source}")
    if "pass_at_1" not in data or not _is_finite_non_negative(data["pass_at_1"]):
        raise ValueError(f"Scorecard de referência inválido (pass_at_1): {source}")
    if "regression_rate" not in data or not _is_finite_non_negative(data["regression_rate"]):
        raise ValueError(f"Scorecard de referência inválido (regression_rate): {source}")
    return data


def _emit_diag(message: str, *, data_dir: str | Path | None = None) -> None:
    if data_dir is not None:
        append_diagnostic_log("eval_workspace_adapter", message, data_dir=data_dir)
    else:
        sys.stderr.write(f"[eval_workspace_adapter] {message}\n")


def _is_strictly_inside(base_dir: Path, target: Path) -> bool:
    base = base_dir.resolve(strict=False)
    resolved = target.resolve(strict=False)
    return resolved != base and resolved.is_relative_to(base)


def _assert_contained_relpath(base_dir: Path, raw_rel: str) -> Path:
    if not isinstance(raw_rel, str) or not raw_rel.strip():
        raise ValueError("Caminho relativo vazio não é permitido.")
    if any(ch in raw_rel for ch in _FORBIDDEN_PATH_CHARS):
        raise ValueError(f"Caminho contém caractere de controle proibido: {raw_rel!r}")
    normalized = raw_rel.replace("\\", "/")
    if normalized.startswith(("/", "~")) or ":" in normalized or Path(raw_rel).is_absolute():
        raise ValueError(f"Caminho absoluto ou com drive não é permitido: {raw_rel!r}")
    if any(part == ".." for part in normalized.split("/")):
        raise ValueError(f"Segmento '..' proibido em caminho relativo: {raw_rel!r}")
    target = (base_dir.resolve(strict=False) / normalized).resolve(strict=False)
    if not _is_strictly_inside(base_dir, target):
        raise ValueError(f"Caminho escapa do diretório base permitido: {raw_rel!r}")
    return target


def _assert_contained_existing_dir(base_dir: Path, raw_dir: str) -> Path:
    if not isinstance(raw_dir, str) or not raw_dir.strip() or any(ch in raw_dir for ch in _FORBIDDEN_PATH_CHARS):
        raise ValueError(f"scenario_dir inválido no manifesto: {raw_dir!r}")
    cand = Path(raw_dir).resolve(strict=False)
    if not _is_strictly_inside(base_dir, cand):
        raise ValueError(f"scenario_dir fora de run_dir: {raw_dir!r}")
    if not cand.is_dir():
        raise FileNotFoundError(f"Diretório de cenário não encontrado: {cand}")
    return cand


def _invoke_runner(
    runner: Callable[..., Any] | None, argv: list[str], *, cwd: str, timeout: int, env: dict[str, str] | None = None,
) -> Any:
    active_runner = runner if runner is not None else run_silent
    kwargs: dict[str, Any] = {"cwd": cwd, "timeout": timeout}
    if env is not None:
        kwargs["env"] = env
    try:
        sig = inspect.signature(active_runner)
    except (TypeError, ValueError) as exc:
        _emit_diag(f"Assinatura do runner indisponível ({exc}); passando kwargs completos.")
        return active_runner(argv, **kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return active_runner(argv, **kwargs)
    return active_runner(argv, **{k: v for k, v in kwargs.items() if k in sig.parameters})


def generate_eval_run_id(prefix: str = "eval") -> str:
    """Gera identificador seguro de execução validado por validate_run_id."""
    ts, short, clean_prefix = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), secrets.token_hex(3), prefix.strip()
    return validate_run_id(f"{clean_prefix}-{ts}-{short}" if clean_prefix else f"{ts}-{short}")


def materialize_eval_run(
    run_id: str, scenarios: Sequence[EvalScenario], mode: str, data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Materializa mini-repositórios isolados em $PLUGIN_DATA/eval_runs/<run_id>/ sem vazar gabarito."""
    clean_run_id = validate_run_id(run_id)
    run_dir = _assert_contained_relpath(eval_runs_dir(data_dir), clean_run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_scenarios: list[dict[str, Any]] = []
    for sc in scenarios:
        clean_sc_id = validate_run_id(sc.scenario_id)
        sdir = _assert_contained_relpath(run_dir, clean_sc_id)
        sdir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in sc.files.items():
            target = _assert_contained_relpath(sdir, rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        manifest_scenarios.append({
            "scenario_id": clean_sc_id, "bug_pattern": sc.bug_pattern, "title": sc.title,
            "description": sc.description, "prompt": sc.prompt,
            "scenario_dir": str(sdir), "rubric_file": str(sdir / "test_rubric.py"),
        })
    manifest: dict[str, Any] = {"run_id": clean_run_id, "mode": mode, "run_dir": str(run_dir), "scenarios": manifest_scenarios}
    manifest_path = run_dir / "manifest.json"
    atomic_write_json_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return {**manifest, "manifest_path": str(manifest_path)}


def load_eval_manifest(run_dir: str | Path) -> dict[str, Any]:
    """Carrega e valida manifest.json garantindo contenção estrita de cada scenario_dir em run_dir."""
    raw_run = str(run_dir)
    if not raw_run.strip() or any(ch in raw_run for ch in _FORBIDDEN_PATH_CHARS):
        raise ValueError(f"run_dir inválido: {run_dir!r}")
    base = Path(raw_run).expanduser().resolve(strict=False)
    manifest_path = base / "manifest.json"
    if not base.is_dir() or not manifest_path.is_file():
        raise FileNotFoundError(f"Manifesto de eval run não encontrado em {base}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("scenarios"), list):
        raise ValueError(f"manifest.json malformado em {manifest_path}")
    validated: list[dict[str, Any]] = []
    for entry in data["scenarios"]:
        if not isinstance(entry, dict):
            raise ValueError("Entrada de cenário inválida em manifest.json.")
        sc_id = validate_run_id(str(entry.get("scenario_id") or ""))
        raw_pat = entry.get("bug_pattern")
        if not isinstance(raw_pat, str) or not raw_pat.strip() or _has_control_chars(raw_pat):
            raise ValueError(f"bug_pattern inválido para cenário {sc_id!r}.")
        bug_pattern = raw_pat.strip()
        sdir = _assert_contained_existing_dir(base, str(entry.get("scenario_dir") or ""))
        validated.append({**entry, "scenario_id": sc_id, "bug_pattern": bug_pattern, "scenario_dir": str(sdir)})
    return {**data, "run_dir": str(base), "manifest_path": str(manifest_path), "scenarios": validated}


def execute_agent_command(
    scenario_dir: str | Path, agent_cmd: str, prompt: str, *, runner: Callable[..., Any] | None = None, timeout: int = 120,
) -> tuple[int, str]:
    """Executa agent_cmd via shlex.split (sem shell=True) com placeholders e variáveis EVAL_*."""
    clean_cmd = validate_agent_command(agent_cmd)
    sdir_str = str(Path(scenario_dir).resolve(strict=False))
    raw_tokens = shlex.split(clean_cmd, posix=(os.name != "nt"))
    if not raw_tokens:
        raise ValueError("agent_cmd vazio após tokenização.")
    argv: list[str] = []
    for tok in raw_tokens:
        if os.name == "nt" and len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tok = tok[1:-1]
        argv.append(tok.replace("{scenario_dir}", sdir_str).replace("{prompt}", prompt))
    env = {**os.environ, "EVAL_SCENARIO_DIR": sdir_str, "EVAL_PROMPT": prompt}
    try:
        proc = _invoke_runner(runner, argv, cwd=sdir_str, timeout=timeout, env=env)
    except OSError as exc:
        _emit_diag(f"Erro ao executar agent_cmd {argv[0]!r} em {sdir_str}: {exc}")
        return 127, str(exc)
    rc = int(getattr(proc, "returncode", 1))
    excerpt = (str(getattr(proc, "stderr", "") or "").strip() or str(getattr(proc, "stdout", "") or "").strip())[-1000:]
    if rc != 0:
        _emit_diag(f"agent_cmd falhou (exit={rc}) em {sdir_str}: {excerpt[:200]}")
    return rc, excerpt


def execute_scenario_rubric(
    scenario_dir: str | Path, *, runner: Callable[..., Any] | None = None, timeout: int = 30,
) -> tuple[bool, int, float, str]:
    """Executa a rubrica pytest isolada do cenário medindo duração em milissegundos."""
    sdir_str = str(Path(scenario_dir).resolve(strict=False))
    argv = [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "test_rubric.py"]
    t0 = time.perf_counter()
    try:
        proc = _invoke_runner(runner, argv, cwd=sdir_str, timeout=timeout)
    except OSError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        _emit_diag(f"Erro ao executar rubrica pytest em {sdir_str}: {exc}")
        return False, 127, elapsed_ms, str(exc)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    rc = int(getattr(proc, "returncode", 1))
    passed = rc == 0
    stdout, stderr = str(getattr(proc, "stdout", "") or "").strip(), str(getattr(proc, "stderr", "") or "").strip()
    raw_out = "\n".join(p for p in (stdout, stderr) if p)
    return passed, rc, elapsed_ms, ("" if passed else raw_out[-1000:])


def load_previous_scorecard(
    current_run_id: str, *, compare_to: str | Path | None = None, data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Carrega scorecard anterior explícito (por run_id contido) ou o mais recente válido."""
    sc_dir = eval_scorecards_dir(data_dir)
    if compare_to is not None:
        clean_id = validate_run_id(str(compare_to).strip())
        target = _assert_contained_relpath(sc_dir, f"{clean_id}.json")
        if not target.is_file():
            raise FileNotFoundError(f"Scorecard de referência '{clean_id}' não encontrado: {target}")
        return _validate_scorecard_schema(json.loads(target.read_text(encoding="utf-8")), target)
    if not sc_dir.is_dir():
        return None
    candidates: list[tuple[int, str, Path]] = []
    for path in sc_dir.glob("*.json"):
        if path.stem == current_run_id:
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path.name, path))
        except OSError as exc:
            _emit_diag(f"Ignorando scorecard inacessível {path.name}: {exc}", data_dir=data_dir)
    for _, _, path in sorted(candidates, key=lambda item: (item[0], item[1]), reverse=True):
        try:
            data = _validate_scorecard_schema(json.loads(path.read_text(encoding="utf-8")), path)
        except (OSError, ValueError) as exc:
            _emit_diag(f"Ignorando scorecard inválido {path.name}: {exc}", data_dir=data_dir)
            continue
        if data["run_id"] != current_run_id:
            return data
    return None


def persist_scorecard(
    scorecard: dict[str, Any], markdown: str, *, data_dir: str | Path | None = None,
) -> tuple[str, str]:
    """Grava atomicamente <run_id>.json e <run_id>.md em $PLUGIN_DATA/eval_scorecards/."""
    run_id = validate_run_id(str(scorecard.get("run_id") or ""))
    sc_dir = eval_scorecards_dir(data_dir)
    json_path = _assert_contained_relpath(sc_dir, f"{run_id}.json")
    md_path = _assert_contained_relpath(sc_dir, f"{run_id}.md")
    atomic_write_json_text(json_path, json.dumps(scorecard, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    atomic_write_json_text(md_path, markdown if markdown.endswith("\n") else markdown + "\n")
    return str(json_path), str(md_path)
