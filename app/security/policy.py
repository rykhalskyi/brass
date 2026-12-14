"""Request-time authorization policy (D-28).

Rules are layered by specificity: authenticated -> service -> role -> user.
A later rule overrides allow-lists for the same resource kind when it sets that
list (``None`` inherits; an explicit empty list denies that kind). Deny lists
accumulate across rules and always win. Unmatched resources use the policy
default (deny unless explicitly configured otherwise). Patterns use glob syntax;
tools are matched as ``server:tool``.
"""

from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from .context import UserContext


class AccessRule(BaseModel):
    agents: list[str] | None = None
    tools: list[str] | None = None
    deny_agents: list[str] = Field(default_factory=list)
    deny_tools: list[str] = Field(default_factory=list)


class SecurityPolicy(BaseModel):
    default: Literal["allow", "deny"] = "deny"
    authenticated: AccessRule = Field(default_factory=AccessRule)
    roles: dict[str, AccessRule] = Field(default_factory=dict)
    users: dict[str, AccessRule] = Field(default_factory=dict)
    services: dict[str, AccessRule] = Field(default_factory=dict)
    approval_required: list[str] = Field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "SecurityPolicy":
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text()) or {}
        return cls.model_validate(data)


class Authorizer:
    def __init__(self, policy: SecurityPolicy, *, enforce: bool = True) -> None:
        self.policy = policy
        self.enforce = enforce

    def _rules_for(self, user: UserContext) -> list[AccessRule]:
        rules: list[AccessRule] = []
        if user.is_authenticated:
            rules.append(self.policy.authenticated)
        if user.service_id and user.service_id in self.policy.services:
            rules.append(self.policy.services[user.service_id])
        if user.role:
            role_rule = self.policy.roles.get(user.role) or self.policy.roles.get(
                user.role.lower()
            )
            if role_rule is not None:
                rules.append(role_rule)
        if user.user_id and user.user_id in self.policy.users:
            rules.append(self.policy.users[user.user_id])
        return rules

    def _decide(self, user: UserContext, value: str, *, kind: str) -> bool:
        rules = self._rules_for(user)
        allow_attr = "agents" if kind == "agent" else "tools"
        deny_attr = "deny_agents" if kind == "agent" else "deny_tools"
        allow: list[str] | None = None
        denies: list[str] = []
        for rule in rules:
            rule_allow = getattr(rule, allow_attr)
            if rule_allow is not None:
                allow = rule_allow
            denies.extend(getattr(rule, deny_attr))
        if any(fnmatchcase(value, pattern) for pattern in denies):
            return False
        if allow is not None:
            return any(fnmatchcase(value, pattern) for pattern in allow)
        return self.policy.default == "allow"

    def can_use_agent(self, user: UserContext, agent_id: str) -> bool:
        if not self.enforce:
            return True
        return self._decide(user, agent_id, kind="agent")

    def can_use_tool(self, user: UserContext, server_id: str, tool_name: str) -> bool:
        if not self.enforce:
            return True
        return self._decide(user, f"{server_id}:{tool_name}", kind="tool")

    def requires_approval(self, server_id: str, tool_name: str) -> bool:
        spec = f"{server_id}:{tool_name}"
        return any(fnmatchcase(spec, pattern) for pattern in self.policy.approval_required)
