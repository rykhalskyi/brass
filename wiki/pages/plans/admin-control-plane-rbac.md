---
created: 2026-12-17
type: plan
status: implemented
summary: Phase 5 / A1 first step — dedicated control-plane admin principals, token→role config, RBAC dependencies, audit and fail-closed behavior, separate from end-user request auth.
---

# Admin RBAC foundation (Phase 5 / A1) — implementation plan

Status: implemented 2026-12-17 — `BRASS_ADMIN_TOKENS` (`SecretStr`), admin
principal/roles/authenticator/RBAC dependency, admin router guard, unified admin
audit events, lifespan wiring and tests. Admin API endpoints (A3/A4) remain.

Implements the control-plane authentication + authorization slice of A1 from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §2.2/§8.
First executable step of Phase 5: build the admin auth gate before any admin
`/api/*` endpoint exists.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`../architecture.md`](../architecture.md) §11, §15;
[`../../decisions.md`](../../decisions.md) D-27, D-28, D-42, D-43;
[`phase-4-knowledge-tools.md`](phase-4-knowledge-tools.md) §4.5;
[`../research/brassctl-cli.md`](../research/brassctl-cli.md).

## Goal

Give Brass a dedicated **control-plane identity layer**:

- admin operators/automation authenticate with bearer tokens configured as
  `principal_id:role:token`;
- roles are fixed RBAC roles `viewer < operator < admin`;
- every future admin endpoint uses one enforced dependency to require a role,
  with structural enforcement so a route cannot silently omit it;
- admin auth is fail-closed and completely separate from end-user
  `UserContext` / Open WebUI forwarded identity / `config/security.yaml`.

## Current state / gap

- Request-time auth exists in `app/security/auth.py`: `BRASS_AUTH_ENABLED`,
  shared/per-client `BRASS_API_TOKEN(S)`, optional trusted forwarded
  `X-OpenWebUI-User-*` identity → `UserContext`.
- Request-time policy exists in `app/security/policy.py` (`Authorizer`) for
  agents/tools only. `UserContext.role` can come from forwarded headers and must
  not authorize the control plane.
- `app/api/approvals.py` has an ad-hoc `_is_admin()` check based on
  `UserContext.role`; it is not a control-plane auth layer.
- There are no `/api/*` admin endpoints yet (A3/A4 pending), and no admin
  principal/role model, config, dependency or audit events.
- `app/main.py` wires the request `Authenticator`/`Authorizer` and handles
  `AuthenticationError` as 401.

## Scope

In scope (this step):

- `BRASS_ADMIN_TOKENS` setting + parser/validation with secret masking.
- `AdminPrincipal`, `AdminRole`, `AdminAuthenticator`, role hierarchy and
  `require_admin(...)` route dependency + admin-router structural guard.
- Unified audit helper/events for admin auth/authorization.
- Lifespan wiring, `.env.example` and docs; unit + API-dependency + lifespan
  tests.

Out of scope (later A1/A2–A6 work):

- Admin API read/write endpoints (A3/A4), persistent registry store (A2.1 core,
  A2.2 extended configs),
  `brassctl` (A5), Web UI (A6).
- Database-backed admin user/role tables; OIDC/SSO. Keep principal/authenticator
  interfaces swappable for OIDC later.
- Changing end-user policy in `config/security.yaml` or moving approval policy
  to the Admin API.
- **Tracked follow-up (A1/A3):** migrate the approvals admin bypass
  `_is_admin()` in `app/api/approvals.py:37`, which still trusts forwarded
  `UserContext.role`, to `AdminPrincipal` when the approvals admin path is split
  from end-user auth. It must not be mistaken for control-plane auth in the
  meantime.

## Design

### 1. Configuration — `BRASS_ADMIN_TOKENS`

Environment/Secret setting in `app/config.py` as
`brass_admin_tokens: SecretStr | None = None` (Pydantic `SecretStr` masks it from
`repr`/`str` and JSON dumps). Use `get_secret_value()` only inside
`AdminAuthenticator.from_settings`; never interpolate raw token values into
`ValueError` messages or logs.

```text
BRASS_ADMIN_TOKENS="alice:admin:<token-a>,alice:admin:<token-b>,ci:operator:<token>,dash:viewer:<token>"
```

Rules (`AdminAuthenticator.from_settings`):

- Comma-separated entries; each entry split with `split(":", 2)` into
  `principal_id:role:token` (tokens may contain `:`, not `,`).
- Principal ids must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (validated so
  `admin:<id>` stays well under the 128-char audit sanitization limit and
  truncation cannot create collisions).
- Trim fields; reject empty id/token, unknown role, duplicate tokens, and the
  same principal id with conflicting roles. Repeated entries for the same
  principal id are allowed only with the same role, providing multiple valid
  tokens for rotation.
- Check raw admin tokens against raw `BRASS_API_TOKEN` / `BRASS_API_TOKENS`
  values before hashing/discarding admin plaintext; reject any collision (no
  token can be both end-user and admin).
- Unset/empty → `AdminAuthenticator.disabled()`: no admin principals; all admin
  dependency checks fail closed (401 with reason `admin_auth_disabled`). Startup
  logs a warning; never fall back to `BRASS_API_TOKEN`, anonymous, or forwarded
  role headers.
- Malformed setting → `ValueError` at startup (same pattern as request auth
  misconfiguration), including entry position/principal id only — never the token.
- `BRASS_ADMIN_TOKENS` is independent of `BRASS_AUTH_ENABLED`: disabling
  request auth does not disable or weaken admin auth.
- Store only SHA-256 digests of UTF-8 token bytes in memory. Authenticate by
  hashing the presented token once, then scanning **all** stored digests with
  `secrets.compare_digest` (no dict lookup by hash and no early exit) and
  returning the match after the scan. Never include tokens/digests in reprs,
  logs, audit records or error messages.

### 2. Types + authenticator — `app/security/admin.py`

- `AdminRole` ordered enum: `viewer < operator < admin` (`rank` / `allows`).
- `AdminPrincipal` frozen dataclass: `id`, `role`, `auth_method="bearer"`;
  `actor` property `admin:<id>`; no forwarded fields.
- `AdminAuthenticator`:
  - `from_settings(settings)`, `disabled()`.
  - `authenticate(headers) -> AdminPrincipal`; missing/invalid bearer raises
    401 (`AuthenticationError`-compatible, `WWW-Authenticate: Bearer`;
    disabled/unset returns a distinct `admin_auth_disabled` reason/internal
    error).
  - Header parsing reuses bearer scheme rules; forwarded
    `X-OpenWebUI-User-*` headers are ignored entirely.
- Keep the interface small so an OIDC-backed implementation can later return the
  same `AdminPrincipal`.

### 3. RBAC enforcement

- `AdminAuthorizer` (or module helper) maps role hierarchy to permission:
  `principal.role.allows(required)`.
- FastAPI dependency factory `require_admin(required: AdminRole)`:
  1. read `request.app.state.admin_authenticator` (missing → disabled auth);
  2. authenticate the `Authorization` header; on failure emit `admin_auth`
     denied (except disabled/unset, see §4) and raise 401;
  3. check required role; emit `admin_authorization` denied and raise 403 on
     insufficiency;
  4. return `AdminPrincipal` on success.
- Structural enforcement for A3/A4 routes:
  - Provide an `admin_router` (in `app/api/admin.py`) with a router-level
    authentication dependency (`require_admin_identity`) that rejects
    unauthenticated callers on every route.
  - Provide a route-registration helper/wrapper that **requires** an explicit
    `role: AdminRole` argument, stamps route metadata (e.g.
    `admin_required_role`) and attaches `require_admin(role)`; routes without a
    declared role cannot be registered on the admin router.
  - Add a test that enumerates registered admin-router routes and fails if any
    `/api/*` control-plane route lacks the declared admin role/auth dependency.
- Initial route-role intent for A3/A4: viewer = read/status/registries;
  operator = enable/disable/reload; admin = create/edit/delete/policy. Endpoints
  pass the minimum role explicitly; no implicit admin.
- Add a 403 exception type/handler in `app/main.py` alongside the existing 401
  handler (JSON `{"error": ...}`, no internals).
- Wire `app.state.admin_authenticator = build_admin_authenticator(settings)` in
  lifespan; log a warning when unconfigured.

### 4. Audit

One schema, one set of event names — extend `app/services/audit.py` with
`audit_admin_event(...)` writing `brass.audit` records:

- `event`: `admin_auth`, `admin_authorization`, later `admin_action`.
- `outcome`: `allowed` / `denied`.
- `actor`: `admin:<id>` when a principal is known, otherwise `anonymous`.
- `role`: the principal role when known.
- `path`, `method`, `resource`, `reason` (all sanitized/truncated as today). Do
  **not** add a duplicate `principal_id` field — `actor` carries the identity.
- Never log tokens, Authorization headers, digests, or raw request bodies.

Emission rules:

- Enabled auth: emit `admin_auth` denied for missing/invalid bearer tokens;
  emit `admin_authorization` denied for insufficient role.
- Disabled/unset admin auth: startup logs a warning; `require_admin` rejects
  with 401 reason `admin_auth_disabled` and **does not** emit per-request audit
  records (avoids audit flooding from misconfigured/probe traffic).
- Do not audit successful reads. Expose an `audit_admin_action` helper so A3/A4
  mutations emit `admin_action` (`allowed`/`denied`) consistently.

## Milestones

### M1 — Config, roles, authenticator

- Add `brass_admin_tokens: SecretStr | None` to `app/config.py` + `.env.example`
  comments.
- Add `app/security/admin.py` with `AdminRole`, `AdminPrincipal`,
  `AdminAuthenticator`, parsing/validation/digests and `build_admin_authenticator`.
- Tests for valid parsing (including colon in token and multiple tokens for the
  same principal id/role), invalid role, conflicting role for one id, duplicate
  token, principal-id charset/length, API-token collision (against raw request
  config), unset → disabled, independent of `BRASS_AUTH_ENABLED`, forwarded
  headers ignored, and `repr(settings)` / validation errors never expose tokens.

### M2 — Dependency, errors, audit, wiring

- Add `require_admin_identity` + `require_admin(required)` + admin route helper
  that requires an explicit role, and 403 error type/handler.
- Extend audit module with the unified `admin_auth` / `admin_authorization` /
  `admin_action` schema and emission rules above.
- Wire `AdminAuthenticator` into `app/main.py` lifespan; startup warning when
  unset; malformed config fails startup. Add a real lifespan startup test
  (setting env + `get_settings.cache_clear()`) covering valid wiring, malformed
  config failure, and unset fail-closed behavior.
- Tests (test-only FastAPI route / admin router): missing/invalid token 401;
  viewer/operator/admin role matrix; insufficient role 403; fail-closed
  disabled/unset; admin auth works with request auth disabled; audit events
  emitted with no token leakage and no audit events when disabled; 401/403
  response shapes; structural route test for declared admin role dependencies.

### M3 — Docs and verification

- Document `BRASS_ADMIN_TOKENS` format (including rotation by overlapping
  entries), roles, fail-closed behavior and Secret placement (homelab
  `brass-admin` Secret, not `config/security.yaml`) in `.env.example` and
  `wiki/pages/specs/admin-control-plane.md` / build docs.
- Update A1 status wording to "request-time policy + admin RBAC foundation
  implemented; Admin API to enforce it in A3/A4".
- Run `uv run pytest -q && uv run ruff check . && uv run mypy app`; keep existing
  security/auth tests green.
- Regenerate wiki index and append a wiki log entry.

## Acceptance — definition of done

- [x] `BRASS_ADMIN_TOKENS` is a `SecretStr`; parses validated principals with
      roles; malformed/colliding config fails startup without echoing tokens;
      only digests stored and compared via full `compare_digest` scan.
- [x] Rotation works without outage by adding a second token entry for the same
      principal id/role; conflicting roles for one id are rejected.
- [x] Unset admin tokens fail closed: admin dependency rejects every request
      (401, `admin_auth_disabled`, no per-request audit flood), with no fallback
      to request auth, forwarded roles or anonymous.
- [x] Admin auth stays enforced even when `BRASS_AUTH_ENABLED=false`.
- [x] Role hierarchy works and `require_admin(role)` returns/denies correctly
      with 401/403 responses, audited with the unified event schema.
- [x] Forwarded Open WebUI identity/role cannot authenticate as an admin or
      satisfy an admin role check.
- [x] Admin router structurally requires an explicit role; test fails if an
      admin route omits the admin auth/role dependency; real lifespan wiring and
      startup failure are tested.
- [x] Docs, tests, ruff and mypy green.

## Risks / notes

- **Token format**: commas separate entries; tokens must not contain commas.
  Use high-entropy tokens. Rotation is supported by overlapping entries for the
  same principal id/role (add new, deploy, cut over, remove old).
- **Not a user table**: admin principals are static env/Secret config for now;
  no Postgres admin users/roles table. OIDC or store-backed admin accounts can
  come later behind the same `AdminPrincipal` contract, with a bootstrap
  credential still in a Secret.
- **No endpoints in this slice**: enforcement is tested via the admin router /
  isolated test app; real admin routes land in A3/A4 and must be registered
  through the role-requiring admin router helper.
- **Naming collision**: never reuse `UserContext.role` or trusted forwarded
  `X-OpenWebUI-User-Role` for control-plane authorization. The approvals
  `_is_admin()` seam is an explicit tracked follow-up, not a precedent.
