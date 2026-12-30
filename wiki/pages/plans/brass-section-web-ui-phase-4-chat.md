---
created: 2026-12-28
type: plan
status: implemented
summary: Phase 4 of the Brass Section Web UI — native Chat service with user-scoped conversation history, streaming replies, picker metadata, inline approvals, trace links and chat-only BFF accounts (Talos deployment verification postponed).
---

# Brass Section Web UI Phase 4 — Chat Service

Parent plan: [`brass-section-web-ui.md`](brass-section-web-ui.md).

## Goal

Replace the Chat placeholder with the final user-facing service: a local user can
hold a real conversation with Brass end-to-end without Open WebUI, with persisted
per-user history, streaming replies, explicit agent/workflow selection, inline
approval decisions and Langfuse trace links.

## Plan

- [x] **Conversation history store.** Add a PostgreSQL conversation/message store
  (startup DDL matching the shared schema pattern) with an in-memory fallback for
  DB-less dev/tests. Histories are actor-scoped by `(actor, conversation_id)`, so
  the same conversation id for two users is two independent threads.
- [x] **Conversation read APIs.** Add user-context endpoints under
  `/api/conversations` for list/create/get/messages/delete with owner scoping.
- [x] **Picker metadata.** Add `GET /api/chat/models` returning the `brass` gateway
  plus authorized routable agents and workflows with names/descriptions/models.
- [x] **Chat persistence wiring.** Persist the latest user turn and assistant reply
  from `/v1/chat/completions` for both JSON and SSE, including route, status,
  citations, approval payload and trace id. Emit a final SSE `brass` metadata frame
  (conversation id, route, status, citations, approval, trace id/url) before
  `[DONE]`; add trace id/url to non-stream `brass` metadata.
- [x] **Approval sync and polling.** When an approval is decided, update the stored
  approval card and append the resumed assistant result to conversation history;
  add `conversation_id` filtering to `/api/approvals` and poll from the Chat UI
  while a pending approval is visible.
- [x] **Chat-only BFF accounts.** Allow local BFF accounts with role `user` that
  require no admin token; forward chat token + trusted identity for `/v1/*`,
  `/api/approvals*`, `/api/conversations*` and `/api/chat/*`; reject admin API
  paths for chat-only accounts. Add local `user` / `user` dev account.
- [x] **Angular Chat service.** Build `/chat` with conversation sidebar/history,
  SSE streaming via fetch, markdown/code rendering, agent/workflow/model picker,
  stop/error states, inline Approve/Deny cards with fallback link, per-message
  trace links and responsive layout. Reuse the Config markdown renderer and
  approval marker parser conventions.
- [x] **Role-aware shell.** Hide Config/Monitor and the health chip for chat-only
  users, route them to `/chat` after login, keep admin/operator/viewer landing on
  `/config`, and skip admin workspace calls for non-admin sessions.
- [x] **Verification.** Backend conversation/chat/BFF tests, PostgreSQL store test
  (skipped without `TEST_DATABASE_URL`), Angular helper/page tests, production
  build, ruff and mypy.
- [ ] **Talos deployment (postponed).** Deploy the updated Brass + `brass-web`
  images to Talos with a chat-only account secret entry and verify Chat
  streaming/approvals against the cluster. This is deferred as a future
  improvement and is not required for Web UI v1 readiness.

## Outcome

Implemented the conversation store in `app/persistence/conversations.py`, chat
history helpers in `app/services/chat_history.py`, user-chat routes in
`app/api/conversations.py`, chat persistence/SSE metadata in `app/api/chat.py`,
approval-to-conversation sync in `app/api/approvals.py`, BFF `user` role and
user-context proxy paths in `bff/config.py` / `bff/app.py`, and the native Chat UI
in `web/src/app/pages/chat.*` plus `web/src/app/chat/chat-helpers.ts`. OpenAPI and
the typed Angular schema were regenerated; `config/web/accounts.local.yaml` gained
`user` / `user` (chat-only). Talos deployment verification is postponed as a
future improvement; Chat is complete for Web UI v1.

Deferred future improvement: delete-conversation action in the Chat UI sidebar
(with confirmation). The backend `DELETE /api/conversations/{conversation_id}`
endpoint and typed `ApiClient.deleteConversation()` method already exist; only
the sidebar UI wiring is postponed.

Review hardening followed: conversation history stores display-only approval
metadata and scrubbed assistant content (no approval capability tokens/links);
BFF always strips client-supplied identity headers; configured PostgreSQL
conversation-store schema failures fail startup instead of silently downgrading;
stream disconnects/cancellations persist the cancelled turn; in-memory/Postgres
approval updates preserve omitted fields and bump conversation `updated_at`; and
`/v1/chat/completions` returns `422` for invalid conversation ids.
