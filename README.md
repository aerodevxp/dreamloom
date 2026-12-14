# Worldkeeper

Single-user, world-first roleplay frontend. World is the root entity; scenes are scoped to a world and carry location/time/agenda state. The model retrieves lore with a `lookup_world` tool instead of keyword triggers.

## Run

    cp .env.example .env
    # set APP_PASSWORD, SECRET_KEY, LLM_BASE_URL, LLM_MODEL
    docker compose up --build

Then open http://localhost:8000 and log in.

## Importing a world

`/worlds/import` accepts a `.txt` upload or a paste. The text is stored on the world as editable source. From the world's import page you can revise the source, then run extraction: the text is split on paragraph boundaries into `IMPORT_CHUNK_CHARS` chunks (capped by `IMPORT_MAX_CHUNKS`) and each chunk is sent to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in an editable preview. Nothing reaches the entity table until you commit.

## Notes

- Data lives in `./data/worlds.db` (bind mount).
- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools` and forced `tool_choice`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
