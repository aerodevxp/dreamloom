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

## The chat page

The scene *is* the page: the transcript fills the viewport, the title bar sticks to the top, the composer is pinned to the bottom. Everything else is an overlay — a settings drawer on the right (world state, scene actions, entity list) and a character switcher that drops up beside the fetch controls. Nothing occupies the prose area.

**The composer.** Textarea, then the `🎭` switcher, then `▴` and Send. Send writes your turn immediately and starts a generation. The `▴` opens a drop-up whose *Add without generating* saves the turn and stops there, so you can voice a second character before the model answers. Sending an empty box skips the write and only asks for a reply. Enter inside the textarea is a newline; Send is the trigger.

**Streaming.** Replies are streamed token by token into a live bubble. The assistant row is created before generation begins and filled as it arrives, so a reload mid-reply picks the text back up rather than restarting it — the page resumes from the character offset it already holds.

**The switcher.** `🎭` shows who you currently play *in this scene*. It posts that scene's point of view and character name. The name field offers the world's `npc` entries; anything you type wins.

## Timelines and scenes

**A timeline is the arc.** It owns the shared world state — location, time, active agenda — and it groups the scenes that belong together. Delete a timeline from the world page; its scenes and transcripts go with it.

**A scene is a chat.** No length limit: send as long as you want, and start a new scene when the beat changes. Each scene keeps a running summary — who is present, where, when, what changed — rewritten by the model after every reply and seeded with the previous summary so it accumulates rather than resets. Delete a scene from the timeline page; a timeline always keeps at least one.

Summaries are how a timeline stays coherent across chats. The assembler hands the model the summaries of earlier sibling scenes and of the scenes that already exist *later* in the timeline. `SCENE_SUMMARY_CONTEXT` caps how many on each side (default 5).

**Multi-timeline view.** `/worlds/{id}/timelines` puts every arc in a world next to the others with its state, current cast, counts and last two summaries, and a jump straight into each. Linked from the world page.

**World state.** The model decides location, time and active agenda through `set_state`, called ahead of the prose, and the state is shared by every scene in the timeline. The drawer is the override, not the source: edit it and the model picks the change up.

**Point of view.** Per scene, not per timeline. A scene is either narrated — you speak for the world and any character, and the model plays everyone else — or played as one named character, where the model writes only the world around them and never decides what they do. Switch mid-scene from the composer switcher. A new scene and a fork both inherit the point of view of the scene they came from, so you only change it where you actually want the change. The mode is appended to the assembled prompt as a directive rather than stored as a seeded section, so existing worlds pick it up.

**Jump back.** Every message carries three controls:

- **retry from here** drops that message and everything after it, then regenerates — as long as the transcript now ends on your own turn.
- **cut to here** drops the same range without regenerating.
- **branch timeline here** forks a brand-new timeline at that message: every earlier scene is copied whole, the current scene is copied only up to that message, and later scenes stay behind with the original. The fork inherits world state and each copied scene keeps its own point of view, so it reads as the same arc taking a different turn rather than a fresh start.

Branching the whole scene is in the drawer. Rewind and branch refuse to fire while a chat job is running, since both rewrite the transcript the job is reading.

## Jobs

Nothing long-running is tied to the browser. Extraction and chat replies are both `job` rows driven by `asyncio` tasks inside the worker; the request returns immediately and the page follows the job.

- **Chat.** `POST …/message` writes your turn and creates a job in the same request, so the turn is in the transcript before the redirect lands even if generation never starts. The reply streams into a fresh assistant row that the job records on itself. `GET /jobs/{id}/stream` is a server-sent event feed over that row, tailing it from a character offset; the page renders the deltas and reloads when the job finishes. Keeping the feed separate from generation is what makes a refresh, a closed tab or a phone lock harmless. One generation per scene at a time.
- **Jobs survive navigation, not a restart.** A Python edit or crash marks running jobs failed at startup, and finished jobs expire after two days. An aborted chat keeps your turn in the transcript so you can retry.

## Importing

Both input types end at the same editable preview; nothing reaches the entity table until you commit.

Extraction redirects to `/jobs/{id}`, which draws a real progress bar: one tick per finished model call. When it finishes the page swaps itself for the draft preview at `/worlds/{id}/import/draft/{job_id}`, which is re-readable, so a refresh mid-review doesn't lose the result. Failures stop the bar and print the reason; the source is untouched and still retryable.

**Plain text.** Stored on the world as editable source. From the world's import page the source is chunked on blank lines, then single newlines, then sentence ends, then hard-sliced at `IMPORT_CHUNK_CHARS` as a last resort — the page tells you how many requests that will be before you send anything. Each chunk goes to the model, which must answer with a forced `save_entries` tool call. Results merge, de-duplicate by kind + name, and land in the preview.

`IMPORT_MAX_CHUNKS` is a hard ceiling; when the source is longer, the page warns you that only the first N chunks were sent.

**Character cards.** A `.json` card (SillyTavern V1/V2/V3) or a `.png` card with an embedded `chara`/`ccv3` chunk. Cards are not assumed to be structured: the world name, description, tone and rules are filled from the card's own fields, a readable rendering of the whole card becomes the source text, and that source is then sent through the same job with a card-specific hint that tells the model to keep the character as one `npc` entry and split scenario, greetings, example dialogue and lorebook residue into separate entries. Pre-filled entries — the `npc` core and every enabled `character_book` entry with its keys as keywords — are inserted at the top of the preview and de-duplicated against the model's output, since re-deriving them loses detail.

If extraction fails on a card the import still completes: the world holds the full source, and the import page offers a retry.

## Schema

`init_db` handles three migrations. The pre-timeline one still runs once on very old databases: `message.scene_id` is renamed to `timeline_id`, `scene` is renamed to `timeline`, a fresh `scene` table is created, every existing timeline gets one `Opening` scene, and its messages are re-pointed at it. The second moves point of view from the timeline onto the scene, backfilled from the owning timeline so a chat keeps the POV it was running under. The third adds `job.message_id`, the assistant row a chat job streams into.

## Notes

- Any OpenAI-compatible `/chat/completions` endpoint works. The endpoint must support `tools`, forced `tool_choice` and `stream`. A server that ignores `stream` still works: the round falls back to a plain request and the reply arrives in one piece.
- Streaming can be buffered by a reverse proxy. The SSE route sends `X-Accel-Buffering: no` for nginx's benefit; nothing in front means nothing to configure.
- `MAX_TOOL_ROUNDS` caps retrieval loops per turn (default 4).
- `cards.py` imports nothing but `db.normalize_kind`, so there's no cycle: `main → cards → db`.
- Jobs run in the single uvicorn worker. For one user that's fine; multiple workers would need sticky routing or a real broker.

# AI Disclosure
This is a heavily AI-Assisted repository. It was built with Local LLMs. There are great alternatives out there like SillyTavern if that's not your thing.
