# Role: adapter
"""Testes exaustivos de AST multi-linguagem (Rust, Go, C#, TS), Red-Green Lock, Judge Lock e bypass except."""

from pathlib import Path

from suite.adapters import tree_sitter_adapter, verification_state_adapter
from suite.policies.code_hygiene_policy import simulate_proposed_edit, validate_code_hygiene
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.verification_service import run_incremental_mutation_check


def test_polyglot_locks_and_sneaky_except_guard(tmp_path: Path) -> None:
    assert tree_sitter_adapter is not None
    assert verification_state_adapter is not None

    # Omissão de Role: (ou na linha 7 > 5), > 250 linhas, changelog e _ = str(exc)
    late_role = "\n\n\n\n\n# Role: policy\ndef f() -> int:\n    return 1\n"
    assert dispatch_hook_event("pre-tool", {"conversationId": "c4", "toolCall": {"name": "write_file", "args": {"Path": "src/a.py", "Content": late_role}}})["decision"] == "deny"

    too_long = "# Role: policy\n" + "\n".join(f"X_{i} = {i}" for i in range(255))
    assert dispatch_hook_event("pre-tool", {"conversationId": "c4", "toolCall": {"name": "write_file", "args": {"Path": "src/long_mod.py", "Content": too_long, "Overwrite": True}}})["decision"] == "deny"

    changelog_py = "# Role: policy\n# mudou no PR anterior\ndef f() -> int:\n    return 1\n"
    assert any("histórico" in e for e in validate_code_hygiene("src/ch.py", changelog_py, is_new_file=True))

    sneaky_except = "# Role: adapter\ndef load() -> dict:\n    try:\n        return {}\n    except OSError as exc:\n        _ = str(exc)\n        return {}\n"
    assert any("except" in e for e in validate_code_hygiene("src/ad.py", sneaky_except, is_new_file=True))

    # ReplacementChunks em multi_replace_file_content
    sim = simulate_proposed_edit("# Role: policy\nX = 1\n", {"ReplacementChunks": [{"TargetContent": "X = 1", "ReplacementContent": "import os\nX = 2"}]})
    assert "import os" in sim

    # Red-Green Lock & Judge Lock
    existing_test = tmp_path / "tests" / "test_sample.py"
    existing_test.parent.mkdir(parents=True)
    existing_test.write_text("def test_one() -> None:\n    assert 1 == 1\n    assert 2 == 2\n", encoding="utf-8")
    rg_res = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "c4", "toolCall": {"name": "write_file", "args": {"Path": str(existing_test), "Content": "def test_one() -> None:\n    assert 1 == 1\n"}}},
    )
    assert rg_res["decision"] == "deny" and "Red-Green Lock" in rg_res["reason"]

    dev_judge = tmp_path / "tools" / "dev.py"
    dev_judge.parent.mkdir(parents=True)
    dev_judge.write_text("# Role: controller\ncheck_roles()\ncheck_line_limits()\ncheck_forbidden_filenames()\nrun_all_tests()\n", encoding="utf-8")
    jl_res = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "c4", "toolCall": {"name": "write_file", "args": {"Path": str(dev_judge), "Content": "# Role: controller\ncheck_roles()\n"}}},
    )
    assert jl_res["decision"] == "deny" and "Judge Lock" in jl_res["reason"]

    # Rust, Go, C# e TS (inclusive catch vazio dentro de arquivo de teste)
    assert validate_code_hygiene("tests/a.test.ts", "try { x(); } catch (e) {}", is_new_file=True)
    assert validate_code_hygiene("tests/r_test.rs", "#[test]\n#[ignore]\nfn t() {}\n", is_new_file=True)
    assert validate_code_hygiene("src/p.rs", "// Role: policy\nuse std::fs;\npub fn f() {}\n", is_new_file=True)
    assert validate_code_hygiene("pkg/calc_test.go", 'package p\nfunc TestX(t *testing.T) { t.Skip("skip") }\n', is_new_file=True)
    assert validate_code_hygiene("pkg/calc.go", '// Role: policy\npackage p\nimport "net/http"\n', is_new_file=True)
    assert validate_code_hygiene("Tests/OrderTests.cs", 'public class T { [Fact(Skip = "no")] public void A() {} }\n', is_new_file=True)
    assert validate_code_hygiene("Domain/OrderPolicy.cs", "// Role: policy\nusing System.IO;\npublic class P {}\n", is_new_file=True)

    # Bloqueio de shell arbitrário em mutation-check
    mod = tmp_path / "m.py"
    mod.write_text("# Role: policy\ndef f(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")
    assert run_incremental_mutation_check(str(mod), "cmd.exe /c echo bad")["success"] is False
