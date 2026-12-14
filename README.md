# Dreamloom

Single-user, world-first roleplay frontend. World is the root entity. Inside a world are timelines — the arcs — and inside a timeline are scenes, each an unbounded chat carrying a summary of what happened. The model retrieves lore with a `lookup_world` tool instead of keyword triggers, and owns the world state through a `set_state` tool.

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

`Cannot operate on a closed database` after a reply was requested means the retrieval lookup ran against a connection that had already closed. `make_lookup` and `make_state` both open their own connection per call, so nothing the model does mid-generation depends on the request handler's session staying open.

## Timelines and scenes

**A timeline is the arc.** It owns the shared world state — location, time, active agenda — and the point of view, and it groups the scenes that belong together. Delete a timeline from the world page; its scenes and transcripts go with it. Branching a timeline copies all of it, so an abandoned arc stays intact.

**A scene is a chat.** No length limit: send as long as you want, and start a new scene when the beat changes. Each scene keeps a running summary — who is present, where, when, what changed — rewritten by the model after every reply and seeded with the previous summary so it accumulates rather than resets. Delete a scene from the timeline page; a timeline always keeps at least one.

Summaries are how a timeline stays coherent across chats. The assembler hands the model the summaries of earlier sibling scenes and of the scenes that already exist *later* in the timeline, so starting a new scene still knows where the story came from, and rereading an early one still knows what it sets up. `SCENE_SUMMARY_CONTEXT` caps how many on each side (default 5).

**World state.** The model decides location, time and active agenda through `set_state`, called ahead of the prose, and the state is shared by every scene in the timeline. The form on the timeline page is the override, not the source: edit it and the model picks the change up.

**Point of view.** Set per timeline and switchable mid-conversation. As the *narrator* you speak for the world and any character, and the model plays everyone else. As a *character* the model writes only the world around your named character and never decides what they do. The name field offers the world's `npc` entries as a pick-list; anything you type wins. The mode is appended to the assembled prompt as a directive rather than stored as a seeded section, so existing worlds pick it up.

**Jump back.** Every message carries three controls:

- **retry from here** drops that message and everything after it, then regenerates — as long as the transcript now ends on your own turn.
- **cut to here** drops the same range without regenerating.
- **branch from here** copies the transcript *before* that message into a brand-new sibling scene, so an abandoned take stays intact.

Branching the whole scene is offered below the composer. Rewind and branch refuse to fire while a chat job is running, since both rewrite the transcript the job is reading.

## Jobs

Nothing long-running is tied to the browser. Extraction and chat replies are both `job` rows driven by `asyncio` tasks inside the worker; the request returns immediately and the page polls the job.

- **Chat.** `POST …/message` writes your turn, creates a job and redirects. The reply is generated server-side and inserted when it lands. The chat page polls and reloads itself on completion, so a refresh, a closed tab or a phone lock changes nothing. One generation per scene at a time; a second send while one runs is ignored.
- **Jobs survive navigation, not a restart.** A Python edit or crash marks running jobs failed at startup, and finished jobs expire after two days. An aborted chat keeps your turn in the transcript so you can retry.

## Importing

Both input types end at the same editable preview; nothing reaches the entity table until you commit.

Extraction redirects to `/jobs/{id}`, which draws a real progress bar: one tick per finished model call. When it finishes the page swaps itself for the draft preview at `/worlds/{id}/import/draft/{job_id}`, which is re-readable, so a refresh mid-review doesn't lose the result. Failures stop the bar and print the reason; the source is untouched and still retryable.

**Plain text.** Stored on the world as editable source. From the world's import page the source is chunked on blank lines, then single newlines, then sentence ends, then hard-sliced at `IMPORT_CHUNK_CHARS` as a last resort — the page tells you how many requests that will be before you send anything. Each chunk goes to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in the preview.

`IMPORT_MAX_CHUNKS` is a hard ceiling; when the source is longer, the page warns you that only the first N chunks were sent.

**Character cards.** A `.json` card (SillyTavern V1/V2/V3) or a `.png` card with an embedded `chara`/`ccv3` chunk. Cards are not assumed to be structured: the world name, description, tone and rules are filled from the card's own fields, a readable rendering of the whole card becomes the source text, and that source is then sent through the same job with a card-specific hint that tells the model to keep the character as one `npc` entry and split scenario, greetings, example dialogue and lorebook residue into separate entries. Pre-filled entries — the `npc` core and every enabled `character_book` entry with its keys as keywords — are inserted at the top of the preview and de-duplicated against the model's output, since re-deriving them loses detail.

If extraction fails on a card the import still completes: the world holds the full source, and the import page offers a retry.

## Schema

`init_db` migrates the old layout in place. The first run after the pre-timeline build renames `message.scene_id` to `timeline_id`, renames `scene` to `timeline`, creates a fresh `scene` table, gives every existing timeline one `Opening` scene, and re-points its messages at it. `job` gains a `scene_id` column. Nothing is dropped, and the scene/timeline split was already the shape the tables had — only the meaning of the two levels flipped.

## Notes

- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools` and forced `tool_choice`.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
- `cards.py` imports nothing but `db.normalize_kind`, so there's no cycle: `main → cards → db`.
- Jobs run in the single uvicorn worker. For one user that's fine; multiple workers would need sticky routing or a real broker.
