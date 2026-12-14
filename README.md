# Worldkeeper

Single-user, world-first roleplay frontend. World is the root entity; scenes are scoped to a world and carry location/time/agenda state. The model retrieves lore with a `lookup_world` tool instead of keyword triggers.

## Run

    cp .env.example .env
    # set APP_PASSWORD, SECRET_KEY, LLM_BASE_URL, LLM_MODEL
    docker compose up --build

Then open http://localhost:8000 and log in.

**Rebuild after every code change.** `docker compose restart` reuses the old image; new routes 404 until you pass `--build`.

## Importing a world

Two ways in: the **Import** link in the top nav, or the **Import a world from text** button on the worlds page.

`/worlds/import` accepts a `.txt` upload or a paste. The text is stored on the world as editable source. From the world's import page, the current source is chunked on blank lines, then single newlines, then sentence ends, then hard-sliced at `IMPORT_CHUNK_CHARS` as a last resort — the page tells you how many requests that will be before you send anything. Each chunk goes to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in an editable preview. Nothing reaches the entity table until you commit.

`IMPORT_MAX_CHUNKS` is a hard ceiling; when the source is longer, the page warns you that only the first N chunks were sent.

## Notes

- Data lives in `./data/worlds.db` (bind mount).
- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools` and forced `tool_choice`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
