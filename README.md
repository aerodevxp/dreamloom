# Worldkeeper

Single-user, world-first roleplay frontend. World is the root entity; scenes are scoped to a world and carry location/time/agenda state. The model retrieves lore with a `lookup_world` tool instead of keyword triggers.

## Run

    cp .env.example .env
    # set APP_PASSWORD, SECRET_KEY, LLM_BASE_URL, LLM_MODEL
    docker compose up --build

Then open http://localhost:8000 and log in.

## Notes

- Data lives in `./data/worlds.db` (bind mount).
- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
