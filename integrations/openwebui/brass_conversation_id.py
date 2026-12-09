"""
title: Brass Conversation ID
author: brass
author_url: https://github.com/rykhalskyi
description: Injects the Open WebUI chat_id as conversation_id for Langfuse sessions.
version: 0.1
required_open_webui_version: 0.4.0
"""

# Brass Section — Open WebUI Filter (D-23 / M8).
#
# Injects the Open WebUI chat_id into the request body as conversation_id so Brass
# Section can use one stable LangGraph thread / Langfuse session per chat.
#
# Install: Open WebUI Admin Panel -> Functions -> Create, paste this file, Save, then
# enable it (Global, or attach it under Workspace -> Models -> <Brass model> -> Filters).
#
# Note: Filters cannot add HTTP headers, so this only sets a body field. User identity
# is forwarded separately via ENABLE_FORWARD_USER_INFO_HEADERS=true (D-13).


class Filter:
    def __init__(self):
        # Always-on: no self.toggle, so it runs for every request in scope.
        pass

    async def inlet(
        self,
        body: dict,
        __metadata__: dict | None = None,
        __chat_id__: str | None = None,
    ) -> dict:
        metadata = __metadata__ or {}
        conversation_id = __chat_id__ or metadata.get("chat_id")
        if conversation_id:
            # Unknown top-level body fields are forwarded to the provider; Brass
            # reads body.conversation_id (app/api/chat.py:70).
            body["conversation_id"] = conversation_id
        return body

    async def request(
        self,
        body: dict,
        __metadata__: dict | None = None,
        __chat_id__: str | None = None,
    ) -> dict:
        # `request` runs before every provider call; idempotent (same value each time).
        metadata = __metadata__ or {}
        conversation_id = __chat_id__ or metadata.get("chat_id")
        if conversation_id:
            body["conversation_id"] = conversation_id
        return body
