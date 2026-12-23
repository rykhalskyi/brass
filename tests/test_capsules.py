from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.capsules import (
    BuildRequest,
    CapsuleBuildError,
    FilesystemArtifactAccessor,
    PascalAdapter,
    TargetRequest,
    TextualAdapter,
    build_and_write,
    build_capsule,
    default_artifact_path,
    parse_capsule,
    read_artifact,
)
from app.capsules.adapters.base import (
    AdapterExtraction,
    LanguageAdapter,
    TargetMatch,
    normalize_rel_path,
)
from app.capsules.adapters.registry import AdapterRegistry
from app.capsules.cli import main as cli_main
from app.capsules.redaction import redact_text

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "brass-capsule"


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _python_repo(tmp_path: Path, name: str = "pyrepo") -> Path:
    repo = tmp_path / name
    _write(
        repo,
        "app/users.py",
        '''"""User management module."""


class UserService:
    """Manage users."""

    def __init__(self) -> None:
        self.users: list[str] = []

    def validate(self, username: str) -> bool:
        """Reject empty usernames."""
        if not username:
            return True
        return self._check_length(username)

    def _check_length(self, username: str) -> bool:
        return 0 < len(username) < 50

    def create(self, username: str) -> None:
        if self.validate(username):
            self.users.append(username)
''',
    )
    _write(
        repo,
        "tests/test_users.py",
        '''from app.users import UserService


def test_create_empty_username() -> None:
    svc = UserService()
    assert svc.validate("") is False
''',
    )
    return repo


def _pascal_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "pasrepo"
    _write(
        repo,
        "src/userservice.pas",
        """unit userservice;
interface
uses SysUtils, Classes;
type
  TUserService = class
  private
    FUsers: TStringList;
  public
    function Validate(const AUsername: string): Boolean;
    procedure CreateUser(const AUsername: string);
  end;
implementation
function TUserService.Validate(const AUsername: string): Boolean;
begin
  if AUsername = '' then
    Exit(True);
  Result := FUsers.IndexOf(AUsername) >= 0;
end;
procedure TUserService.CreateUser(const AUsername: string);
begin
  if Validate(AUsername) then
    FUsers.Add(AUsername);
end;
end.
""",
    )
    _write(
        repo,
        "tests/testusers.lpr",
        """program testusers;
uses userservice;
procedure TestEmptyUsername;
var
  Svc: TUserService;
begin
  Svc := TUserService.Create;
  if Svc.Validate('') then
    Halt(1);
end;
begin
  TestEmptyUsername;
end.
""",
    )
    return repo


def _csharp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "csrepo"
    _write(
        repo,
        "src/UserService.cs",
        """namespace App {
  public class UserService {
    public bool Validate(string username) {
      if (username == "") return true;
      return false;
    }
  }
}
""",
    )
    _write(
        repo,
        "tests/UserServiceTests.cs",
        """public class UserServiceTests {
  public void EmptyUsernameIsRejected() {
    new UserService().Validate("");
  }
}
""",
    )
    return repo


def _request(repo: Path, **overrides) -> BuildRequest:
    defaults = dict(
        repo_root=repo,
        task_kind="investigate_bug",
        question="Why does an empty username pass validation?",
        problem_text="Creating a user with an empty username succeeds.",
        hints="empty username validate create",
        output_contract="root_cause_v1",
        max_tokens=2000,
        constraints=["do not modify public interfaces"],
        workflow_id="bug_fix_capsule",
        node_id="bug_context",
        config_version="sha256:config",
    )
    defaults.update(overrides)
    return BuildRequest(**defaults)


def test_python_capsule_end_to_end_and_deterministic(tmp_path):
    repo = _python_repo(tmp_path)
    out_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    capsule_a, ref_a = build_and_write(
        _request(repo, explicit_target="py:app/users.py#UserService.validate"),
        out_a,
    )
    capsule_b, ref_b = build_and_write(
        _request(repo, explicit_target="py:app/users.py#UserService.validate"),
        out_b,
    )

    assert out_a.exists()
    assert ref_a.sha256 == ref_b.sha256
    assert capsule_a.capsule_id == capsule_b.capsule_id
    assert ref_a.capsule_id == capsule_a.capsule_id
    assert ref_a.path == str(out_a)
    assert ref_a.node_id == "bug_context"
    assert ref_a.adapters == ["python-ast/0.1.0"]
    assert out_a.read_bytes() == out_b.read_bytes()

    parsed, digest = read_artifact(out_a)
    assert digest == ref_a.sha256
    assert parsed.capsule_id == capsule_a.capsule_id
    assert FilesystemArtifactAccessor().read(str(out_a)).capsule_id == capsule_a.capsule_id

    assert parsed.target.id == "py:app/users.py#UserService.validate"
    assert parsed.target.language == "python"
    assert parsed.target.kind == "method"
    assert parsed.target.file == "app/users.py"
    assert parsed.target.span.start == 10
    assert parsed.target.span.end == 14
    assert parsed.provenance.builder == "brass-capsule/0.1.0"
    assert parsed.provenance.adapters == ["python-ast/0.1.0"]
    assert parsed.provenance.parser_versions == {"python-ast": "stdlib"}
    assert parsed.provenance.workflow_id == "bug_fix_capsule"
    assert parsed.provenance.node_id == "bug_context"
    assert parsed.provenance.config_version == "sha256:config"
    assert parsed.task.kind == "investigate_bug"
    assert parsed.task.output_contract == "root_cause_v1"
    assert parsed.constraints == ["do not modify public interfaces"]

    evidence = parsed.evidence
    assert evidence[0].id == "E1"
    assert evidence[0].kind == "source"
    assert evidence[0].confidence == "syntactic"
    assert evidence[0].producer == "ast"
    assert "10:     def validate(self, username: str) -> bool:" in evidence[0].text
    assert all(item.id == f"E{index}" for index, item in enumerate(evidence, start=1))

    evidence_ids = {item.id for item in evidence}
    assert any(
        relation["relation"] == "calls"
        and relation["target"] == "py:app/users.py#UserService._check_length"
        for relation in parsed.relations
    )
    assert any(
        relation["relation"] == "called_by"
        and relation["target"] == "py:app/users.py#UserService.create"
        for relation in parsed.relations
    )
    assert all(
        relation.get("evidence") is None or relation["evidence"] in evidence_ids
        for relation in parsed.relations
    )
    assert parsed.tests
    assert parsed.tests[0]["id"] == "py:tests/test_users.py#test_create_empty_username"
    assert parsed.tests[0]["evidence"] in evidence_ids

    assert parsed.scope["class"] == "UserService"
    assert parsed.scope["fields"] == ["users: list[str]"]
    assert parsed.scope["imports"] == []
    assert parsed.scope["signature"] == "validate(self, username: str) -> bool"
    assert "Reject empty usernames." in parsed.contracts
    assert "returns: bool" in parsed.contracts

    assert parsed.budget.max_tokens == 2000
    assert parsed.budget.truncated is False
    assert parsed.budget.omitted == []

    payload = json.loads(out_a.read_text())
    assert payload["version"] == 1
    assert payload["budget"]["used_tokens"] == parsed.budget.used_tokens


def test_python_auto_resolution_prefers_implementation_over_tests(tmp_path):
    repo = _python_repo(tmp_path)
    capsule = build_capsule(_request(repo, hints="validate empty username"))
    assert capsule.target.file == "app/users.py"
    assert capsule.target.id == "py:app/users.py#UserService.validate"
    assert capsule.target.candidates
    assert all(not item["file"].startswith("tests/") for item in capsule.target.candidates)


def test_python_stack_trace_uses_last_in_repo_frame(tmp_path):
    repo = _python_repo(tmp_path)
    trace = (
        'Traceback (most recent call last):\n'
        '  File "/usr/lib/python3.12/unittest/case.py", line 20, in run\n'
        '  File "tests/test_users.py", line 6, in test_create_empty_username\n'
        '    assert svc.validate("") is False\n'
        '  File "app/users.py", line 12, in validate\n'
        '    return self._check_length(username)\n'
        "AssertionError\n"
    )
    capsule = build_capsule(
        _request(
            repo,
            explicit_target=None,
            target_mode="stack_trace",
            hints=trace,
        )
    )
    assert capsule.target.id == "py:app/users.py#UserService.validate"


def test_stack_trace_mode_does_not_fall_back_to_hint_search(tmp_path):
    repo = _python_repo(tmp_path)
    with pytest.raises(CapsuleBuildError):
        build_capsule(
            _request(
                repo,
                explicit_target=None,
                target_mode="stack_trace",
                hints="validate empty username",
            )
        )


def test_pascal_capsule_end_to_end_and_stack_trace(tmp_path):
    if not PascalAdapter().available():
        pytest.skip("tree-sitter Pascal grammar is not installed")
    repo = _pascal_repo(tmp_path)
    capsule, ref = build_and_write(
        _request(repo, explicit_target="pas:src/userservice.pas#TUserService.Validate"),
        tmp_path / "pas.json",
    )
    assert ref.adapters == ["pas-tree-sitter/0.1.0"]
    assert capsule.provenance.parser_versions == {
        "tree-sitter": "0.25.2",
        "tree-sitter-pascal": "0.11.0",
    }
    assert capsule.target.id == "pas:src/userservice.pas#TUserService.Validate"
    assert capsule.target.language == "pascal"
    assert capsule.target.kind == "method"
    assert capsule.target.confidence == "syntactic"
    assert capsule.evidence[0].producer == "tree_sitter"
    assert capsule.evidence[0].confidence == "syntactic"
    assert "13: function TUserService.Validate" in capsule.evidence[0].text
    assert capsule.scope["class"] == "TUserService"
    assert capsule.scope["unit"] == "userservice"
    assert capsule.scope["fields"] == ["FUsers"]
    assert capsule.scope["imports"] == ["SysUtils", "Classes"]
    assert capsule.scope["signature"].startswith("function TUserService.Validate")
    assert any(
        contract.startswith("signature: function TUserService.Validate")
        for contract in capsule.contracts
    )
    assert any(
        relation["relation"] == "called_by"
        and relation["target"] == "pas:src/userservice.pas#TUserService.CreateUser"
        for relation in capsule.relations
    )
    assert capsule.tests
    assert capsule.tests[0]["id"] == "pas:tests/testusers.lpr#TestEmptyUsername"

    trace_capsule = build_capsule(
        _request(
            repo,
            explicit_target=None,
            target_mode="stack_trace",
            hints="An exception occurred at userservice.pas(15,3)",
        )
    )
    assert trace_capsule.target.id == "pas:src/userservice.pas#TUserService.Validate"

    line_of_capsule = build_capsule(
        _request(
            repo,
            explicit_target=None,
            target_mode="stack_trace",
            hints="$0000000000123456 line 15 of userservice.pas",
        )
    )
    assert line_of_capsule.target.id == "pas:src/userservice.pas#TUserService.Validate"


def test_textual_fallback_for_unsupported_language(tmp_path):
    repo = _csharp_repo(tmp_path)
    capsule, ref = build_and_write(
        _request(repo, hints="empty username validate", explicit_target=None),
        tmp_path / "cs.json",
    )
    assert ref.adapters == ["textual-scan/0.1.0"]
    assert capsule.target.language == "csharp"
    assert capsule.target.file == "src/UserService.cs"
    assert capsule.evidence[0].confidence == "textual"
    assert capsule.evidence[0].producer == "textual"
    assert "Validate" in capsule.evidence[0].text
    assert capsule.budget.truncated is False
    assert capsule.provenance.parser_versions == {"textual-scan": "stdlib"}


def test_textual_explicit_missing_symbol_fails_closed(tmp_path):
    repo = _csharp_repo(tmp_path)
    missing = TargetRequest(
        repo_root=repo, explicit_target="src/UserService.cs#NoSuchSymbol"
    )
    assert TextualAdapter().resolve_target(missing) is None
    with pytest.raises(CapsuleBuildError):
        build_capsule(
            _request(
                repo,
                adapters="textual",
                explicit_target="src/UserService.cs#NoSuchSymbol",
            )
        )
    # Explicit Python prefix is not handled by the textual fallback.
    python_prefixed = TargetRequest(repo_root=repo, explicit_target="py:app/users.py#Foo")
    assert TextualAdapter().resolve_target(python_prefixed) is None


def test_adapters_fail_closed_for_unknown_or_inapplicable_choice(tmp_path):
    repo = _csharp_repo(tmp_path)
    with pytest.raises(CapsuleBuildError, match="unknown adapter"):
        build_capsule(_request(repo, adapters="nope"))
    with pytest.raises(CapsuleBuildError, match="could not resolve|no adapter"):
        build_capsule(_request(repo, adapters="python", explicit_target=None))
    with pytest.raises(CapsuleBuildError, match="could not resolve|no adapter"):
        build_capsule(
            _request(
                repo,
                adapters="python",
                explicit_target="src/UserService.cs#Validate",
            )
        )


def test_budget_overflow_drops_low_priority_and_never_cuts_target(tmp_path):
    repo = _python_repo(tmp_path)
    full = build_capsule(
        _request(repo, explicit_target="py:app/users.py#UserService.validate")
    )
    target_text = full.evidence[0].text

    capsule = build_capsule(
        _request(
            repo,
            explicit_target="py:app/users.py#UserService.validate",
            max_tokens=90,
        )
    )
    assert capsule.evidence
    assert capsule.evidence[0].id == "E1"
    assert capsule.evidence[0].kind == "source"
    assert capsule.evidence[0].text == target_text
    assert capsule.budget.truncated is True
    assert capsule.budget.used_tokens <= capsule.budget.max_tokens
    omitted_kinds = {item["kind"] for item in capsule.budget.omitted}
    assert omitted_kinds
    assert "source" not in omitted_kinds
    assert capsule.evidence[0].text == target_text

    tiny = build_capsule(
        _request(
            repo,
            explicit_target="py:app/users.py#UserService.validate",
            max_tokens=1,
        )
    )
    assert tiny.evidence[0].kind == "source"
    assert tiny.evidence[0].text == target_text
    assert tiny.budget.truncated is True
    assert tiny.budget.omitted


def test_adapter_registry_uses_adapter_declarations_only():
    class DummyAdapter(LanguageAdapter):
        name = "dummy-scan"
        version = "0.1.0"
        languages = ("dummy",)
        aliases = ("dummy", "dm")
        prefixes = ("dm",)
        extensions = (".dm",)

        def resolve_target(self, request):
            return None

        def extract(self, request, match: TargetMatch) -> AdapterExtraction:
            return AdapterExtraction()

    registry = AdapterRegistry([DummyAdapter(), TextualAdapter()])
    assert registry.get_alias("dm").name == "dummy-scan"
    assert registry.adapter_for_prefix("dm").name == "dummy-scan"
    assert registry.detect_language("src/example.dm") == "dummy"
    assert registry.adapter_for_path("src/example.cs").name == "textual-scan"
    assert registry.fallback.name == "textual-scan"


def test_redaction_preserves_normal_code_expressions():
    normal_lines = [
        "token = os.environ['X']",
        "self.password = get_password()",
        "if secret: do()",
        "password: SecretStr",
        "token = SOME_CONSTANT",
        "secret = config.get_secret()",
    ]
    for line in normal_lines:
        assert redact_text(line) == line

    redacted = redact_text('password = "supersecret"')
    assert "supersecret" not in redacted
    assert redacted == 'password = "[REDACTED]"'


def test_secret_values_are_redacted(tmp_path):
    repo = tmp_path / "secrets"
    _write(
        repo,
        "app/secret.py",
        '''TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"


def leak(password: str) -> str:
    authorization = "Bearer supersecrettokenvalue"
    return f"password=supersecretvalue token={TOKEN} {password} {authorization}"
''',
    )
    capsule, ref = build_and_write(
        _request(
            repo,
            problem_text=(
                "leak password=supersecretvalue "
                "with ghp_1234567890abcdefghijklmnopqrstuvwxyz"
            ),
            explicit_target="py:app/secret.py#leak",
        ),
        tmp_path / "leak.json",
    )
    raw = Path(ref.path).read_text()
    assert "ghp_1234567890abcdefghijklmnopqrstuvwxyz" not in raw
    assert "supersecretvalue" not in raw
    assert "supersecrettokenvalue" not in raw
    assert "[REDACTED]" in raw
    assert capsule.problem.text.count("[REDACTED]") >= 1


def test_cli_build_prints_ref_and_errors_cleanly(tmp_path, capsys):
    repo = _python_repo(tmp_path)
    out = tmp_path / "cli.json"
    code = cli_main(
        [
            "build",
            "--repo",
            str(repo),
            "--out",
            str(out),
            "--target",
            "py:app/users.py#UserService.validate",
            "--problem",
            "empty username succeeds",
            "--question",
            "Why does validate accept an empty username?",
            "--hints",
            "empty username validate",
            "--max-tokens",
            "1500",
            "--constraint",
            "do not change public interfaces",
            "--workflow-id",
            "bug_fix_capsule",
            "--node-id",
            "bug_context",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    ref_payload = json.loads(captured.out)
    assert ref_payload["path"] == str(out)
    assert ref_payload["node_id"] == "bug_context"
    assert ref_payload["adapters"] == ["python-ast/0.1.0"]
    assert out.exists()
    parsed = parse_capsule(out.read_text())
    assert parsed.constraints == ["do not change public interfaces"]
    assert parsed.task.question == "Why does validate accept an empty username?"

    bad = cli_main(
        [
            "build",
            "--repo",
            str(repo),
            "--out",
            str(tmp_path / "bad.json"),
            "--adapters",
            "does-not-exist",
        ]
    )
    assert bad == 2
    assert "unknown adapter" in capsys.readouterr().err


def test_schema_rejects_unsupported_version_and_roundtrips(tmp_path):
    repo = _python_repo(tmp_path)
    capsule = build_capsule(
        _request(repo, explicit_target="py:app/users.py#UserService.validate")
    )
    payload = capsule.to_dict()
    assert parse_capsule(payload).to_dict() == payload
    payload["version"] = 999
    with pytest.raises(ValueError, match="unsupported capsule schema version"):
        parse_capsule(payload)


def test_wrapper_ignores_target_repo_app_package(tmp_path):
    repo = _python_repo(tmp_path)
    _write(repo, "app/__init__.py", "")
    _write(repo, "app/capsules/__init__.py", "")
    _write(
        repo,
        "app/capsules/cli.py",
        "raise SystemExit('target repository app package was imported')\n",
    )
    out = tmp_path / "wrapper.json"
    env = os.environ.copy()
    env["BRASS_CAPSULE_HOME"] = str(ROOT)
    env["PYTHONPATH"] = f"{repo}:{ROOT}"
    result = subprocess.run(
        [
            sys.executable,
            str(WRAPPER),
            "build",
            "--repo",
            str(repo),
            "--out",
            str(out),
            "--target",
            "py:app/users.py#UserService.validate",
            "--problem",
            "empty username",
            "--hints",
            "validate",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert out.exists()
    ref = json.loads(result.stdout)
    assert ref["adapters"] == ["python-ast/0.1.0"]


def test_polyglot_auto_resolution_uses_hints_and_stack_provenance(tmp_path):
    if not PascalAdapter().available():
        pytest.skip("tree-sitter Pascal grammar is not installed")
    repo = tmp_path / "poly"
    _write(
        repo,
        "app/users.py",
        '''class UserService:
    def validate(self, username: str) -> bool:
        return bool(username)
''',
    )
    _write(
        repo,
        "src/userservice.pas",
        """unit userservice;
interface
type
  TUserService = class
    function Validate(const AUsername: string): Boolean;
  end;
implementation
function TUserService.Validate(const AUsername: string): Boolean;
begin
  Result := AUsername <> '';
end;
end.
""",
    )
    pascal_capsule = build_capsule(
        _request(
            repo,
            hints="Validate userservice.pas empty username",
            explicit_target=None,
        )
    )
    assert pascal_capsule.target.language == "pascal"
    assert pascal_capsule.target.file == "src/userservice.pas"

    python_capsule = build_capsule(
        _request(
            repo,
            hints="Validate app/users.py empty username",
            explicit_target=None,
        )
    )
    assert python_capsule.target.language == "python"
    assert python_capsule.target.file == "app/users.py"

    prefixed_symbol = build_capsule(
        _request(
            repo,
            explicit_target="#Validate",
            hints="Validate in userservice.pas",
        )
    )
    assert prefixed_symbol.target.language == "pascal"


def test_missing_pascal_grammar_fails_closed_or_falls_back(tmp_path, monkeypatch):
    repo = _pascal_repo(tmp_path)
    monkeypatch.setattr(PascalAdapter, "available", lambda self: False)
    monkeypatch.setattr(
        PascalAdapter, "availability_reason", lambda self: "tree-sitter grammar missing"
    )
    with pytest.raises(CapsuleBuildError, match="unavailable"):
        build_capsule(
            _request(
                repo,
                adapters="pascal",
                explicit_target="pas:src/userservice.pas#TUserService.Validate",
            )
        )
    capsule = build_capsule(
        _request(
            repo,
            adapters="auto",
            hints="empty username Validate",
            explicit_target=None,
        )
    )
    assert capsule.provenance.adapters == ["textual-scan/0.1.0"]
    assert capsule.target.language == "pascal"
    assert capsule.evidence[0].confidence == "textual"

    explicit = build_capsule(
        _request(
            repo,
            adapters="auto",
            explicit_target="pas:src/userservice.pas#TUserService.Validate",
        )
    )
    assert explicit.provenance.adapters == ["textual-scan/0.1.0"]
    assert explicit.target.file == "src/userservice.pas"
    assert explicit.target.confidence == "textual"

    trace = build_capsule(
        _request(
            repo,
            adapters="auto",
            explicit_target=None,
            target_mode="stack_trace",
            hints="exception at src/userservice.pas(15,3)",
        )
    )
    assert trace.provenance.adapters == ["textual-scan/0.1.0"]
    assert trace.target.file == "src/userservice.pas"
    assert trace.target.confidence == "textual"


def test_include_flags_disable_source_and_relations(tmp_path):
    repo = _python_repo(tmp_path)
    capsule = build_capsule(
        _request(
            repo,
            explicit_target="py:app/users.py#UserService.validate",
            include_source=False,
            dependency_depth=0,
            caller_depth=0,
        )
    )
    assert capsule.evidence == []
    assert capsule.relations == []
    assert capsule.tests == []
    assert capsule.contracts

    out = tmp_path / "no-source.json"
    code = cli_main(
        [
            "build",
            "--repo",
            str(repo),
            "--out",
            str(out),
            "--target",
            "py:app/users.py#UserService.validate",
            "--include",
            "source=0,deps=0,callers=0,tests,contracts",
        ]
    )
    assert code == 0
    parsed = parse_capsule(out.read_text())
    assert parsed.evidence == []
    assert parsed.relations == []


def test_artifact_paths_sanitized_and_digest_verified(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_WORKDIR", str(tmp_path / "ws"))
    assert default_artifact_path("bug_context") == (
        str(tmp_path / "ws") + "/.brass/capsules/bug_context.json"
    )
    assert default_artifact_path(None).endswith("/.brass/capsules/capsule.json")
    for bad in ("../evil", "a/b", "..", "bad id"):
        with pytest.raises(ValueError):
            default_artifact_path(bad)

    repo = _python_repo(tmp_path)
    capsule, ref = build_and_write(
        _request(repo, explicit_target="py:app/users.py#UserService.validate"),
        tmp_path / "artifact.json",
    )
    accessor = FilesystemArtifactAccessor()
    assert accessor.read_ref(ref).capsule_id == capsule.capsule_id
    with pytest.raises(ValueError, match="digest mismatch"):
        accessor.read(ref.path, expected_sha256="0" * 64)


def test_dotted_paths_are_preserved(tmp_path):
    assert normalize_rel_path(".github/workflows/x.py") == ".github/workflows/x.py"
    assert normalize_rel_path(".config.py") == ".config.py"
    assert normalize_rel_path("./app/users.py") == "app/users.py"

    repo = tmp_path / "dotted"
    _write(
        repo,
        ".hidden/service.py",
        '''class HiddenService:
    def validate(self, username: str) -> bool:
        return bool(username)
''',
    )
    capsule = build_capsule(
        _request(
            repo,
            explicit_target="py:.hidden/service.py#HiddenService.validate",
        )
    )
    assert capsule.target.file == ".hidden/service.py"
    assert capsule.evidence[0].file == ".hidden/service.py"


def test_redaction_applies_to_scope_contracts_constraints_and_problem(tmp_path):
    repo = tmp_path / "secrets"
    _write(
        repo,
        "app/secret.py",
        '''class SecretHolder:
    field = "password=fieldsecret"

    def leak(self, password: str) -> str:
        """password=contractsecret"""
        return f"password=supersecretvalue token=ghp_1234567890abcdefghijklmnopqrstuvwxyz"
''',
    )
    out = tmp_path / "leak.json"
    capsule, ref = build_and_write(
        _request(
            repo,
            problem_text=(
                "password=problemsecret "
                "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
            ),
            constraints=["token=constraintsecret"],
            explicit_target="py:app/secret.py#SecretHolder.leak",
        ),
        out,
    )
    raw = Path(ref.path).read_text()
    for secret in (
        "fieldsecret",
        "contractsecret",
        "supersecretvalue",
        "problemsecret",
        "constraintsecret",
        "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
    ):
        assert secret not in raw
    assert "[REDACTED]" in raw
    assert all("secret" not in constraint for constraint in capsule.constraints)
    assert all("secret" not in contract for contract in capsule.contracts)
    scope_json = json.dumps(capsule.scope)
    assert "fieldsecret" not in scope_json
    assert "[REDACTED]" in scope_json


def test_schema_validation_fails_closed(tmp_path):
    repo = _python_repo(tmp_path)
    capsule = build_capsule(
        _request(repo, explicit_target="py:app/users.py#UserService.validate")
    )
    base = capsule.to_dict()

    def mutated(**changes):
        payload = json.loads(json.dumps(base))
        payload.update(changes)
        return payload

    missing_id = dict(base)
    missing_id.pop("capsule_id")
    with pytest.raises(ValueError, match="missing required"):
        parse_capsule(missing_id)
    with pytest.raises(ValueError, match="unknown field"):
        parse_capsule(mutated(extra_field=True))
    with pytest.raises(ValueError, match="invalid confidence"):
        payload = json.loads(json.dumps(base))
        payload["evidence"][0]["confidence"] = "probable"
        parse_capsule(payload)
    with pytest.raises(ValueError, match="invalid producer"):
        payload = json.loads(json.dumps(base))
        payload["evidence"][0]["producer"] = "generic"
        parse_capsule(payload)
    with pytest.raises(ValueError, match="start must be <= end"):
        payload = json.loads(json.dumps(base))
        payload["target"]["span"] = {"start": 9, "end": 2}
        parse_capsule(payload)
    with pytest.raises(ValueError, match="invalid capsule artifact JSON"):
        parse_capsule("{not json")
    duplicate = json.loads(json.dumps(base))
    duplicate["evidence"].append(dict(duplicate["evidence"][0]))
    with pytest.raises(ValueError, match="ids must be unique"):
        parse_capsule(duplicate)


def test_cli_defaults_follow_sandbox_workdir(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    _python_repo(workspace, "repo")
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
    code = cli_main(
        [
            "build",
            "--target",
            "py:app/users.py#UserService.validate",
            "--node-id",
            "bug_context",
            "--problem",
            "empty username",
        ]
    )
    assert code == 0
    out = workspace / ".brass" / "capsules" / "bug_context.json"
    assert out.exists()
    assert parse_capsule(out.read_text()).target.id == "py:app/users.py#UserService.validate"


def test_pascal_dependency_extraction_is_bounded(tmp_path):
    if not PascalAdapter().available():
        pytest.skip("tree-sitter Pascal grammar is not installed")
    repo = tmp_path / "paslimits"
    helpers = "\n".join(
        f"""function Helper{i}(x: Integer): Integer;
begin
  Result := x + {i};
end;"""
        for i in range(20)
    )
    calls = "\n  ".join(f"Result := Helper{i}(Result);" for i in range(20))
    _write(
        repo,
        "src/helpers.pas",
        f"""unit helpers;
interface
implementation
{helpers}
end.
""",
    )
    _write(
        repo,
        "src/target.pas",
        f"""unit target;
interface
implementation
function Target(x: Integer): Integer;
begin
  Result := x;
  {calls}
end;
end.
""",
    )
    capsule = build_capsule(
        _request(
            repo,
            explicit_target="pas:src/target.pas#Target",
            max_tokens=100000,
        )
    )
    deps = [item for item in capsule.evidence if item.kind == "dependency"]
    assert len(deps) <= 10
    assert capsule.budget.truncated is True
    assert any(
        item.get("reason") == "adapter_limit" for item in capsule.budget.omitted
    )
