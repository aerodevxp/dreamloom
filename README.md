# Worldkeeper

Single-user, world-first roleplay frontend. World is the root entity; scenes are scoped to a world and carry location/time/agenda state. The model retrieves lore with a `lookup_world` tool instead of keyword triggers.

## Run

    cp .env.example .env
    # set APP_PASSWORD, SECRET_KEY, LLM_BASE_URL, LLM_MODEL
    docker compose up --build

Then open http://localhost:8000 and log in.

## Live reload

`app/` is bind-mounted into the container and uvicorn runs with `--reload`, so edits apply without a rebuild:

- Editing a `.py` file restarts the worker within a second.
- Editing a template or stylesheet needs no restart — Jinja runs with `auto_reload` and static files are served from disk. Refresh the browser.
- The watcher is scoped to `app/`, so database writes to the `/data` volume don't trigger restarts.
- The `:Z` on the mount is required on SELinux hosts (Fedora, RHEL, CentOS).
- Only rebuild with `--build` when `requirements.txt` or the `Dockerfile` changes. The image `CMD` has no `--reload`; compose overrides it, so the image remains usable for a plain deployment.

Every page carries a build stamp in the footer and is served with `Cache-Control: no-store`, so a cached page never masks a change.

## Troubleshooting

`sqlite3.OperationalError: attempt to write a readonly database` means the container can read its data path but not write it. The default compose file uses a named volume, which avoids this. If you switch to a bind mount:

- **SELinux hosts (Fedora, RHEL, CentOS):** the mount needs the `:Z` flag — `./data:/data:Z`.
- **Wrong ownership:** `sudo chown -R $(id -u):$(id -g) ./data`.

The app probes write access at startup and prints the same hints to the log when it fails.

## Importing

Both input types end at the same editable preview; nothing reaches the entity table until you commit.

Extraction is a background job, not a blocking request. Starting one writes a `job` row, redirects to `/jobs/{id}`, and returns immediately. That page polls the job and draws a real progress bar: one tick per finished model call. When the job finishes it swaps itself for the draft preview at `/worlds/{id}/import/draft/{job_id}`, which is re-readable, so a refresh mid-review doesn't lose the result. Failures stop the bar and print the reason; the source is untouched and still retryable.

Jobs left running by a restart are marked failed at startup, and finished jobs expire after two days.

**Plain text.** Stored on the world as editable source. From the world's import page the source is chunked on blank lines, then single newlines, then sentence ends, then hard-sliced at `IMPORT_CHUNK_CHARS` as a last resort — the page tells you how many requests that will be before you send anything. Each chunk goes to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in the preview.

`IMPORT_MAX_CHUNKS` is a hard ceiling; when the source is longer, the page warns you that only the first N chunks were sent.

**Character cards.** A `.json` card (SillyTavern V1/V2/V3) or a `.png` card with an embedded `chara`/`ccv3` chunk. Cards are not assumed to be structured: the world name, description, tone and rules are filled from the card's own fields, a readable rendering of the whole card becomes the source text, and that source is then sent through the same job with a card-specific hint that tells the model to keep the character as one `npc` entry and split scenario, greetings, example dialogue and lorebook residue into separate entries. Pre-filled entries — the `npc` core and every enabled `character_book` entry with its keys as keywords — are inserted at the top of the preview and de-duplicated against the model's output, since re-deriving them loses detail.

If extraction fails on a card the import still completes: the world holds the full source, and the import page offers a retry.

## Notes

- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools` and forced `tool_choice`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
- `cards.py` imports nothing but `db.normalize_kind`, so there's no cycle: `main → cards → db`.
- Jobs run as `asyncio` tasks in the single uvicorn worker. That's fine for one user; a multi-worker deployment would need the poll to hit the same process or the job state to move to a broker.
