# Worldkeeper

Single-user, world-first roleplay frontend. World is the root entity; scenes are scoped to a world and carry location/time/agenda state. The model retrieves lore with a `lookup_world` tool instead of keyword triggers.

## Run

    cp .env.example .env
    # set APP_PASSWORD, SECRET_KEY, LLM_BASE_URL, LLM_MODEL
    docker compose up --build

Then open http://localhost:8000 and log in.

**Rebuild after every code change.** `docker compose restart` reuses the old image; new routes and template edits don't appear until you pass `--build`.

Every page carries a build stamp in the footer and is served with `Cache-Control: no-store`. If the stamp doesn't match the current `BUILD` constant in `app/main.py`, you are looking at a stale image or a cached page, not the code.

## Troubleshooting

`sqlite3.OperationalError: attempt to write a readonly database` means the container can read its data path but not write it. The default compose file uses a named volume, which avoids this. If you switch to a bind mount:

- **SELinux hosts (Fedora, RHEL, CentOS):** the mount needs the `:Z` flag — `./data:/data:Z`.
- **Wrong ownership:** `sudo chown -R $(id -u):$(id -g) ./data`.

The app probes write access at startup and prints the same hints to the log when it fails.

## Importing

Two paths, chosen automatically from the input:

**Character cards.** A `.json` card (SillyTavern V1/V2/V3) or a `.png` card with an embedded `chara`/`ccv3` chunk. Cards are already structured, so they skip extraction: name becomes the world, description and personality become an `npc` entity, tags become its keywords, `system_prompt` and `post_history_instructions` become the world rules, scenario / greetings / example dialogue / creator notes become `lore` entries, and every `character_book` entry becomes an entity of its own kind. A readable rendering of the card is stored as the world's source text so it can still be re-extracted later. Pasting card JSON into the textarea works too.

**Plain text.** The import form is on the front page, posting to `/worlds/import` (also reachable as `/import`). The text is stored on the world as editable source. From the world's import page, the source is chunked on blank lines, then single newlines, then sentence ends, then hard-sliced at `IMPORT_CHUNK_CHARS` as a last resort — the page tells you how many requests that will be before you send anything. Each chunk goes to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in an editable preview. Nothing reaches the entity table until you commit.

`IMPORT_MAX_CHUNKS` is a hard ceiling; when the source is longer, the page warns you that only the first N chunks were sent.

## Notes

- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools` and forced `tool_choice`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
- `cards.py` imports nothing but `db.normalize_kind`, so there's no cycle: `main → cards → db`.
