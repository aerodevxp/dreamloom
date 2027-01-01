# AGENTS.MD

A guide for AI agents and LLMs working on the Dreamloom codebase. Read this
before editing: it explains the shape of the app, where each kind of change
belongs, and the conventions that keep the server, the templates and the
client scripts in agreement.

## UI verification
After any change to frontend code, launch the vision-qa subagent with the URL
of the affected page (dev server runs at http://localhost:PORT). Require a
PASS/FAIL report before considering the task done. If the dev server isn't
running, start it first.

## What Dreamloom is

Dreamloom is a self-hosted, multi-account roleplay and interactive-fiction
frontend. Each account creates **worlds** (settings with a cast and lore),
writes inside them as one or more characters, and an LLM plays the rest of the
cast and the world. Accounts live in `accounts.py` on top of a `control.db`
beside the per-account databases; see `tenancy.py` for how a request picks one.
 The app is a FastAPI server with server-rendered Jinja2
templates and vanilla JavaScript on the front end — no SPA framework, no
client build step, no third-party JS runtime.

The running app identifies itself as `Dreamloom v0.4.0` (see
`app/__init__.py`); `app/main.py` carries a separate `BUILD` stamp that is
shown in the footer of every page and in the settings page's "Not here"
block.

## Stack

| Layer     | Technology                                                          |
|-----------|---------------------------------------------------------------------|
| Server    | Python 3, FastAPI, Uvicorn (the `uvicorn.error` logger is used throughout) |
| Database  | SQLite via stdlib `sqlite3` (see `app/db.py`)                        |
| Templates | Jinja2 (`Jinja2Templates`, `auto_reload=True`)                      |
| Frontend  | Vanilla JS, HTML, CSS. No bundler, no framework, no CDNs (except fonts) |
| Auth      | HTTP Basic Auth, one login per account — middleware in `app/main.py` |
| LLM       | OpenAI-compatible HTTP API (see `app/llm.py`)                       |
| Images    | OpenAI-compatible image API for thumbnails/avatars                  |
| Jobs      | In-process `asyncio` background tasks, tracked in the `job` table    |
| Fonts     | Bunny Fonts (a Google Fonts mirror) — Lexend + Atkinson Hyperlegible |

`requirements.txt` pins: `fastapi==0.115.6`, `uvicorn[standard]==0.34.0`,
`jinja2==3.1.5`, `python-multipart==0.0.20`, `itsdangerous==2.2.0`,
`httpx==0.28.1`. Do not introduce other runtime dependencies without a
deliberate reason.

## Repository layout

