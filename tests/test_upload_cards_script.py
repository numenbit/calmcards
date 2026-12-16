"""Tests for the zero-dependency CalmCards uploader script."""
import io
import json
import subprocess
import sys
import urllib.error
import uuid
from importlib import util as importlib_util
from pathlib import Path
from urllib.parse import urlparse

import pytest

from src.api_keys import create_api_key
from src.models import Card

SCRIPT_PATH = Path(__file__).resolve().parent.parent / 'skills' / 'calmcards' / 'scripts' / 'upload_cards.py'
_SPEC = importlib_util.spec_from_file_location('upload_cards_script', SCRIPT_PATH)
assert _SPEC and _SPEC.loader
upload_cards = importlib_util.module_from_spec(_SPEC)
sys.modules['upload_cards_script'] = upload_cards
_SPEC.loader.exec_module(upload_cards)


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode('utf-8')

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(url: str, status: int, message: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url,
        status,
        message,
        hdrs={},
        fp=io.BytesIO(json.dumps({'error': message}).encode('utf-8')),
    )


def _write_json(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
    return path


def test_dry_run_validates_without_credentials_or_network(tmp_path, monkeypatch, capsys):
    def _forbid_network(*_args, **_kwargs):
        raise AssertionError('urlopen must not be called in --dry-run')

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', _forbid_network)
    monkeypatch.delenv('CALMCARDS_URL', raising=False)
    monkeypatch.delenv('CALMCARDS_API_KEY', raising=False)

    obj_file = _write_json(
        tmp_path / 'deck_obj.json',
        {'cards': [{'card_uuid': 'u-1', 'front': 'Q1', 'back': 'A1', 'tags': ['sre']}]},
    )
    list_file = _write_json(
        tmp_path / 'deck_list.json',
        [{'front': 'Q2', 'back': 'A2', 'category': 'system-design'}],
    )

    rc = upload_cards.main(['--dry-run', str(obj_file), str(list_file)])
    assert rc == 0
    out = capsys.readouterr().out
    assert 'VALID' in out
    assert '2 file(s), 2 card(s) valid' in out

    rc_alias = upload_cards.main(['--validate-only', str(obj_file)])
    assert rc_alias == 0


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'cards': 'not-a-list'},
        [],
        {'cards': []},
        ['not-an-object'],
        [{'front': '   ', 'back': 'A'}],
        [{'front': 'Q', 'back': ''}],
        [{'front': 'Q'}],
        [{'front': 'Q', 'back': 'A', 'card_uuid': 42}],
        [{'front': 'Q', 'back': 'A', 'card_uuid': 'x' * 37}],
        [
            {'front': 'Q1', 'back': 'A1', 'card_uuid': 'dup-1'},
            {'front': 'Q2', 'back': 'A2', 'card_uuid': ' dup-1 '},
        ],
        [{'front': 'Q', 'back': 'A', 'tags': 'not-a-list'}],
        [{'front': 'Q', 'back': 'A', 'tags': ['ok', 123]}],
        [{'front': 'Q', 'back': 'A', 'category': ['bad']}],
    ],
)
def test_dry_run_rejects_invalid_payloads(tmp_path, payload):
    deck = _write_json(tmp_path / 'bad.json', payload)
    assert upload_cards.main(['--dry-run', str(deck)]) == 1


def test_dry_run_rejects_invalid_json_and_oversized_file(tmp_path, capsys):
    bad_json = tmp_path / 'syntax.json'
    bad_json.write_text('{bad json', encoding='utf-8')
    assert upload_cards.main(['--dry-run', str(bad_json)]) == 1

    huge = tmp_path / 'huge.json'
    with huge.open('wb') as handle:
        handle.seek(upload_cards.MAX_FILE_BYTES)
        handle.write(b' ')
    assert upload_cards.main(['--dry-run', str(huge)]) == 1
    assert 'exceeds 16 MB' in capsys.readouterr().err


def test_ensure_uuids_populates_missing_and_formats_cleanly(tmp_path):
    deck = _write_json(
        tmp_path / 'deck.json',
        {
            'cards': [
                {'front': 'No UUID', 'back': 'A1', 'tags': ['one']},
                {'card_uuid': '', 'front': 'Empty UUID', 'back': 'A2'},
                {'card_uuid': None, 'front': 'Null UUID', 'back': 'A3'},
                {'card_uuid': 'keep-existing-id', 'front': 'Existing', 'back': 'A4'},
            ],
        },
    )

    rc = upload_cards.main(['--ensure-uuids', '--dry-run', str(deck)])
    assert rc == 0

    raw = deck.read_text(encoding='utf-8')
    assert raw.endswith('\n')
    assert '  "cards": [\n' in raw

    parsed = json.loads(raw)
    cards = parsed['cards']
    assert cards[3]['card_uuid'] == 'keep-existing-id'
    for idx in range(3):
        assigned = uuid.UUID(cards[idx]['card_uuid'])
        assert assigned.version == 4

    # Re-running when all UUIDs exist leaves file untouched
    before_bytes = deck.read_bytes()
    assert upload_cards.main(['--ensure-uuids', '--dry-run', str(deck)]) == 0
    assert deck.read_bytes() == before_bytes


def test_directory_recursion_is_deterministic(tmp_path, monkeypatch, capsys):
    _write_json(tmp_path / 'z_top.json', [{'front': 'Z', 'back': 'A'}])
    _write_json(tmp_path / 'nested' / 'a_sub.json', [{'front': 'A', 'back': 'A'}])
    (tmp_path / 'nested' / 'notes.txt').write_text('ignored', encoding='utf-8')

    seen_fronts = []

    def fake_urlopen(req, timeout=30.0):
        payload = json.loads(req.data.decode('utf-8'))
        seen_fronts.append(payload['cards'][0]['front'])
        return _FakeHTTPResponse(200, {'added': 1, 'updated': 0, 'skipped': 0, 'total': 1})

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', fake_urlopen)

    rc = upload_cards.main(['--url', 'https://cards.example.com/', '--api-key', 'rc_secret', '--mode', 'bulk', str(tmp_path)])
    assert rc == 0
    assert seen_fronts == ['A', 'Z']
    out = capsys.readouterr().out
    assert 'Total: added=2 updated=0 skipped=0 failed=0' in out

    empty_dir = tmp_path / 'empty'
    empty_dir.mkdir()
    assert upload_cards.main(['--dry-run', str(empty_dir)]) == 1
    assert upload_cards.main(['--dry-run', str(tmp_path / 'missing.json')]) == 1


def test_single_mode_create_and_409_patch_update(tmp_path, monkeypatch, capsys):
    deck = _write_json(
        tmp_path / 'single.json',
        [
            {'front': 'Create me', 'back': 'Ans 1', 'tags': ['SRE'], 'category': 'Linux'},
            {'card_uuid': 'existing-1', 'front': 'Update me', 'back': 'Ans 2'},
            {'card_uuid': 'clear-1', 'front': 'Clear tags', 'back': 'Ans 3', 'tags': []},
        ],
    )

    calls = []

    def fake_urlopen(req, timeout=30.0):
        body = json.loads(req.data.decode('utf-8'))
        calls.append((req.get_method(), req.full_url, body, req.headers.get('Authorization')))
        if req.get_method() == 'POST' and body.get('card_uuid') in {'existing-1', 'clear-1'}:
            raise _http_error(req.full_url, 409, 'card_uuid already exists')
        return _FakeHTTPResponse(201 if req.get_method() == 'POST' else 200, {'card': {}})

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', fake_urlopen)

    rc = upload_cards.main(['--url', 'https://cards.example.com', '--api-key', 'rc_test_key', '--mode', 'single', str(deck)])
    assert rc == 0

    assert [(c[0], c[1]) for c in calls] == [
        ('POST', 'https://cards.example.com/api/v1/cards.json'),
        ('POST', 'https://cards.example.com/api/v1/cards.json'),
        ('PATCH', 'https://cards.example.com/api/v1/cards/existing-1.json'),
        ('POST', 'https://cards.example.com/api/v1/cards.json'),
        ('PATCH', 'https://cards.example.com/api/v1/cards/clear-1.json'),
    ]
    # First POST merged tags and category
    assert calls[0][2]['tags'] == ['sre', 'linux']
    # Omitted tags on existing-1 stays omitted in PATCH so server preserves existing tags
    assert 'tags' not in calls[2][2]
    # Explicit tags: [] is forwarded in PATCH so server clears tags
    assert calls[4][2]['tags'] == []

    out = capsys.readouterr().out
    assert 'Total: added=1 updated=2 skipped=0 failed=0' in out


@pytest.mark.parametrize('fallback_status', [404, 405])
def test_auto_mode_falls_back_from_404_or_405_to_single_for_remaining_files(tmp_path, monkeypatch, capsys, fallback_status):
    file1 = _write_json(tmp_path / '01.json', [{'card_uuid': 'u1', 'front': 'Q1', 'back': 'A1'}])
    file2 = _write_json(tmp_path / '02.json', [{'front': 'Q2', 'back': 'A2'}])

    endpoints_hit = []

    def fake_urlopen(req, timeout=30.0):
        endpoints_hit.append((req.get_method(), req.full_url))
        if req.full_url.endswith('/api/v1/cards/import.json'):
            raise _http_error(req.full_url, fallback_status, 'Unavailable')
        if req.get_method() == 'POST' and json.loads(req.data.decode('utf-8')).get('card_uuid') == 'u1':
            raise _http_error(req.full_url, 409, 'card_uuid already exists')
        return _FakeHTTPResponse(200, {'card': {}})

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', fake_urlopen)

    rc = upload_cards.main([
        '--url', 'https://cards.example.com',
        '--api-key', 'rc_test_key',
        '--mode', 'auto',
        str(file1),
        str(file2),
    ])
    assert rc == 0
    # Bulk import only attempted once, then single mode used for both file1 and file2
    assert endpoints_hit == [
        ('POST', 'https://cards.example.com/api/v1/cards/import.json'),
        ('POST', 'https://cards.example.com/api/v1/cards.json'),
        ('PATCH', 'https://cards.example.com/api/v1/cards/u1.json'),
        ('POST', 'https://cards.example.com/api/v1/cards.json'),
    ]
    out = capsys.readouterr().out
    assert 'Total: added=1 updated=1 skipped=0 failed=0' in out


def test_bulk_mode_and_http_error_handling_never_leak_api_key(tmp_path, monkeypatch, capsys):
    deck = _write_json(tmp_path / 'deck.json', [{'front': 'Q1', 'back': 'A1'}])
    secret = 'rc_super_secret_token_value'

    # Missing credentials fail cleanly
    monkeypatch.delenv('CALMCARDS_URL', raising=False)
    monkeypatch.delenv('CALMCARDS_API_KEY', raising=False)
    assert upload_cards.main([str(deck)]) == 1
    assert upload_cards.main(['--url', 'https://cards.example.com', str(deck)]) == 1
    assert upload_cards.main(['--url', 'ftp://cards.example.com', '--api-key', secret, str(deck)]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err

    # Bulk mode does NOT fall back on 404
    def fake_404(req, timeout=30.0):
        raise _http_error(req.full_url, 404, 'Not Found')

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', fake_404)
    assert upload_cards.main(['--url', 'https://cards.example.com', '--api-key', secret, '--mode', 'bulk', str(deck)]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    assert 'failed=1' in captured.out

    # Auto mode does NOT fall back on 401 and never leaks secret
    def fake_401(req, timeout=30.0):
        raise _http_error(req.full_url, 401, 'Invalid or missing API key')

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', fake_401)
    assert upload_cards.main(['--url', 'https://cards.example.com', '--api-key', secret, '--mode', 'auto', str(deck)]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    assert 'HTTP 401' in captured.err


def test_script_runs_standalone_with_stdlib_only(tmp_path):
    deck = _write_json(tmp_path / 'standalone.json', [{'front': 'Q', 'back': 'A', 'tags': ['ok']}])
    proc = subprocess.run(
        [sys.executable, '-I', str(SCRIPT_PATH), '--dry-run', '--ensure-uuids', str(deck)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'VALID' in proc.stdout
    saved = json.loads(deck.read_text(encoding='utf-8'))
    assert uuid.UUID(saved[0]['card_uuid']).version == 4


def test_end_to_end_against_flask_api(tmp_path, monkeypatch, client, test_user, db_session):
    _, api_key = create_api_key(test_user, 'SkillE2E')
    db_session.commit()

    def flask_urlopen(req, timeout=30.0):
        parsed = urlparse(req.full_url)
        resp = client.open(
            parsed.path,
            method=req.get_method(),
            data=req.data,
            headers=dict(req.header_items()),
        )
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                req.full_url,
                resp.status_code,
                'Flask error',
                hdrs={},
                fp=io.BytesIO(resp.data),
            )
        return _FakeHTTPResponse(resp.status_code, resp.get_json() or {})

    monkeypatch.setattr(upload_cards.urllib.request, 'urlopen', flask_urlopen)

    deck = _write_json(
        tmp_path / 'e2e.json',
        {
            'cards': [
                {'card_uuid': 'e2e-uuid-1', 'front': 'E2E Q1', 'back': 'E2E A1', 'tags': ['sre']},
                {'front': 'E2E Q2', 'back': 'E2E A2', 'category': 'System-Design'},
            ],
        },
    )

    assert upload_cards.main(['--url', 'https://cards.test', '--api-key', api_key, '--mode', 'auto', str(deck)]) == 0
    assert Card.query.filter_by(user_id=test_user.id).count() == 2

    # Second run via bulk auto updates e2e-uuid-1 and skips duplicate E2E Q2
    _write_json(
        deck,
        {
            'cards': [
                {'card_uuid': 'e2e-uuid-1', 'front': 'E2E Q1 edited', 'back': 'E2E A1 edited', 'tags': ['updated']},
                {'front': 'E2E Q2', 'back': 'Should skip'},
            ],
        },
    )
    assert upload_cards.main(['--url', 'https://cards.test', '--api-key', api_key, '--mode', 'auto', str(deck)]) == 0
    c1 = Card.query.filter_by(user_id=test_user.id, card_uuid='e2e-uuid-1').first()
    assert c1.front == 'E2E Q1 edited'
    assert [t.name for t in c1.tags] == ['updated']

    # Single mode updates existing card via 409 -> PATCH
    single_deck = _write_json(
        tmp_path / 'single_e2e.json',
        [{'card_uuid': 'e2e-uuid-1', 'front': 'Single patched', 'back': 'Patched back'}],
    )
    assert upload_cards.main(['--url', 'https://cards.test', '--api-key', api_key, '--mode', 'single', str(single_deck)]) == 0
    db_session.expire_all()
    c1 = Card.query.filter_by(user_id=test_user.id, card_uuid='e2e-uuid-1').first()
    assert c1.front == 'Single patched'
    assert [t.name for t in c1.tags] == ['updated']
