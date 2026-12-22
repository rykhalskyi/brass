"""brassctl command-line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from .. import __version__
from ..api.admin_models import AdminApiError
from .client import ApiError, TransportError
from .commands import (
    ENTITY_KINDS,
    FIXED_CONFIG_GROUPS,
    CommandError,
    cmd_config_login,
    cmd_config_logout,
    cmd_config_set_endpoint,
    cmd_config_show,
    cmd_entity,
    cmd_fixed_config,
    cmd_registry_list,
    cmd_reload,
    cmd_runs,
    cmd_status,
)
from .config import ConfigError


class CliUsageError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise CliUsageError(message)


def _add_global_options(parser: argparse.ArgumentParser, *, defaults: bool) -> None:
    def add(name: str, **kwargs: Any) -> None:
        if not defaults:
            kwargs["default"] = argparse.SUPPRESS
        parser.add_argument(name, **kwargs)

    add("--output", choices=["table", "json"], default="table")
    add("--endpoint", default=None)
    add("--token-env", default=None)
    add("--insecure", action="store_true", default=False)
    add("--timeout", type=float, default=30.0)


def _add_entity_commands(
    subparsers: argparse._SubParsersAction[Any],
    global_parent: argparse.ArgumentParser,
    group_name: str,
) -> None:
    group = subparsers.add_parser(group_name, help=f"Manage {group_name} records")
    actions = group.add_subparsers(dest="action", required=True)

    validate = actions.add_parser(
        "validate", parents=[global_parent], help="Validate YAML/JSON offline"
    )
    validate.add_argument("-f", "--file", dest="files", action="append", required=True)
    validate.add_argument("--config-dir", type=Path)

    apply = actions.add_parser(
        "apply", parents=[global_parent], help="Create or update a record"
    )
    apply.add_argument("-f", "--file", required=True, type=Path)
    apply.add_argument("--config-dir", type=Path)

    list_parser = actions.add_parser(
        "list", parents=[global_parent], help="List records"
    )
    list_parser.add_argument("--enabled", choices=["true", "false"])
    list_parser.add_argument(
        "-l",
        "--label",
        dest="labels",
        action="append",
        help="Filter by label selector (repeatable, ANDed)",
    )

    get_parser = actions.add_parser(
        "get", parents=[global_parent], help="Get a record by id"
    )
    get_parser.add_argument("id")

    enable_parser = actions.add_parser(
        "enable", parents=[global_parent], help="Enable a record or label selection"
    )
    enable_parser.add_argument("id", nargs="?")
    enable_parser.add_argument("-l", "--label", dest="labels", action="append")
    enable_parser.add_argument("--dry-run", action="store_true")
    enable_parser.add_argument("--yes", "-y", action="store_true")
    enable_parser.add_argument("--cascade", action="store_true")

    disable_parser = actions.add_parser(
        "disable", parents=[global_parent], help="Disable a record or label selection"
    )
    disable_parser.add_argument("id", nargs="?")
    disable_parser.add_argument("-l", "--label", dest="labels", action="append")
    disable_parser.add_argument("--dry-run", action="store_true")
    disable_parser.add_argument("--yes", "-y", action="store_true")
    disable_parser.add_argument("--cascade", action="store_true")

    delete_parser = actions.add_parser(
        "delete", parents=[global_parent], help="Delete a record or label selection"
    )
    delete_parser.add_argument("id", nargs="?")
    delete_parser.add_argument("-l", "--label", dest="labels", action="append")
    delete_parser.add_argument("--dry-run", action="store_true")
    delete_parser.add_argument("--cascade", action="store_true")
    delete_parser.add_argument("--yes", "-y", action="store_true")

    label_parser = actions.add_parser(
        "label", parents=[global_parent], help="Set or remove labels"
    )
    label_parser.add_argument("id", nargs="?")
    label_parser.add_argument("-l", "--label", dest="labels", action="append")
    label_parser.add_argument("--set", dest="set_labels", action="append", default=[])
    label_parser.add_argument("--remove", dest="remove_labels", action="append", default=[])
    label_parser.add_argument("--dry-run", action="store_true")
    label_parser.add_argument("--yes", "-y", action="store_true")

    if group_name == "workflows":
        deps_parser = actions.add_parser(
            "deps", parents=[global_parent], help="Show workflow dependencies"
        )
        deps_parser.add_argument("id")


def _add_fixed_config_commands(
    subparsers: argparse._SubParsersAction[Any],
    global_parent: argparse.ArgumentParser,
) -> None:
    for group_name in FIXED_CONFIG_GROUPS:
        group = subparsers.add_parser(group_name, help=f"Manage {group_name} config")
        actions = group.add_subparsers(dest="action", required=True)
        get_parser = actions.add_parser("get", parents=[global_parent], help="Get config")
        _ = get_parser

        validate = actions.add_parser(
            "validate", parents=[global_parent], help="Validate config offline"
        )
        validate.add_argument("-f", "--file", dest="files", action="append", required=True)
        validate.add_argument("--config-dir", type=Path)

        apply = actions.add_parser(
            "apply", parents=[global_parent], help="Update fixed config record"
        )
        apply.add_argument(
            "-f", "--file", required=True, type=Path
        )
        apply.add_argument("--config-dir", type=Path)


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="brassctl",
        description="Thin CLI over the Brass Admin API and offline validator.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"brassctl {__version__}",
    )
    _add_global_options(parser, defaults=True)
    global_parent = _ArgumentParser(add_help=False)
    _add_global_options(global_parent, defaults=False)

    subparsers = parser.add_subparsers(dest="command", required=True)
    for group_name in ENTITY_KINDS:
        _add_entity_commands(subparsers, global_parent, group_name)

    config_group = subparsers.add_parser("config", help="Configure endpoint and credentials")
    config_actions = config_group.add_subparsers(dest="config_action", required=True)
    set_endpoint_parser = config_actions.add_parser(
        "set-endpoint", parents=[global_parent], help="Store the Brass API endpoint"
    )
    set_endpoint_parser.add_argument("url")
    login_parser = config_actions.add_parser(
        "login", parents=[global_parent], help="Store an admin token"
    )
    login_parser.add_argument("--token-stdin", action="store_true")
    config_actions.add_parser(
        "logout", parents=[global_parent], help="Remove the stored admin token"
    )
    config_actions.add_parser(
        "show", parents=[global_parent], help="Show endpoint and token source"
    )
    _add_fixed_config_commands(config_actions, global_parent)

    registry_group = subparsers.add_parser("registry", help="Inspect registries")
    registry_actions = registry_group.add_subparsers(dest="registry_action", required=True)
    registry_list_parser = registry_actions.add_parser(
        "list", parents=[global_parent], help="Show per-kind registry counts"
    )
    _ = registry_list_parser

    runs_group = subparsers.add_parser("runs", help="Inspect and cancel active runs")
    runs_actions = runs_group.add_subparsers(dest="runs_action", required=True)
    runs_list = runs_actions.add_parser(
        "list", parents=[global_parent], help="List runs"
    )
    runs_list.add_argument("--status", default="active")
    runs_list.add_argument("--workflow-id", default=None)
    runs_list.add_argument("--conversation-id", default=None)
    runs_cancel = runs_actions.add_parser(
        "cancel", parents=[global_parent], help="Cancel one run by request id"
    )
    runs_cancel.add_argument("request_id")
    runs_cancel_all = runs_actions.add_parser(
        "cancel-all", parents=[global_parent], help="Cancel all active runs"
    )
    runs_cancel_all.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip confirmation prompt",
    )

    subparsers.add_parser("status", parents=[global_parent], help="Show Brass status")
    subparsers.add_parser("reload", parents=[global_parent], help="Reload the registry")
    return parser


def _dispatch(args: argparse.Namespace) -> None:
    if args.command in ENTITY_KINDS:
        cmd_entity(args, ENTITY_KINDS[args.command])
    elif args.command == "config":
        config_action = args.config_action
        if config_action in FIXED_CONFIG_GROUPS:
            cmd_fixed_config(args, FIXED_CONFIG_GROUPS[config_action])
        elif config_action == "set-endpoint":
            cmd_config_set_endpoint(args)
        elif config_action == "login":
            cmd_config_login(args)
        elif config_action == "logout":
            cmd_config_logout(args)
        elif config_action == "show":
            cmd_config_show(args)
        else:
            raise CommandError(f"unknown config action {config_action!r}")
    elif args.command == "registry":
        cmd_registry_list(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "reload":
        cmd_reload(args)
    elif args.command == "runs":
        cmd_runs(args)
    else:
        raise CommandError(f"unknown command {args.command!r}")


def _api_exit_code(exc: ApiError) -> int:
    if exc.status_code in {401, 403}:
        return 2
    if exc.status_code == 503 or exc.status_code >= 500:
        return 3
    return 1


def _report_error(exc: Exception, output: str) -> int:
    if isinstance(exc, ApiError):
        payload = exc.envelope()
        if output == "json":
            print(json.dumps(payload, indent=2, sort_keys=True), file=sys.stderr)
        else:
            message = f"error: {exc.error}"
            if exc.detail:
                message += f": {exc.detail}"
            print(message, file=sys.stderr)
            if "persisted" in payload or "applied" in payload:
                print(
                    f"persisted: {str(payload.get('persisted')).lower()}, "
                    f"applied: {str(payload.get('applied')).lower()}",
                    file=sys.stderr,
                )
        return _api_exit_code(exc)
    if isinstance(exc, TransportError):
        if output == "json":
            print(
                json.dumps(
                    {"error": "transport_error", "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 3
    if isinstance(exc, AdminApiError):
        payload = {"error": exc.error}
        if exc.detail:
            payload["detail"] = exc.detail
        if exc.extra:
            payload.update(exc.extra)
        if output == "json":
            print(json.dumps(payload, indent=2, sort_keys=True), file=sys.stderr)
        else:
            message = f"error: {exc.error}"
            if exc.detail:
                message += f": {exc.detail}"
            print(message, file=sys.stderr)
        return 1
    if isinstance(exc, ConfigError):
        if output == "json":
            print(
                json.dumps(
                    {"error": "config_error", "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if isinstance(exc, CommandError):
        if output == "json":
            print(
                json.dumps(
                    {"error": "command_error", "detail": str(exc)},
                    indent=2,
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    raise exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except CliUsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        _dispatch(args)
    except (ApiError, TransportError, AdminApiError, ConfigError, CommandError) as exc:
        return _report_error(exc, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
