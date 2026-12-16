---
name: calmcards
description: 'Generate validated CalmCards flashcard JSON decks and upload them to a CalmCards server using an API key or web import. Use when creating flashcards or study decks from notes, docs, codebases, or topics, formatting CalmCards JSON files, assigning card UUIDs, validating card decks, or bulk-uploading cards to CalmCards.'
---

# CalmCards Deck Builder & Uploader

Create atomic, FSRS-friendly flashcard decks in CalmCards JSON format, validate them locally, and upload them to a CalmCards instance via the bundled zero-dependency Python uploader or the web UI.

## JSON Format

Use an object wrapper with a `cards` array (a bare JSON array `[...]` is also accepted on import, though `{"cards": [...]}` is canonical and matches `/cards/export`):

```json
{
  "cards": [
    {
      "card_uuid": "550e8400-e29b-41d4-a716-446655440000",
      "front": "What HTTP status code does `POST /api/v1/cards/import.json` return when validation fails?",
      "back": "`400 Bad Request` — the entire batch is validated atomically before any cards are written.",
      "tags": ["calmcards", "api"]
    }
  ]
}
```

## Field Rules & Limits

| Field | Required | Rules & Limits |
| ----- | -------- | -------------- |
| `front` | Yes | Non-empty Markdown, plain text, or sanitized HTML (`<kbd>`, `<code>`, `<pre>`, tables, LaTeX `$...$` / `$$...$$`, `<terminal>`, `<highlight>`, `<fret-board>`, `<geojson>`). Disallowed tags (e.g. `<script>`) are stripped. |
| `back` | Yes | Same formatting and sanitization rules as `front`; must remain non-empty after stripping and sanitizing. |
| `tags` | No | Array of strings; trimmed, lowercased, empty strings dropped (max 100 chars per tag). On UUID update, supplying `tags` (even `[]`) replaces tags; omitting `tags` and `category` preserves existing tags. |
| `category` | No | Optional string; trimmed, lowercased, and merged into `tags` on import if non-empty. Prefer `tags` for new decks. |
| `card_uuid` | No | String (UUIDv4 recommended, max 36 chars, unique within a file and per user). Enables in-place updates while preserving FSRS review history (`phase`, `stability`, `difficulty`, `next_due`, `times_reviewed`). |
| File size | — | Maximum **16 MB** per JSON file / upload request. |

## Authoring Conventions

- **Atomic Q&A cards:** Focus each card on one concept, command, trade-off, or definition. Keep `front` unambiguous and `back` scannable (use concise bullets, code blocks, or `<kbd>` shortcuts).
- **Subfolder-aligned tags:** Match deck folder structure with lowercase hyphenated tags (e.g. `sre`, `system-design`, `interview-questions`).
- **Stable UUIDs for safe edits:** Always generate or preserve UUIDv4 `card_uuid` values (or run `--ensure-uuids`) so re-uploading refined wording updates cards in place without losing FSRS scheduling history.

## CLI Upload (`scripts/upload_cards.py`)

The bundled uploader uses Python 3 standard library modules only (`python3`, no `pip install` needed).

### 1. Configure credentials

Create an API key on your CalmCards `/profile` page (`rc_...`) and export:

```bash
export CALMCARDS_URL="https://cards.example.com"
export CALMCARDS_API_KEY="rc_your_lookup_secret"
```

*(You can also pass `--url` and `--api-key` on the command line.)*

### 2. Validate locally (and optionally assign UUIDs)

`--dry-run` (alias `--validate-only`) checks JSON syntax, structure, required `front`/`back`, `card_uuid` length (`<= 36`) and duplicates, `tags` types, and the 16 MB limit without credentials or network requests:

```bash
python3 scripts/upload_cards.py --dry-run path/to/deck.json
python3 scripts/upload_cards.py --ensure-uuids --dry-run path/to/decks/
```

`--ensure-uuids` populates UUIDv4 `card_uuid` values on any cards missing one and rewrites the JSON cleanly (UTF-8, 2-space indent, trailing newline) before validating or uploading.

### 3. Upload files or directories

Pass one or more `.json` files or directories (directories are searched recursively for `*.json` in sorted order):

```bash
# Default mode: tries bulk import, falls back to single-card mode on HTTP 404/405
python3 scripts/upload_cards.py path/to/decks/

# Explicit bulk mode (POST /api/v1/cards/import.json)
python3 scripts/upload_cards.py --mode bulk path/to/deck.json

# Legacy single-card mode (POST /api/v1/cards.json + PATCH on 409 conflict)
python3 scripts/upload_cards.py --mode single path/to/decks/
```

Modes:
- `auto` *(default)*: uploads each file via `POST /api/v1/cards/import.json`; if the server returns `404` or `405`, automatically falls back to `single` mode for that file and all remaining files.
- `bulk`: requires `POST /api/v1/cards/import.json`; validates atomically on the server and prints `added`, `updated`, `skipped`, and `failed` counts.
- `single`: posts each card via `POST /api/v1/cards.json` and updates existing UUIDs on HTTP `409` via `PATCH /api/v1/cards/<card_uuid>.json`.

## Manual Web Upload

1. Open `/cards/upload` in your signed-in CalmCards browser session.
2. Select or drag your `.json` file into the upload zone and submit.
3. CalmCards matches existing `card_uuid` values to update in place (preserving review progress), skips duplicate `front` text, and creates new cards for remaining entries.
