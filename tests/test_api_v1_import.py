"""Tests for the bulk JSON import endpoint POST /api/v1/cards/import.json."""
from datetime import UTC, datetime, timedelta

from werkzeug.security import generate_password_hash

from src.api_keys import create_api_key
from src.extensions import limiter
from src.models import Card, Tag, User


def _issue_headers(user, db_session, name='BulkTest'):
    _, key = create_api_key(user, name)
    db_session.commit()
    return {'Authorization': f'Bearer {key}'}


def test_import_requires_api_key(client, logged_in_client):
    payload = [{'front': 'Q', 'back': 'A'}]

    resp_anon = client.post('/api/v1/cards/import.json', json=payload)
    assert resp_anon.status_code == 401
    assert resp_anon.get_json() == {'error': 'Invalid or missing API key'}

    resp_bad = client.post(
        '/api/v1/cards/import.json',
        json=payload,
        headers={'Authorization': 'Bearer rc_invalid_key'},
    )
    assert resp_bad.status_code == 401

    resp_session = logged_in_client.post('/api/v1/cards/import.json', json=payload)
    assert resp_session.status_code == 401


def test_import_accepts_list_and_cards_object_shapes(client, test_user, db_session):
    headers = _issue_headers(test_user, db_session)

    resp_list = client.post(
        '/api/v1/cards/import.json',
        json=[
            {'front': 'List Q1', 'back': 'List A1'},
            {'card_uuid': 'explicit-uuid-1', 'front': 'List Q2', 'back': 'List A2', 'tags': ['One']},
        ],
        headers=headers,
    )
    assert resp_list.status_code == 200
    assert resp_list.get_json() == {'added': 2, 'updated': 0, 'skipped': 0, 'total': 2}

    resp_obj = client.post(
        '/api/v1/cards/import.json',
        json={
            'cards': [
                {'front': 'Obj Q1', 'back': 'Obj A1', 'card_uuid': ''},
            ],
        },
        headers=headers,
    )
    assert resp_obj.status_code == 200
    assert resp_obj.get_json() == {'added': 1, 'updated': 0, 'skipped': 0, 'total': 1}

    cards = Card.query.filter_by(user_id=test_user.id).all()
    assert len(cards) == 3
    for card in cards:
        assert card.card_uuid
        assert len(card.card_uuid) <= 36

    q1 = Card.query.filter_by(user_id=test_user.id, front='Obj Q1').first()
    assert len(q1.card_uuid) == 36


def test_import_add_update_skip_and_preserve_fsrs_state(client, test_user, db_session):
    headers = _issue_headers(test_user, db_session)
    reviewed_at = datetime.now(UTC) - timedelta(days=2)
    next_due = datetime.now(UTC) + timedelta(days=5)

    tracked = Card(
        user_id=test_user.id,
        card_uuid='fsrs-card-1',
        front='Old Question',
        back='Old Answer',
        phase='review',
        step=None,
        stability=14.2,
        difficulty=3.8,
        times_reviewed=7,
        last_rating='Good',
        last_reviewed=reviewed_at,
        next_due=next_due,
    )
    existing_dup = Card(
        user_id=test_user.id,
        front='  Existing Front  ',
        back='Keep this back',
    )
    db_session.add_all([tracked, existing_dup])
    db_session.commit()
    tracked_id = tracked.id

    response = client.post(
        '/api/v1/cards/import.json',
        json={
            'cards': [
                {
                    'card_uuid': '  fsrs-card-1  ',
                    'front': 'Updated Question',
                    'back': 'Updated Answer',
                },
                {
                    'front': 'existing front',
                    'back': 'Should not overwrite',
                },
                {
                    'front': 'Brand New Question',
                    'back': 'Brand New Answer',
                    'tags': ['sre', 'Linux'],
                },
            ],
        },
        headers=headers,
    )

    assert response.status_code == 200
    assert response.get_json() == {'added': 1, 'updated': 1, 'skipped': 1, 'total': 3}

    db_session.expire_all()
    updated = db_session.get(Card, tracked_id)
    assert updated.front == 'Updated Question'
    assert updated.back == 'Updated Answer'
    assert updated.phase == 'review'
    assert updated.step is None
    assert updated.stability == 14.2
    assert updated.difficulty == 3.8
    assert updated.times_reviewed == 7
    assert updated.last_rating == 'Good'
    assert updated.last_reviewed == reviewed_at.replace(tzinfo=None)
    assert updated.next_due == next_due.replace(tzinfo=None)

    unchanged = Card.query.filter_by(id=existing_dup.id).first()
    assert unchanged.back == 'Keep this back'

    added = Card.query.filter_by(user_id=test_user.id, front='Brand New Question').first()
    assert added is not None
    assert sorted(t.name for t in added.tags) == ['linux', 'sre']


def test_import_tags_update_clear_preserve_and_category(client, test_user, db_session):
    headers = _issue_headers(test_user, db_session)
    keep_tag = Tag(name='keep-me', user_id=test_user.id)
    orphan_tag = Tag(name='soon-orphan', user_id=test_user.id)
    shared_tag = Tag(name='shared', user_id=test_user.id)
    db_session.add_all([keep_tag, orphan_tag, shared_tag])
    db_session.flush()

    card_preserve = Card(user_id=test_user.id, card_uuid='u-preserve', front='Q1', back='A1')
    card_preserve.tags = [keep_tag, shared_tag]

    card_clear = Card(user_id=test_user.id, card_uuid='u-clear', front='Q2', back='A2')
    card_clear.tags = [orphan_tag, shared_tag]

    card_cat = Card(user_id=test_user.id, card_uuid='u-cat', front='Q3', back='A3')
    card_cat.tags = [keep_tag]

    db_session.add_all([card_preserve, card_clear, card_cat])
    db_session.commit()

    response = client.post(
        '/api/v1/cards/import.json',
        json=[
            {
                'card_uuid': 'u-preserve',
                'front': 'Q1 updated',
                'back': 'A1 updated',
            },
            {
                'card_uuid': 'u-clear',
                'front': 'Q2 updated',
                'back': 'A2 updated',
                'tags': [],
            },
            {
                'card_uuid': 'u-cat',
                'front': 'Q3 updated',
                'back': 'A3 updated',
                'tags': ['  SRE ', '', 'sre'],
                'category': ' System-Design ',
            },
            {
                'front': 'Q4 new',
                'back': 'A4 new',
                'tags': ['api'],
                'category': 'API',
            },
        ],
        headers=headers,
    )

    assert response.status_code == 200
    assert response.get_json() == {'added': 1, 'updated': 3, 'skipped': 0, 'total': 4}

    db_session.expire_all()
    assert sorted(t.name for t in Card.query.filter_by(card_uuid='u-preserve').first().tags) == ['keep-me', 'shared']
    assert Card.query.filter_by(card_uuid='u-clear').first().tags == []
    assert sorted(t.name for t in Card.query.filter_by(card_uuid='u-cat').first().tags) == ['sre', 'system-design']
    assert [t.name for t in Card.query.filter_by(front='Q4 new').first().tags] == ['api']

    # Orphan tag removed, shared/used tags kept
    assert Tag.query.filter_by(user_id=test_user.id, name='soon-orphan').first() is None
    assert Tag.query.filter_by(user_id=test_user.id, name='shared').first() is not None


def test_import_sanitizes_html_and_deduplicates_within_batch(client, test_user, db_session):
    headers = _issue_headers(test_user, db_session)

    response = client.post(
        '/api/v1/cards/import.json',
        json=[
            {
                'front': '  Press <kbd>a</kbd> <iframe src="x"></iframe>  ',
                'back': '<strong>Append</strong> after cursor',
            },
            {
                'card_uuid': 'different-uuid',
                'front': 'PRESS <kbd>a</kbd>',
                'back': 'Duplicate front in same batch',
            },
        ],
        headers=headers,
    )

    assert response.status_code == 200
    assert response.get_json() == {'added': 1, 'updated': 0, 'skipped': 1, 'total': 2}

    cards = Card.query.filter_by(user_id=test_user.id).all()
    assert len(cards) == 1
    assert cards[0].front == 'Press <kbd>a</kbd>'
    assert cards[0].back == '<strong>Append</strong> after cursor'


def test_import_atomic_validation_errors_make_no_partial_commits(client, test_user, db_session):
    headers = _issue_headers(test_user, db_session)

    # Invalid JSON syntax
    resp = client.post(
        '/api/v1/cards/import.json',
        data='{not json',
        content_type='application/json',
        headers=headers,
    )
    assert resp.status_code == 400
    assert 'error' in resp.get_json()

    invalid_payloads = [
        'not-a-list-or-object',
        {},
        {'cards': 'not-a-list'},
        [],
        {'cards': []},
        [{'front': 'Valid first card', 'back': 'Should rollback'}, 'not-a-dict'],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': '   ', 'back': 'Answer'}],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': 'Question', 'back': None}],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': '<iframe></iframe>', 'back': 'Answer'}],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': '<iframe></iframe> <iframe></iframe>', 'back': 'Answer'}],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': 'Q', 'back': 'A', 'card_uuid': 123}],
        [{'front': 'Valid first card', 'back': 'Should rollback'}, {'front': 'Q', 'back': 'A', 'card_uuid': 'x' * 37}],
        [
            {'front': 'Valid first card', 'back': 'Should rollback', 'card_uuid': 'dup-id'},
            {'front': 'Second card', 'back': 'A2', 'card_uuid': ' dup-id '},
        ],
        [{'front': 'Valid first card', 'back': 'Should rollback', 'tags': 'not-a-list'}],
        [{'front': 'Valid first card', 'back': 'Should rollback', 'tags': ['ok', 42]}],
        [{'front': 'Valid first card', 'back': 'Should rollback', 'category': ['not-a-str']}],
    ]

    for payload in invalid_payloads:
        resp = client.post('/api/v1/cards/import.json', json=payload, headers=headers)
        assert resp.status_code == 400, f'Expected 400 for payload: {payload!r}'
        assert 'error' in resp.get_json()
        assert Card.query.filter_by(user_id=test_user.id).count() == 0

    # 36-char boundary succeeds
    exact_36 = '12345678-1234-1234-1234-123456789012'
    ok_resp = client.post(
        '/api/v1/cards/import.json',
        json=[{'card_uuid': exact_36, 'front': 'Boundary', 'back': 'Valid'}],
        headers=headers,
    )
    assert ok_resp.status_code == 200
    assert Card.query.filter_by(user_id=test_user.id, card_uuid=exact_36).count() == 1


def test_import_is_strictly_scoped_to_authenticated_user(client, test_user, db_session):
    other = User(username='other_importer', password_hash=generate_password_hash('pw'))
    db_session.add(other)
    db_session.flush()

    other_tag = Tag(name='other-orphan-check', user_id=other.id)
    other_card = Card(
        user_id=other.id,
        card_uuid='shared-uuid',
        front='Other Front',
        back='Other Back',
    )
    other_card.tags = [other_tag]
    db_session.add_all([other_tag, other_card])
    db_session.commit()

    user_headers = _issue_headers(test_user, db_session)
    resp = client.post(
        '/api/v1/cards/import.json',
        json=[
            {'card_uuid': 'shared-uuid', 'front': 'Other Front', 'back': 'My Own Back'},
        ],
        headers=user_headers,
    )

    assert resp.status_code == 200
    assert resp.get_json() == {'added': 1, 'updated': 0, 'skipped': 0, 'total': 1}

    mine = Card.query.filter_by(user_id=test_user.id, card_uuid='shared-uuid').first()
    theirs = Card.query.filter_by(user_id=other.id, card_uuid='shared-uuid').first()
    assert mine is not None and mine.back == 'My Own Back'
    assert theirs is not None and theirs.back == 'Other Back'
    assert Tag.query.filter_by(user_id=other.id, name='other-orphan-check').first() is not None


def test_import_rate_limit_enforced_when_enabled(client, test_user, db_session, rate_limits_disabled):
    headers = _issue_headers(test_user, db_session)
    limiter.reset()
    limiter.enabled = True
    try:
        for i in range(60):
            resp = client.post(
                '/api/v1/cards/import.json',
                json=[{'front': f'Rate Q {i}', 'back': 'A'}],
                headers=headers,
            )
            assert resp.status_code == 200

        blocked = client.post(
            '/api/v1/cards/import.json',
            json=[{'front': 'Rate Q 60', 'back': 'A'}],
            headers=headers,
        )
        assert blocked.status_code == 429
    finally:
        limiter.enabled = False
        limiter.reset()
