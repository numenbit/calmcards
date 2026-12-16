#!/usr/bin/env python3
"""Validate and upload CalmCards flashcard JSON files via the public v1 API.

Uses Python 3 standard library modules only. Supports local validation
(``--dry-run``), UUIDv4 assignment (``--ensure-uuids``), bulk upload
(``POST /api/v1/cards/import.json``), single-card upload with 409-to-PATCH
upsert, and automatic fallback from bulk to single mode.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CARD_UUID_LENGTH = 36
DEFAULT_TIMEOUT = 30.0


class ValidationError(ValueError):
    """Raised when a local JSON deck fails validation."""


class HttpStatusError(RuntimeError):
    """Raised when the server returns an HTTP error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f'HTTP {status}: {message}')
        self.status = status
        self.message = message


class UploadRequestError(RuntimeError):
    """Raised on network or transport failure."""


@dataclass
class FileResult:
    """Per-file upload/validation counts."""

    path: Path
    added: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        """Total cards accounted for in this file."""
        return self.added + self.updated + self.skipped + self.failed


def discover_json_files(raw_paths: list[str]) -> list[Path]:
    """Resolve file and directory arguments into a deterministic list of JSON files."""
    files: list[Path] = []
    seen: set[Path] = set()

    for raw in raw_paths:
        target = Path(raw)
        if not target.exists():
            raise ValidationError(f'Path does not exist: {target}')
        if target.is_file():
            resolved = target.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(target)
        elif target.is_dir():
            for match in sorted(target.rglob('*.json')):
                if match.is_file():
                    resolved = match.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(match)
        else:
            raise ValidationError(f'Unsupported path type: {target}')

    if not files:
        raise ValidationError('No JSON files found')
    return files


def _extract_cards_container(data: Any) -> list[Any]:
    if isinstance(data, list):
        cards = data
    elif isinstance(data, dict) and isinstance(data.get('cards'), list):
        cards = data['cards']
    else:
        raise ValidationError('JSON must be an array of cards or an object with a "cards" array')

    if not cards:
        raise ValidationError('Deck contains no cards')
    for idx, card in enumerate(cards):
        if not isinstance(card, dict):
            raise ValidationError(f'Card at index {idx} must be a JSON object')
    return cards


def _ensure_card_uuids(path: Path, data: Any, cards: list[dict[str, Any]]) -> None:
    changed = False
    for idx, card in enumerate(cards):
        raw_uuid = card.get('card_uuid')
        missing = 'card_uuid' not in card or raw_uuid is None or (isinstance(raw_uuid, str) and not raw_uuid.strip())
        if missing:
            new_uuid = str(uuid.uuid4())
            cards[idx] = {'card_uuid': new_uuid, **{k: v for k, v in card.items() if k != 'card_uuid'}}
            changed = True

    if changed:
        rendered = json.dumps(data, indent=2, ensure_ascii=False) + '\n'
        encoded_size = len(rendered.encode('utf-8'))
        if encoded_size > MAX_FILE_BYTES:
            raise ValidationError(f'{path}: file exceeds 16 MB limit after adding card_uuid values')
        path.write_text(rendered, encoding='utf-8')


def _normalize_single_tags(card: dict[str, Any]) -> tuple[list[str], bool]:
    tags_provided = 'tags' in card or 'category' in card
    normalized: list[str] = []

    raw_tags = card.get('tags')
    if raw_tags is not None:
        if not isinstance(raw_tags, list):
            raise ValidationError('tags must be an array of strings')
        for item in raw_tags:
            if not isinstance(item, str):
                raise ValidationError('tags must be an array of strings')
            cleaned = item.strip().lower()
            if cleaned and cleaned not in normalized:
                normalized.append(cleaned)

    raw_category = card.get('category')
    if raw_category is not None:
        if not isinstance(raw_category, str):
            raise ValidationError('category must be a string')
        cat = raw_category.strip().lower()
        if cat and cat not in normalized:
            normalized.append(cat)

    return normalized, tags_provided


def load_and_validate_file(path: Path, *, ensure_uuids: bool = False) -> list[dict[str, Any]]:
    """Read, optionally populate UUIDs, and validate a CalmCards JSON deck."""
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValidationError(f'{path}: file size ({size} bytes) exceeds 16 MB limit')

    try:
        raw_text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f'{path}: could not read UTF-8 file ({exc})') from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f'{path}: invalid JSON ({exc})') from exc

    cards = _extract_cards_container(data)
    if ensure_uuids:
        _ensure_card_uuids(path, data, cards)

    seen_uuids: set[str] = set()
    for idx, card in enumerate(cards):
        raw_front = card.get('front')
        raw_back = card.get('back')
        if raw_front is None or isinstance(raw_front, (dict, list)) or not str(raw_front).strip():
            raise ValidationError(f'{path}: card {idx} requires non-empty "front"')
        if raw_back is None or isinstance(raw_back, (dict, list)) or not str(raw_back).strip():
            raise ValidationError(f'{path}: card {idx} requires non-empty "back"')

        raw_uuid = card.get('card_uuid')
        if raw_uuid is not None:
            if not isinstance(raw_uuid, str):
                raise ValidationError(f'{path}: card {idx} "card_uuid" must be a string')
            cleaned_uuid = raw_uuid.strip()
            if cleaned_uuid:
                if len(cleaned_uuid) > MAX_CARD_UUID_LENGTH:
                    raise ValidationError(
                        f'{path}: card {idx} "card_uuid" exceeds {MAX_CARD_UUID_LENGTH} characters'
                    )
                if cleaned_uuid in seen_uuids:
                    raise ValidationError(f'{path}: duplicate card_uuid "{cleaned_uuid}" at card {idx}')
                seen_uuids.add(cleaned_uuid)

        try:
            _normalize_single_tags(card)
        except ValidationError as exc:
            raise ValidationError(f'{path}: card {idx} {exc}') from exc

    return cards


def _extract_error_message(body: bytes, fallback: str) -> str:
    text = body.decode('utf-8', errors='replace').strip()
    if not text:
        return fallback
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:200]
    if isinstance(parsed, dict) and parsed.get('error'):
        return str(parsed['error'])
    return text[:200]


def http_json_request(
    method: str,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    """Send an authenticated JSON request using stdlib urllib."""
    body = json.dumps(payload).encode('utf-8')
    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', resp.getcode())
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read()
        msg = _extract_error_message(err_body, str(exc.reason or 'HTTP error'))
        raise HttpStatusError(exc.code, msg) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UploadRequestError(f'Network request failed: {exc}') from exc

    if not raw:
        return status, {}
    try:
        parsed = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UploadRequestError(f'Invalid JSON response from server: {exc}') from exc
    if not isinstance(parsed, dict):
        raise UploadRequestError('Unexpected non-object JSON response from server')
    return status, parsed


def upload_file_bulk(
    base_url: str,
    api_key: str,
    path: Path,
    cards: list[dict[str, Any]],
    timeout: float,
) -> FileResult:
    """Upload one file via ``POST /api/v1/cards/import.json``."""
    _, resp_data = http_json_request(
        'POST',
        f'{base_url}/api/v1/cards/import.json',
        api_key,
        {'cards': cards},
        timeout,
    )
    return FileResult(
        path=path,
        added=int(resp_data.get('added', 0)),
        updated=int(resp_data.get('updated', 0)),
        skipped=int(resp_data.get('skipped', 0)),
        failed=0,
    )


def upload_file_single(
    base_url: str,
    api_key: str,
    path: Path,
    cards: list[dict[str, Any]],
    timeout: float,
) -> FileResult:
    """Upload cards one at a time via POST /cards.json with 409-to-PATCH update."""
    result = FileResult(path=path)

    for idx, card in enumerate(cards):
        payload: dict[str, Any] = {
            'front': str(card['front']).strip(),
            'back': str(card['back']).strip(),
        }
        raw_uuid = card.get('card_uuid')
        card_uuid = raw_uuid.strip() if isinstance(raw_uuid, str) and raw_uuid.strip() else None
        if card_uuid:
            payload['card_uuid'] = card_uuid

        tags, tags_provided = _normalize_single_tags(card)
        if tags_provided:
            payload['tags'] = tags

        try:
            http_json_request('POST', f'{base_url}/api/v1/cards.json', api_key, payload, timeout)
            result.added += 1
        except HttpStatusError as exc:
            if exc.status in (401, 403):
                raise
            if exc.status == 409 and card_uuid:
                patch_payload: dict[str, Any] = {
                    'front': payload['front'],
                    'back': payload['back'],
                }
                if tags_provided:
                    patch_payload['tags'] = tags
                encoded_uuid = urllib.parse.quote(card_uuid, safe='')
                try:
                    http_json_request(
                        'PATCH',
                        f'{base_url}/api/v1/cards/{encoded_uuid}.json',
                        api_key,
                        patch_payload,
                        timeout,
                    )
                    result.updated += 1
                except HttpStatusError as patch_exc:
                    if patch_exc.status in (401, 403):
                        raise
                    result.failed += 1
                    print(f'ERROR {path} card {idx}: {patch_exc}', file=sys.stderr)
                except UploadRequestError as patch_exc:
                    result.failed += 1
                    print(f'ERROR {path} card {idx}: {patch_exc}', file=sys.stderr)
            else:
                result.failed += 1
                print(f'ERROR {path} card {idx}: {exc}', file=sys.stderr)
        except UploadRequestError as exc:
            result.failed += 1
            print(f'ERROR {path} card {idx}: {exc}', file=sys.stderr)

    return result


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description='Validate and upload CalmCards JSON decks via the CalmCards v1 API.',
    )
    parser.add_argument(
        'paths',
        nargs='+',
        help='One or more .json files or directories (searched recursively for *.json).',
    )
    parser.add_argument(
        '--url',
        default=os.environ.get('CALMCARDS_URL', ''),
        help='CalmCards server base URL (defaults to CALMCARDS_URL).',
    )
    parser.add_argument(
        '--api-key',
        default=os.environ.get('CALMCARDS_API_KEY', ''),
        help='CalmCards API key (defaults to CALMCARDS_API_KEY).',
    )
    parser.add_argument(
        '--mode',
        choices=('auto', 'single', 'bulk'),
        default='auto',
        help='Upload mode: auto (bulk with 404/405 fallback), bulk, or single (default: auto).',
    )
    parser.add_argument(
        '--dry-run',
        '--validate-only',
        action='store_true',
        dest='dry_run',
        help='Validate files locally without requiring credentials or making network calls.',
    )
    parser.add_argument(
        '--ensure-uuids',
        action='store_true',
        help='Assign UUIDv4 card_uuid values to cards missing one and rewrite JSON files before validating/uploading.',
    )
    parser.add_argument(
        '--timeout',
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f'HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT}).',
    )
    return parser


def _validate_upload_config(base_url: str, api_key: str, timeout: float) -> str | None:
    if timeout <= 0:
        return '--timeout must be a positive number'
    if not base_url:
        return 'Missing server URL: pass --url or set CALMCARDS_URL'
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return f'Invalid server URL: {base_url}'
    if not api_key:
        return 'Missing API key: pass --api-key or set CALMCARDS_API_KEY'
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on failure."""
    parser = build_parser()
    args = parser.parse_args(argv)

    base_url = str(args.url).strip().rstrip('/')
    api_key = str(args.api_key).strip()

    if not args.dry_run:
        config_error = _validate_upload_config(base_url, api_key, args.timeout)
        if config_error:
            print(f'Error: {config_error}', file=sys.stderr)
            return 1

    try:
        files = discover_json_files(args.paths)
    except ValidationError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1

    validated_decks: list[tuple[Path, list[dict[str, Any]]]] = []
    validation_errors = 0
    for path in files:
        try:
            cards = load_and_validate_file(path, ensure_uuids=args.ensure_uuids)
            validated_decks.append((path, cards))
        except ValidationError as exc:
            validation_errors += 1
            print(f'ERROR {exc}', file=sys.stderr)

    if validation_errors:
        print(
            f'Total: added=0 updated=0 skipped=0 failed={validation_errors} (validation failed)',
            file=sys.stderr,
        )
        return 1

    if args.dry_run:
        total_cards = sum(len(cards) for _, cards in validated_decks)
        for path, cards in validated_decks:
            print(f'VALID {path}: {len(cards)} card(s)')
        print(f'Dry run complete: {len(validated_decks)} file(s), {total_cards} card(s) valid.')
        print('Total: added=0 updated=0 skipped=0 failed=0')
        return 0

    active_mode = args.mode
    results: list[FileResult] = []
    auth_aborted = False

    for path, cards in validated_decks:
        file_result: FileResult | None = None
        if active_mode in ('auto', 'bulk'):
            try:
                file_result = upload_file_bulk(base_url, api_key, path, cards, args.timeout)
            except HttpStatusError as exc:
                if exc.status in (401, 403):
                    print(f'ERROR {path}: {exc}', file=sys.stderr)
                    file_result = FileResult(path=path, failed=len(cards))
                    auth_aborted = True
                elif active_mode == 'auto' and exc.status in (404, 405):
                    print(f'Bulk import endpoint unavailable (HTTP {exc.status}); falling back to single mode.')
                    active_mode = 'single'
                else:
                    print(f'ERROR {path}: {exc}', file=sys.stderr)
                    file_result = FileResult(path=path, failed=len(cards))
            except UploadRequestError as exc:
                print(f'ERROR {path}: {exc}', file=sys.stderr)
                file_result = FileResult(path=path, failed=len(cards))

        if file_result is None and active_mode == 'single':
            try:
                file_result = upload_file_single(base_url, api_key, path, cards, args.timeout)
            except HttpStatusError as exc:
                print(f'ERROR {path}: {exc}', file=sys.stderr)
                file_result = FileResult(path=path, failed=len(cards))
                if exc.status in (401, 403):
                    auth_aborted = True

        assert file_result is not None
        results.append(file_result)
        print(
            f'FILE {path}: added={file_result.added} updated={file_result.updated} '
            f'skipped={file_result.skipped} failed={file_result.failed}'
        )
        if auth_aborted:
            break

    total_added = sum(r.added for r in results)
    total_updated = sum(r.updated for r in results)
    total_skipped = sum(r.skipped for r in results)
    total_failed = sum(r.failed for r in results)
    print(f'Total: added={total_added} updated={total_updated} skipped={total_skipped} failed={total_failed}')
    return 1 if total_failed > 0 or auth_aborted else 0


if __name__ == '__main__':
    sys.exit(main())
