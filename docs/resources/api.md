---
title: API v1 reference
blurb: Programmatic access with Bearer tokens.
---

# API v1 reference

Use the versioned API to automate card management. API keys are managed from your [profile](/profile) and authenticate requests with a Bearer token.

## Authentication

All `/api/v1/*` endpoints expect a Bearer token in the `Authorization` header:

```
Authorization: Bearer rc_lookup_secret
```

Tokens are prefixed `rc_` and consist of a public lookup half and a secret half. Treat the whole string as a secret.

You can hold several named keys at once (for example one per device). Revoking a key from your profile disables only that key.

## Examples

Set `CALMCARDS_URL` to your own deployment's origin, for example
`http://127.0.0.1:5000` when using `calmcards serve` locally.

### List cards

```bash
curl -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  "$CALMCARDS_URL/api/v1/cards.json?search=%23python&per_page=25"
```

### Create a card

```bash
curl -X POST "$CALMCARDS_URL/api/v1/cards.json" \
  -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"front":"What is spaced repetition?","back":"A review schedule that expands over time.","tags":["learning"]}'
```

### Update a card

```bash
curl -X PATCH "$CALMCARDS_URL/api/v1/cards/<card_uuid>.json" \
  -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"back":"Markdown **is supported**.","tags":["learning","markdown"]}'
```

### Bulk import cards

Send either a JSON array `[card, ...]` or `{"cards": [card, ...]}`:

```bash
curl -X POST "$CALMCARDS_URL/api/v1/cards/import.json" \
  -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"cards":[{"card_uuid":"my-card-id","front":"What is spaced repetition?","back":"A review schedule that expands over time.","tags":["learning"]},{"front":"What is FSRS?","back":"Free Spaced Repetition Scheduler."}]}'
# {"added": 1, "updated": 1, "skipped": 0, "total": 2}
```

Validation is atomic — any invalid entry returns `400` without partial writes. Matching `card_uuid` values update cards in place (preserving FSRS history), matching `front` text without a `card_uuid` match is skipped, and new cards are created.

### Get a card as Markdown

```bash
curl -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  "$CALMCARDS_URL/api/v1/cards/<card_uuid>.md"
```

### Review due cards

Fetch what's due, then rate each card. The rating reschedules the card with FSRS,
exactly like a browser practice session. `front_text` / `back_text` are plain-text
versions of the markdown for clients that can't render HTML. The one formatting
they keep is bold, as `**bold**`, so a client can draw it in a bold font (or
strip the markers).

```bash
curl -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  "$CALMCARDS_URL/api/v1/review/due.json?limit=20&tags=python"

curl -X POST "$CALMCARDS_URL/api/v1/review/<card_uuid>.json" \
  -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"rating":"Good"}'
```

`rating` is one of `Again`, `Hard`, `Good`, `Easy`. Offline clients can send the
optional `reviewed_at` (ISO 8601) to replay a queued review. Future timestamps are
clamped to now. A timestamp older than the card's latest review returns `409`,
so the client can drop that stale rating.

### Upload an image

Send a PNG, JPEG, WebP or GIF (up to 5 MB) as the multipart field `file`:

```bash
curl -X POST "$CALMCARDS_URL/api/v1/media" \
  -H "Authorization: Bearer $CALMCARDS_API_KEY" \
  -F "file=@diagram.png"
# {"hash": "3f2a…", "url": "/media/3f2a…", "markdown": "![](/media/3f2a…)",
#  "mime": "image/png", "width": 1280, "height": 720}
```

Paste `markdown` into a card's `front` or `back` when you create or update it.
Add alt text inside the brackets if you like: `![a diagram](/media/3f2a…)`.
The image is re-encoded without its metadata (EXIF, GPS and so on) and stored
by content hash, so uploading the same file twice returns the same hash.
Unsupported or unreadable files return `415`, and files over the size limit
return `413`.

### Card images

Images uploaded to CalmCards appear in card Markdown as `![](/media/<sha256>)`.
Each card from `review/due.json` lists them in `images`, in order:

```json
"images": [{"side": "front", "hash": "3f2a…", "width": 640, "height": 360}]
```

Those images are left out of `front_text` / `back_text`, so the client draws
them itself. External images still appear as `[image: alt]`. `width` and
`height` describe the device variant: a still PNG or JPEG of at most 640×480
that any client can decode. Download it with:

```bash
curl -H "Authorization: Bearer $CALMCARDS_API_KEY" -o image \
  "$CALMCARDS_URL/api/v1/media/<hash>?variant=device"
```

Leave out `?variant=device` to get the original upload with its metadata
stripped. Images are content-addressed and never change, so cache them by
hash for as long as you like.

### Cards that need a browser

Some cards don't survive the trip to plain text: chord diagrams, math and raw
HTML layouts. For those, `review/due.json` sets `needs_browser: true` on the
card, so a client can tell the user to open it on the web. Code blocks, the
terminal widget and simple inline formatting read fine as text and leave it
`false`. Chord diagrams still show up in the text as `[chord diagram: C]`.

Clients that can't show them should add `skip_browser=1` to `review/due.json`.
Those cards are then left out before `limit` applies, so they never crowd out
the rest, and `skipped_total` counts them. The LÖVE client does this.

## Pairing a device

Devices without a keyboard can get their own API key by showing a QR code
instead of having one typed in. No API key is needed for these two calls.

```bash
curl -X POST "$CALMCARDS_URL/api/v1/pair" \
  -H "Content-Type: application/json" \
  -d '{"device_name": "Anbernic RG35XX"}'
# {"code": "ABCD-2345", "device_token": "…", "pair_url": "https://…/pair?code=ABCD-2345",
#  "expires_in": 600, "interval": 3}
```

Show `pair_url` as a QR code and `code` as text. The user opens the URL (or
types the code at `/pair`), signs in, and approves. Meanwhile, poll every
`interval` seconds:

```bash
curl -X POST "$CALMCARDS_URL/api/v1/pair/poll" \
  -H "Content-Type: application/json" \
  -d '{"device_token": "…"}'
```

| Status | Body | Meaning |
| ------ | ---- | ------- |
| `202` | `{"status": "pending"}` | Not approved yet; keep polling |
| `200` | `{"status": "approved", "api_key": "rc_…"}` | Store the key. It is returned only once |
| `403` | `{"status": "denied"}` | The user denied the device |
| `410` | `{"status": "expired"}` | Expired, unknown or already collected; start again |

Approving creates a new named key that you can revoke from your profile.

## Endpoints

| Method | Path | Purpose |
| ------ | ---- | ------- |
| `GET` | `/api/v1/cards.json` | List cards with optional `search`, `tags`, `flagged`, `page`, `per_page` |
| `POST` | `/api/v1/cards.json` | Create a card from JSON |
| `POST` | `/api/v1/cards/import.json` | Bulk-import cards from JSON (upsert by `card_uuid`, skip duplicate fronts) |
| `GET` | `/api/v1/cards/<card_uuid>.json` | Fetch one card as JSON |
| `PATCH` | `/api/v1/cards/<card_uuid>.json` | Update card fields from JSON |
| `DELETE` | `/api/v1/cards/<card_uuid>.json` | Delete a card |
| `GET` | `/api/v1/cards/<card_uuid>.md` | Export one card as Markdown |
| `GET` | `/api/v1/tags.json` | List tags currently attached to your cards |
| `GET` | `/api/v1/review/due.json` | Cards to review now (overdue first, then new) with optional `limit`, `tags`, `include_new` |
| `POST` | `/api/v1/review/<card_uuid>.json` | Rate a card and reschedule it |
| `POST` | `/api/v1/media` | Upload an image (multipart `file`) and get Markdown to embed it |
| `GET` | `/api/v1/media/<hash>` | Download one of your images, optionally `?variant=device` |
| `POST` | `/api/v1/pair` | Start device pairing (no API key needed) |
| `POST` | `/api/v1/pair/poll` | Poll a pairing request for its API key (no API key needed) |

These `/api/v1` endpoints are the only supported public API. Any other `/api/*` routes are internal to the web app and may change without notice — don't build against them.
