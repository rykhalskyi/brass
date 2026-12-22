"""Command handlers and output formatting for brassctl."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

from ..persistence.registry import RegistryKind
from ..services.registry_validation import valid_id
from .client import ApiError, BrassClient
from .config import (
    ConfigError,
    delete_token,
    load_config,
    read_login_token,
    resolve_endpoint,
    resolve_token,
    set_endpoint,
    store_token,
    token_source_for_display,
)
from .validate import ValidatedDocument, validate_files

ENTITY_KINDS: dict[str, RegistryKind] = {
    "agents": RegistryKind.AGENT,
    "workflows": RegistryKind.WORKFLOW,
    "mcp": RegistryKind.MCP,
    "skills": RegistryKind.SKILL,
    "scripts": RegistryKind.SCRIPT,
    "sandbox-profiles": RegistryKind.SANDBOX_PROFILE,
    "prompts": RegistryKind.PROMPT,
    "model-aliases": RegistryKind.MODEL_ALIAS,
}
RESOURCE_PATHS: dict[RegistryKind, str] = {
    RegistryKind.AGENT: "/api/agents",
    RegistryKind.WORKFLOW: "/api/workflows",
    RegistryKind.MCP: "/api/mcp",
    RegistryKind.SKILL: "/api/skills",
    RegistryKind.SCRIPT: "/api/scripts",
    RegistryKind.SANDBOX_PROFILE: "/api/sandbox-profiles",
    RegistryKind.PROMPT: "/api/prompts",
    RegistryKind.MODEL_ALIAS: "/api/model-aliases",
}
FIXED_CONFIG_GROUPS: dict[str, RegistryKind] = {
    "security-policy": RegistryKind.SECURITY_POLICY,
    "routing-settings": RegistryKind.ROUTING_SETTINGS,
    "sandbox-settings": RegistryKind.SANDBOX_SETTINGS,
}
FIXED_CONFIG_PATHS: dict[RegistryKind, str] = {
    RegistryKind.SECURITY_POLICY: "/api/config/security-policy",
    RegistryKind.ROUTING_SETTINGS: "/api/config/routing-settings",
    RegistryKind.SANDBOX_SETTINGS: "/api/config/sandbox-settings",
}


class CommandError(Exception):
    """User-facing CLI command error (exit code 1)."""


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def _emit_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        if rows
        else len(headers[index])
        for index in range(len(headers))
    ]
    header_line = "  ".join(header.ljust(widths[index]) for index, header in enumerate(headers))
    print(header_line.rstrip())
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip())


def _emit_record(record: dict[str, Any], output: str) -> None:
    if output == "json":
        _emit_json(record)
        return
    for key in (
        "kind",
        "id",
        "enabled",
        "version",
        "source",
        "updated_by",
        "updated_at",
    ):
        if key in record:
            print(f"{key}: {record[key]}")
            if key == "enabled" and record.get("labels"):
                print(f"labels: {_format_labels(record.get('labels'))}")


def _client(args: Any) -> BrassClient:
    endpoint = resolve_endpoint(getattr(args, "endpoint", None))
    token, _source = resolve_token(endpoint, getattr(args, "token_env", None))
    if not token:
        raise ConfigError(
            "no admin token configured; set BRASS_ADMIN_TOKEN or run "
            "`brassctl config login`"
        )
    return BrassClient(
        endpoint,
        token,
        timeout=float(getattr(args, "timeout", 30.0)),
        verify=not bool(getattr(args, "insecure", False)),
    )


def _enabled_filter(value: str | None) -> bool | None:
    if value is None:
        return None
    return value == "true"


def _format_labels(labels: Any) -> str:
    if not isinstance(labels, dict) or not labels:
        return ""
    return ",".join(f"{key}={value}" for key, value in sorted(labels.items()))


def _parse_set_labels(items: list[str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise CommandError("--set must be key=value")
        key, value = raw.split("=", 1)
        result[key] = value
    return result


def _emit_plan(plan: dict[str, Any], output: str) -> None:
    if output == "json":
        _emit_json(plan)
        return
    if "matched" in plan:
        print(
            f"bulk {plan.get('action')} {plan.get('kind')}: "
            f"{plan.get('count', 0)} matched, applied={plan.get('applied')}"
        )
        print(f"selector: {', '.join(plan.get('selector', []))}")
        print(f"plan digest: {plan.get('plan_digest')}")
        rows = [
            [
                str(item.get("id", "")),
                str(item.get("enabled", "")),
                str(item.get("version", "")),
                _format_labels(item.get("labels")),
            ]
            for item in plan.get("matched", [])
            if isinstance(item, dict)
        ]
        if rows:
            _emit_table(["id", "enabled", "version", "labels"], rows)
        for warning in plan.get("warnings", []):
            if not isinstance(warning, dict):
                continue
            refs = ", ".join(
                f"{ref.get('kind')}:{ref.get('id')}"
                for ref in warning.get("referenced_by", [])
                if isinstance(ref, dict)
            )
            print(
                f"warning: {warning.get('kind')}:{warning.get('id')} "
                f"referenced by {refs}"
            )
        items = plan.get("items")
        if items:
            print("applied items:")
            for item in items:
                if isinstance(item, dict):
                    print(f"  {item.get('action')} {item.get('kind')}:{item.get('id')}")
        return
    print(f"workflow: {plan.get('workflow_id')} mode: {plan.get('mode')}")
    print(f"plan digest: {plan.get('plan_digest')} applied={plan.get('applied')}")
    for section in ("exclusive", "shared", "protected"):
        entries = plan.get(section, [])
        if entries:
            print(f"{section}:")
            for item in entries:
                if isinstance(item, dict):
                    action = item.get("action")
                    suffix = f" action={action}" if action else ""
                    print(f"  {item.get('kind')}:{item.get('id')}{suffix}")
    for section in ("missing", "external"):
        entries = plan.get(section, [])
        if entries:
            print(f"{section}:")
            for item in entries:
                if isinstance(item, dict):
                    print(f"  {item.get('kind')}:{item.get('id')}")
    actions = plan.get("actions", [])
    if actions:
        print("actions:")
        for item in actions:
            if isinstance(item, dict):
                print(f"  {item.get('action')} {item.get('kind')}:{item.get('id')}")


def _confirm_action(
    args: Any,
    prompt: str,
    *,
    cancelled_message: str,
) -> None:
    if getattr(args, "yes", False):
        return
    if not sys.stdin.isatty():
        raise CommandError(
            "refusing to apply action without --yes in non-interactive mode"
        )
    answer = input(f"{prompt} [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise CommandError(cancelled_message)


def _run_bulk(
    args: Any,
    kind: RegistryKind,
    action: str,
    *,
    selector: list[str],
    set_labels: dict[str, str] | None = None,
    remove_labels: list[str] | None = None,
) -> None:
    output = args.output
    with _client(args) as client:
        resource_path = RESOURCE_PATHS[kind]
        plan = client.bulk_action(
            resource_path,
            action,
            selector=selector,
            dry_run=True,
            set_labels=set_labels,
            remove_labels=remove_labels,
        )
        if getattr(args, "dry_run", False):
            _emit_plan(plan, output)
            return
        _confirm_action(
            args,
            f"Apply {action} to {plan.get('count', 0)} {kind.value} record(s)?",
            cancelled_message="bulk action cancelled",
        )
        result = client.bulk_action(
            resource_path,
            action,
            selector=selector,
            dry_run=False,
            plan_digest=plan.get("plan_digest"),
            set_labels=set_labels,
            remove_labels=remove_labels,
        )
        _emit_plan(result, output)


def _run_cascade(args: Any, kind: RegistryKind, action: str, record_id: str) -> None:
    if kind is not RegistryKind.WORKFLOW:
        raise CommandError("--cascade is only supported for workflows")
    if action not in {"disable", "delete"}:
        raise CommandError("--cascade is only supported for disable and delete")
    mode = "disable" if action == "disable" else "delete"
    output = args.output
    with _client(args) as client:
        plan = client.get_teardown_plan(record_id, mode)
        if getattr(args, "dry_run", False):
            _emit_plan(plan, output)
            return
        _confirm_action(
            args,
            f"Apply cascade {mode} to workflow {record_id}?",
            cancelled_message="cascade action cancelled",
        )
        result = client.execute_teardown(record_id, mode, str(plan.get("plan_digest", "")))
        _emit_plan(result, output)


def _validate_docs(
    kind: RegistryKind,
    files: list[str],
    *,
    config_dir: Path | None,
    output: str,
) -> list[ValidatedDocument]:
    documents = validate_files(
        kind,
        [Path(item) for item in files],
        config_dir=config_dir,
    )
    if output == "json":
        _emit_json(
            {
                "valid": True,
                "items": [{"kind": doc.kind.value, "id": doc.id} for doc in documents],
            }
        )
    else:
        for doc in documents:
            print(f"valid: {doc.kind.value} {doc.id}")
    return documents


def _apply_document(
    client: BrassClient,
    kind: RegistryKind,
    document: ValidatedDocument,
    output: str,
) -> None:
    resource_path = RESOURCE_PATHS[kind]
    try:
        client.get_record(resource_path, document.id)
        exists = True
    except ApiError as exc:
        if exc.status_code != 404:
            raise
        exists = False
    payload = copy.deepcopy(document.raw_payload)
    if kind is RegistryKind.SANDBOX_PROFILE and "id" not in payload:
        payload["id"] = document.id
    if exists:
        record = client.update_record(resource_path, document.id, payload)
    else:
        record = client.create_record(resource_path, payload)
    _emit_record(record, output)


def cmd_entity(args: Any, kind: RegistryKind) -> None:
    action = args.action
    output = args.output
    if action == "validate":
        _validate_docs(
            kind,
            args.files,
            config_dir=getattr(args, "config_dir", None),
            output=output,
        )
        return
    if action == "deps":
        if kind is not RegistryKind.WORKFLOW:
            raise CommandError("deps is only supported for workflows")
        if not valid_id(getattr(args, "id", None)):
            raise CommandError("id must be a valid slug")
        with _client(args) as client:
            response = client.get_workflow_dependencies(args.id)
        if output == "json":
            _emit_json(response)
        else:
            print(f"workflow: {response.get('workflow_id')}")
            for node in response.get("nodes", []):
                if not isinstance(node, dict):
                    continue
                refs = ",".join(
                    f"{ref.get('kind')}:{ref.get('id')}"
                    for ref in node.get("references", [])
                    if isinstance(ref, dict)
                )
                used_by = ",".join(
                    f"{ref.get('kind')}:{ref.get('id')}"
                    for ref in node.get("referenced_by", [])
                    if isinstance(ref, dict)
                )
                print(
                    f"{node.get('kind')}:{node.get('id')} "
                    f"enabled={node.get('enabled')} refs=[{refs}] used_by=[{used_by}]"
                )
            for item in response.get("missing", []):
                if isinstance(item, dict):
                    print(f"missing: {item.get('kind')}:{item.get('id')}")
            for item in response.get("external", []):
                if isinstance(item, dict):
                    print(f"external: {item.get('kind')}:{item.get('id')}")
        return
    if action == "apply":
        documents = validate_files(
            kind,
            [Path(args.file)],
            config_dir=getattr(args, "config_dir", None),
        )
        with _client(args) as client:
            _apply_document(client, kind, documents[0], output)
        return
    if action == "list":
        with _client(args) as client:
            response = client.list_records(
                RESOURCE_PATHS[kind],
                enabled=_enabled_filter(getattr(args, "enabled", None)),
                labels=getattr(args, "labels", None),
            )
        if output == "json":
            _emit_json(response)
        else:
            items = response.get("items", [])
            rows = [
                [
                    str(item.get("id", "")),
                    str(item.get("enabled", "")),
                    str(item.get("version", "")),
                    _format_labels(item.get("labels")),
                    str(item.get("updated_by", "")),
                    str(item.get("updated_at", "")),
                ]
                for item in items
                if isinstance(item, dict)
            ]
            _emit_table(
                ["id", "enabled", "version", "labels", "updated_by", "updated_at"],
                rows,
            )
        return
    if action == "get":
        if not valid_id(getattr(args, "id", None)):
            raise CommandError("id must be a valid slug")
        with _client(args) as client:
            _emit_record(client.get_record(RESOURCE_PATHS[kind], args.id), output)
        return
    if action == "label":
        record_id = getattr(args, "id", None)
        label_selector: list[str] | None = getattr(args, "labels", None)
        if record_id and label_selector:
            raise CommandError("provide either an id or --label selector, not both")
        if not record_id and not label_selector:
            raise CommandError("id or --label selector is required")
        set_labels = _parse_set_labels(getattr(args, "set_labels", None))
        remove_labels = list(getattr(args, "remove_labels", None) or [])
        if not set_labels and not remove_labels:
            raise CommandError("at least one --set or --remove is required")
        if record_id:
            if not valid_id(record_id):
                raise CommandError("id must be a valid slug")
            with _client(args) as client:
                record = client.patch_labels(
                    RESOURCE_PATHS[kind],
                    record_id,
                    set_labels=set_labels or None,
                    remove_labels=remove_labels,
                )
            _emit_record(record, output)
            return
        _run_bulk(
            args,
            kind,
            "labels",
            selector=label_selector or [],
            set_labels=set_labels or None,
            remove_labels=remove_labels,
        )
        return
    if action in {"enable", "disable", "delete"}:
        record_id = getattr(args, "id", None)
        action_selector: list[str] | None = getattr(args, "labels", None)
        if getattr(args, "cascade", False):
            if action_selector:
                raise CommandError("--cascade cannot be combined with --label")
            if not valid_id(record_id):
                raise CommandError("id must be a valid slug")
            _run_cascade(args, kind, action, str(record_id))
            return
        if action_selector:
            if record_id:
                raise CommandError("provide either an id or --label selector, not both")
            _run_bulk(args, kind, action, selector=action_selector)
            return
        if not record_id:
            raise CommandError("id or --label selector is required")
        if not valid_id(record_id):
            raise CommandError("id must be a valid slug")
        with _client(args) as client:
            resource_path = RESOURCE_PATHS[kind]
            if action in {"enable", "disable"}:
                _emit_record(
                    client.set_enabled(
                        resource_path,
                        record_id,
                        enabled=action == "enable",
                    ),
                    output,
                )
            else:
                if not getattr(args, "yes", False):
                    if not sys.stdin.isatty():
                        raise CommandError(
                            "refusing to delete without --yes in non-interactive mode"
                        )
                    answer = input(
                        f"Delete {kind.value} {record_id}? [y/N] "
                    ).strip().lower()
                    if answer not in {"y", "yes"}:
                        raise CommandError("delete cancelled")
                response = client.delete_record(resource_path, record_id)
                if output == "json":
                    _emit_json(response)
                else:
                    print(f"deleted: {kind.value} {record_id}")
        return
    raise CommandError(f"unknown action {action!r}")


def cmd_fixed_config(args: Any, kind: RegistryKind) -> None:
    action = args.action
    output = args.output
    if action == "validate":
        _validate_docs(
            kind,
            args.files,
            config_dir=getattr(args, "config_dir", None),
            output=output,
        )
        return
    documents: list[ValidatedDocument] = []
    if action == "apply":
        documents = validate_files(
            kind,
            [Path(args.file)],
            config_dir=getattr(args, "config_dir", None),
        )
    with _client(args) as client:
        if action == "get":
            response = client.get_registry_records(kind.value)
            items = response.get("items", [])
            record = next(
                (
                    item
                    for item in items
                    if isinstance(item, dict) and item.get("id") == "default"
                ),
                None,
            )
            if record is None:
                raise ApiError(
                    404,
                    error="not_found",
                    detail=f"{kind.value} 'default' not found",
                )
            _emit_record(record, output)
        elif action == "apply":
            record = client.update_config(
                FIXED_CONFIG_PATHS[kind],
                documents[0].raw_payload,
            )
            _emit_record(record, output)
        else:
            raise CommandError(f"unknown action {action!r}")


def cmd_registry_list(args: Any) -> None:
    with _client(args) as client:
        response = client.get_registries()
    if args.output == "json":
        _emit_json(response)
        return
    rows = [
        [
            str(item.get("kind", "")),
            str(item.get("total", "")),
            str(item.get("enabled", "")),
        ]
        for item in response.get("items", [])
        if isinstance(item, dict)
    ]
    _emit_table(["kind", "total", "enabled"], rows)
    if "backend" in response:
        print(f"backend: {response['backend']}")


def cmd_runs(args: Any) -> None:
    action = args.runs_action
    output = args.output
    with _client(args) as client:
        if action == "list":
            response = client.list_runs(
                status=getattr(args, "status", None),
                workflow_id=getattr(args, "workflow_id", None),
                conversation_id=getattr(args, "conversation_id", None),
            )
            if output == "json":
                _emit_json(response)
                return
            rows = [
                [
                    str(item.get("request_id", "")),
                    str(item.get("status", "")),
                    str(item.get("conversation_id") or ""),
                    str(item.get("workflow_id") or ""),
                    str(item.get("agent_id") or ""),
                    str(item.get("sandbox_id") or ""),
                    str(item.get("approval_id") or ""),
                    str(item.get("actor") or ""),
                    str(item.get("started_at") or ""),
                ]
                for item in response.get("items", [])
                if isinstance(item, dict)
            ]
            _emit_table(
                [
                    "request_id",
                    "status",
                    "conversation_id",
                    "workflow_id",
                    "agent_id",
                    "sandbox_id",
                    "approval_id",
                    "actor",
                    "started_at",
                ],
                rows,
            )
        elif action == "cancel":
            response = client.cancel_run(args.request_id)
            if output == "json":
                _emit_json(response)
            else:
                print(f"cancelled: {response.get('cancelled', 0)}")
                for request_id in response.get("request_ids", []):
                    print(f"  {request_id}")
                for skipped in response.get("skipped", []):
                    if isinstance(skipped, dict):
                        print(
                            f"skipped: {skipped.get('request_id')} "
                            f"({skipped.get('reason')})"
                        )
        elif action == "cancel-all":
            if not getattr(args, "yes", False):
                if not sys.stdin.isatty():
                    raise CommandError(
                        "refusing to cancel all runs without --yes in non-interactive mode"
                    )
                answer = input("Cancel all active runs? [y/N] ").strip().lower()
                if answer not in {"y", "yes"}:
                    raise CommandError("cancel-all cancelled")
            response = client.cancel_all_runs()
            if output == "json":
                _emit_json(response)
            else:
                print(f"cancelled: {response.get('cancelled', 0)}")
                for request_id in response.get("request_ids", []):
                    print(f"  {request_id}")
        else:
            raise CommandError(f"unknown runs action {action!r}")


def cmd_status(args: Any) -> None:
    with _client(args) as client:
        response = client.get_status()
    if args.output == "json":
        _emit_json(response)
        return
    for key in (
        "status",
        "version",
        "registry_backend",
        "registry_store",
        "registry_loaded",
        "last_reload_error",
    ):
        print(f"{key}: {response.get(key)}")
    counts = response.get("counts")
    if isinstance(counts, dict):
        rows = [
            [str(kind), str(value.get("total", "")), str(value.get("enabled", ""))]
            for kind, value in sorted(counts.items())
            if isinstance(value, dict)
        ]
        print()
        _emit_table(["kind", "total", "enabled"], rows)


def cmd_reload(args: Any) -> None:
    with _client(args) as client:
        response = client.reload()
    if args.output == "json":
        _emit_json(response)
    else:
        print("reloaded: true")


def cmd_config_set_endpoint(args: Any) -> None:
    path = set_endpoint(args.url)
    if args.output == "json":
        _emit_json({"endpoint": args.url.rstrip("/"), "config_path": str(path)})
    else:
        print(f"endpoint: {args.url.rstrip('/')}")
        print(f"config: {path}")


def cmd_config_login(args: Any) -> None:
    endpoint = resolve_endpoint(getattr(args, "endpoint", None))
    token = read_login_token(token_stdin=bool(args.token_stdin))
    source, path = store_token(endpoint, token)
    if args.output == "json":
        _emit_json(
            {
                "endpoint": endpoint,
                "token_source": source,
                "config_path": str(path),
            }
        )
    else:
        print(f"endpoint: {endpoint}")
        print(f"token source: {source}")
        if source == "file":
            print(
                f"warning: keyring unavailable; stored token in {path} "
                "(mode 0600)"
            )


def cmd_config_logout(args: Any) -> None:
    endpoint = resolve_endpoint(getattr(args, "endpoint", None))
    removed = delete_token(endpoint)
    if args.output == "json":
        _emit_json({"endpoint": endpoint, "removed": removed})
    else:
        print(f"token removed: {str(removed).lower()}")


def cmd_config_show(args: Any) -> None:
    cli_endpoint = getattr(args, "endpoint", None)
    if cli_endpoint:
        raw: Any = cli_endpoint
        source = "cli"
    else:
        raw = os.environ.get("BRASS_API_URL")
        if raw:
            source = "env"
        else:
            raw = load_config().get("api_url")
            if raw:
                source = "file"
            else:
                source = "none"
    endpoint = raw.rstrip("/") if isinstance(raw, str) and raw else None
    token_source = token_source_for_display(endpoint, getattr(args, "token_env", None))
    payload = {
        "endpoint": endpoint,
        "endpoint_source": source if endpoint else "none",
        "token_source": token_source,
    }
    if args.output == "json":
        _emit_json(payload)
    else:
        print(f"endpoint: {endpoint or '(not set)'} ({payload['endpoint_source']})")
        print(f"token source: {token_source}")
