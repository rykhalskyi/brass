import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PREP = ROOT / "samples" / "bug_fix" / "scripts" / "brass-git-prep"
PUBLISH = ROOT / "samples" / "bug_fix" / "scripts" / "brass-git-publish"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _make_repo(path: Path) -> None:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "readme.txt").write_text("one\n")
    _git(path, "add", "readme.txt")
    _git(path, "commit", "-qm", "initial")


def _script_env(workspace: Path, *, path_prefix: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["SANDBOX_WORKDIR"] = str(workspace)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    return env


def test_brass_git_prep_clones_and_creates_branch(tmp_path):
    source = tmp_path / "source"
    _make_repo(source)
    workspace = tmp_path / "workspace"

    result = subprocess.run(
        ["bash", str(PREP), str(source), "Fix Bug!"],
        capture_output=True,
        text=True,
        env=_script_env(workspace),
    )

    assert result.returncode == 0, result.stderr
    branch_file = workspace / ".brass-branch"
    branch = branch_file.read_text().strip()
    assert branch.startswith("fix/brass-fix-bug-")
    assert f"BRANCH_NAME: {branch}" in result.stdout
    assert (workspace / "repo" / "readme.txt").exists()
    assert _git(workspace / "repo", "branch", "--show-current").stdout.strip() == branch


def test_brass_git_publish_commits_pushes_and_opens_pr(tmp_path):
    workspace = tmp_path / "workspace"
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)

    repo = workspace / "repo"
    _make_repo(repo)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "checkout", "-q", "-B", "fix/test-branch")
    (workspace / ".brass-branch").write_text("fix/test-branch\n")
    (repo / "readme.txt").write_text("two\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_log = tmp_path / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{gh_log}"\n'
        'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then exit 0; fi\n'
        'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then '
        'echo "https://github.com/example/repo/pull/7"; exit 0; fi\n'
        "exit 1\n"
    )
    gh.chmod(0o755)

    result = subprocess.run(
        ["bash", str(PUBLISH), "Fix: test", "Summary line"],
        capture_output=True,
        text=True,
        env=_script_env(workspace, path_prefix=bin_dir),
    )

    assert result.returncode == 0, result.stderr
    assert "PR_URL: https://github.com/example/repo/pull/7" in result.stdout
    log_text = gh_log.read_text()
    assert "pr list --state open --head fix/test-branch" in log_text
    assert "Changed files: readme.txt" in log_text
    assert _git(repo, "status", "--porcelain").stdout == ""

def _local_git_prep_script() -> str:
    data = yaml.safe_load(
        (ROOT / "samples" / "bug_fix_local" / "bug_fix_local.yaml").read_text()
    )
    node = next(node for node in data["nodes"] if node["id"] == "git_prep")
    return node["script"]


def test_bug_fix_local_git_prep_clones_and_enforces_branch_prefix(tmp_path):
    source = tmp_path / "source"
    _make_repo(source)
    workspace = tmp_path / "workspace"
    raw = f"REPO_URL: {source}\nBRANCH_NAME: fix/brass-test-topic\n"

    result = subprocess.run(
        ["sh", "-c", _local_git_prep_script(), "sh", raw],
        capture_output=True,
        text=True,
        env=_script_env(workspace),
    )

    assert result.returncode == 0, result.stderr
    assert "BRANCH_NAME: fix/brass-test-topic" in result.stdout
    assert (workspace / ".brass-branch").read_text().strip() == "fix/brass-test-topic"
    assert (
        _git(workspace / "repo", "branch", "--show-current").stdout.strip()
        == "fix/brass-test-topic"
    )


def test_bug_fix_local_git_prep_rejects_branch_outside_prefix(tmp_path):
    source = tmp_path / "source"
    _make_repo(source)
    workspace = tmp_path / "workspace"
    raw = f"REPO_URL: {source}\nBRANCH_NAME: feature/not-allowed\n"

    result = subprocess.run(
        ["sh", "-c", _local_git_prep_script(), "sh", raw],
        capture_output=True,
        text=True,
        env=_script_env(workspace),
    )

    assert result.returncode != 0
    assert "must start with fix/brass-" in result.stderr
    assert not (workspace / "repo").exists()
