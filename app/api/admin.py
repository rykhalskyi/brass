"""Admin control-plane router with mandatory role declarations."""

from collections.abc import Callable
from typing import Any, TypeVar

from fastapi import APIRouter, Depends

from ..security.admin import (
    ADMIN_REQUIRED_ROLE_ATTR,
    AdminRole,
    require_admin,
    require_admin_identity,
)

F = TypeVar("F", bound=Callable[..., Any])


class AdminRouter(APIRouter):
    def add_api_route(  # type: ignore[override]
        self,
        path: str,
        endpoint: Callable[..., Any],
        **kwargs: Any,
    ) -> None:
        admin_role = kwargs.pop("admin_role", None)
        dependencies = list(kwargs.pop("dependencies", None) or [])
        existing_roles = [
            role
            for dependency in dependencies
            if isinstance(
                role := getattr(
                    getattr(dependency, "dependency", None),
                    ADMIN_REQUIRED_ROLE_ATTR,
                    None,
                ),
                AdminRole,
            )
        ]
        if not isinstance(admin_role, AdminRole):
            if not existing_roles:
                raise ValueError("admin routes must declare admin_role")
            admin_role = max(existing_roles, key=lambda role: role.rank)
        if not existing_roles:
            dependencies.insert(0, Depends(require_admin(admin_role)))
        super().add_api_route(path, endpoint, dependencies=dependencies, **kwargs)


def create_admin_router() -> AdminRouter:
    return AdminRouter(prefix="/api", dependencies=[Depends(require_admin_identity)])


router = create_admin_router()


def admin_route(
    router: AdminRouter,
    path: str,
    *,
    role: AdminRole,
    methods: list[str] | None = None,
    dependencies: list[Any] | None = None,
    **kwargs: Any,
) -> Callable[[F], F]:
    def decorator(endpoint: F) -> F:
        router.add_api_route(
            path,
            endpoint,
            admin_role=role,
            methods=methods,
            dependencies=dependencies,
            **kwargs,
        )
        return endpoint

    return decorator


from .admin_approvals import register_admin_approval_routes  # noqa: E402
from .admin_lifecycle import register_lifecycle_routes  # noqa: E402
from .admin_read import register_read_routes  # noqa: E402
from .admin_runs import register_run_routes  # noqa: E402
from .admin_write import register_write_routes  # noqa: E402

register_read_routes(router)
register_lifecycle_routes(router)
register_write_routes(router)
register_run_routes(router)
register_admin_approval_routes(router)
