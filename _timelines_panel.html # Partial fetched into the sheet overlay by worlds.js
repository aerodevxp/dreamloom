
Note: `app/templates/memories.html` exists and renders a `memories` list with
`importances`, `scene_title`, and `scene_when`, but there is no `memory`
table in `db.py`'s schema and no `/memories` route in `main.py`. Treat it as
a stale or in-progress template — do not assume it is wired up.

## Domain model

The core hierarchy is:

