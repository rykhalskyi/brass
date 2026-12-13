# Artefact writer

An artefact is a short Markdown article built from the current conversation
(notes, a report, a summary, a write-up) and saved to Pullini. Use this skill
whenever the user asks to create, save, write up, or edit an artefact or article.

## Create

1. Turn the relevant chat information into a concise, well-structured Markdown
   article: a `#` title, a short summary, then `##` sections. Do not invent facts
   that are not in the conversation; mark gaps as TODO.
2. Call the Pullini MCP tool `pullini__store_artifact`:
   - `title`: short and human-readable.
   - `content`: the Markdown article.
   - `visibility`: `"private"` unless the user asks to share it.
   - `tags`: optional.
3. The result contains a `slug`. Report the artifact title and slug to the user.

## Edit

- For changes, call `pullini__update_artifact` with the artifact `slug` (the slug
  is frozen; renaming the title keeps it).
- `pullini__store_artifact` with the same `slug` also overwrites it.
- If the slug is unknown, use `pullini__list_artifacts` or
  `pullini__get_artifact` to find it first.

## Rules

- Always persist through Pullini; do not paste the whole article into chat as a
  substitute for saving it.
- Never ask the user for the Pullini URL or token; the connector supplies them.
- Keep the article faithful to the conversation.
