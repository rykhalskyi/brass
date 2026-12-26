from app.services.progress import (
    describe_tool_call,
    describe_tool_result,
    summarize_agent_output,
)
from app.services.redaction import redact_text


def test_describe_tool_call_formats_common_tools():
    assert (
        describe_tool_call(
            "sandbox__read_file",
            {"path": "/workspace/repo/app.py", "offset": 1, "limit": 200},
        )
        == "reading `/workspace/repo/app.py` (lines 1-200)"
    )
    patch = (
        "--- a/repo/app.py\n"
        "+++ b/repo/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " old\n"
        "-return 1\n"
        "+return 2\n"
    )
    assert (
        describe_tool_call("sandbox__apply_patch", {"patch": patch})
        == "applying patch to `/workspace/repo/app.py` (2 changed lines)"
    )
    assert (
        describe_tool_call("sandbox__exec", {"command": "git status --short"})
        == "running `git status --short`"
    )
    assert (
        describe_tool_call("sandbox__edit_file", {"path": "/workspace/repo/app.py"})
        == "editing `/workspace/repo/app.py`"
    )
    assert describe_tool_call("sandbox__grep", {"pattern": "TODO", "path": "/workspace/repo"}) == (
        "searching `TODO` in `/workspace/repo`"
    )
    assert describe_tool_call("custom__thing", {"token": "secret"}) == "calling `custom__thing`"


def test_progress_text_redacts_secrets_and_truncates():
    text = redact_text("failed with ghp_abcdefghijk and Bearer secret-token", 40)
    assert "ghp_" not in text
    assert "secret-token" not in text
    assert len(text) <= 40


def test_progress_text_redacts_command_credentials():
    text = redact_text(
        "git clone https://alice:hunter2@github.com/org/repo.git "
        "Authorization: Basic dXNlcjpwYXNz GITHUB_TOKEN=supersecret",
        300,
    )
    assert "hunter2" not in text
    assert "alice" not in text
    assert "dXNlcjpwYXNz" not in text
    assert "supersecret" not in text
    assert "https://[redacted]@github.com/org/repo.git" in text


def test_describe_tool_result_reports_errors_safely():
    message = describe_tool_result(
        "sandbox__exec",
        ok=False,
        detail="ERROR: permission denied for token sk-secretvalue123",
    )
    assert "failed" in message
    assert "sk-secret" not in message

    assert describe_tool_result("sandbox__read_file", ok=True) == (
        "`sandbox__read_file` done"
    )


def test_summarize_agent_output_extracts_workflow_markers():
    plan = summarize_agent_output(
        "PLAN_READY\n"
        "SUMMARY: Fix the parser\n"
        "STEP 1\n"
        "FILE: /workspace/repo/parser.py\n"
        "FIND_START\nold\nFIND_END\n"
        "REPLACE_START\nnew\nREPLACE_END\n",
        "ok",
    )
    assert plan == "plan ready: Fix the parser (1 step; /workspace/repo/parser.py)"

    assert summarize_agent_output(
        "BLOCKED: target file is missing\n", "ok"
    ) == "blocked: target file is missing"
    assert summarize_agent_output(
        "BRANCH_NAME: fix/brass-demo-123\n", "ok"
    ) == "branch ready: fix/brass-demo-123"
    assert summarize_agent_output(
        "CHANGES_READY\nSUMMARY: Updated parser\n", "ok"
    ) == "finished: Updated parser"
    assert summarize_agent_output(
        "PR_URL: https://github.com/example/repo/pull/7\n", "ok"
    ) == "pull request ready: https://github.com/example/repo/pull/7"
    assert summarize_agent_output(
        "PR_URL: https://github.com/example/repo/pull/7\n"
        "REVIEW_STATUS: COMMENTED\n",
        "ok",
    ) == "review status: COMMENTED"
    assert summarize_agent_output("boom happened\nmore", "failed") == "boom happened"
