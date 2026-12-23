"""Public versioned REST API — API-key (Bearer) authenticated, under ``/api/v1``.

This is the documented, MCP-wrapped external API (see ``docs/resources/api.md``). Cards
are addressed by stable ``card_uuid`` and serialized as minimal JSON (no preprocessed
markdown). It is a separate, deliberately stable contract from the integer-id ``cli`` API.
"""
import json
import uuid
from datetime import UTC, datetime
from functools import wraps

from flask import Blueprint, Response, current_app, g, jsonify, request
from fsrs import Rating
from sqlalchemy.exc import IntegrityError

from src.api_keys import find_user_for_api_key
from src.card_import import (
    CardImportError,
    get_or_create_tags,
    import_card_specs,
    parse_bulk_import_cards,
    sweep_orphan_tags,
)
from src.content.plain_text import hosted_image_hashes, markdown_to_plain_text, needs_browser
from src.extensions import db, limiter
from src.media import HASH_RE, InvalidImage, media_path
from src.models import Card, Media
from src.routes.api._shared import (
    RATING_RANK,
    apply_card_filters,
    non_orphan_tags,
    request_api_key,
)
from src.routes.card import delete_cards_for_user
from src.routes.media import media_json, save_image, send_media
from src.sanitize import sanitize_card_content
from src.scheduling.due import select_due_cards
from src.scheduling.review import apply_rating

REVIEW_DUE_DEFAULT_LIMIT = 20
REVIEW_DUE_MAX_LIMIT = 200

api_v1_bp = Blueprint('api_v1', __name__, url_prefix='/api/v1')


def _error(message, status):
    return jsonify({'error': message}), status


def api_key_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = find_user_for_api_key(request_api_key())
        if not user:
            return _error('Invalid or missing API key', 401)
        db.session.commit()
        g.api_user = user
        return view(*args, **kwargs)
    return wrapped


def _parse_tag_names(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError('tags must be an array of strings')
    return [str(t).strip().lower() for t in value if str(t).strip()]


def _isoformat(value):
    if not value:
        return None
    if value.tzinfo:
        return value.isoformat()
    return value.replace(tzinfo=UTC).isoformat()


def _serialize_card(card):
    return {
        'card_uuid': card.card_uuid,
        'front': card.front,
        'back': card.back,
        'tags': sorted(t.name for t in card.tags),
        'flagged': card.flagged,
        'created_at': _isoformat(card.created_at),
        'updated_at': _isoformat(card.updated_at),
        'last_reviewed_at': _isoformat(card.last_reviewed),
        'next_due_at': _isoformat(card.next_due),
        'last_rating': card.last_rating,
        'difficulty': card.difficulty,
    }


def _get_card_or_404(card_uuid):
    card = Card.query.filter_by(user_id=g.api_user.id, card_uuid=card_uuid).first()
    if not card:
        return None, _error('Card not found', 404)
    return card, None


def _apply_card_sort(query):
    sort_by = request.args.get('sort_by', 'created_at')
    sort_order = request.args.get('sort_order', 'desc')
    ascending = sort_order == 'asc'

    if sort_by == 'card_uuid':
        column = Card.card_uuid.asc() if ascending else Card.card_uuid.desc()
        return query.order_by(column)
    if sort_by == 'updated_at':
        column = Card.updated_at.asc() if ascending else Card.updated_at.desc()
        return query.order_by(column)
    if sort_by == 'next_due':
        return query.order_by(
            Card.next_due.is_(None),
            Card.next_due.asc() if ascending else Card.next_due.desc(),
        )
    if sort_by == 'last_reviewed':
        return query.order_by(
            Card.last_reviewed.is_(None),
            Card.last_reviewed.asc() if ascending else Card.last_reviewed.desc(),
        )
    if sort_by == 'last_rating':
        return query.order_by(RATING_RANK.asc() if ascending else RATING_RANK.desc())
    if sort_by == 'difficulty':
        return query.order_by(Card.difficulty.asc().nullslast() if ascending else Card.difficulty.desc().nullsfirst())

    column = Card.created_at.asc() if ascending else Card.created_at.desc()
    return query.order_by(column)


@api_v1_bp.route('/cards.json', methods=['GET'])
@api_key_required
def list_cards():
    """List the authenticated user's cards."""
    query = Card.query.filter_by(user_id=g.api_user.id)
    query = apply_card_filters(query)
    total = query.count()
    query = _apply_card_sort(query)

    page = max(request.args.get('page', 1, type=int), 1)
    per_page = min(max(request.args.get('per_page', 50, type=int), 1), 200)
    cards = query.offset((page - 1) * per_page).limit(per_page).all()

    return jsonify({
        'cards': [_serialize_card(card) for card in cards],
        'total': total,
        'page': page,
        'per_page': per_page,
        'has_more': page * per_page < total,
    })


@api_v1_bp.route('/cards.json', methods=['POST'])
@api_key_required
def create_card():
    """Create a card from a JSON payload."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error('Request body must be a JSON object', 400)

    front = sanitize_card_content(str(data.get('front', '')).strip())
    back = sanitize_card_content(str(data.get('back', '')).strip())
    if not front or not back:
        return _error('front and back are required', 400)

    card_uuid = str(data.get('card_uuid') or uuid.uuid4()).strip()
    if len(card_uuid) > 36:
        return _error('card_uuid must be at most 36 characters', 400)

    try:
        tag_names = _parse_tag_names(data.get('tags'))
    except ValueError as exc:
        return _error(str(exc), 400)

    card = Card(front=front, back=back, user_id=g.api_user.id, card_uuid=card_uuid)
    if tag_names:
        card.tags = get_or_create_tags(g.api_user.id, tag_names)

    db.session.add(card)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _error('card_uuid already exists', 409)

    return jsonify({'card': _serialize_card(card)}), 201


@api_v1_bp.route('/cards/import.json', methods=['POST'])
@limiter.limit('60 per minute')
@api_key_required
def import_cards_json():
    """Bulk-import cards from JSON with atomic validation and UUID upsert."""
    data = request.get_json(silent=True)
    try:
        specs = parse_bulk_import_cards(data)
    except CardImportError as exc:
        return _error(str(exc), 400)

    summary = import_card_specs(g.api_user.id, specs)
    db.session.commit()
    return jsonify(summary.to_dict()), 200


@api_v1_bp.route('/cards/<card_uuid>.json', methods=['GET'])
@api_key_required
def get_card_json(card_uuid):
    """Return a card as JSON."""
    card, error = _get_card_or_404(card_uuid)
    if error:
        return error
    return jsonify({'card': _serialize_card(card)})


@api_v1_bp.route('/cards/<card_uuid>.json', methods=['PATCH'])
@api_key_required
def update_card_json(card_uuid):
    """Update a card from a JSON payload."""
    card, error = _get_card_or_404(card_uuid)
    if error:
        return error

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error('Request body must be a JSON object', 400)

    front = card.front
    back = card.back
    if 'front' in data:
        front = sanitize_card_content(str(data.get('front') or '').strip())
    if 'back' in data:
        back = sanitize_card_content(str(data.get('back') or '').strip())
    if not front or not back:
        return _error('front and back cannot be empty', 400)

    tag_names = None
    if 'tags' in data:
        try:
            tag_names = _parse_tag_names(data.get('tags'))
        except ValueError as exc:
            return _error(str(exc), 400)

    card.front = front
    card.back = back
    if 'flagged' in data:
        card.flagged = bool(data.get('flagged'))
    if 'tags' in data:
        card.tags = get_or_create_tags(g.api_user.id, tag_names) if tag_names else []

    sweep_orphan_tags(g.api_user.id)
    db.session.commit()
    return jsonify({'card': _serialize_card(card)})


@api_v1_bp.route('/cards/<card_uuid>.json', methods=['DELETE'])
@api_key_required
def delete_card_json(card_uuid):
    """Delete a card."""
    card, error = _get_card_or_404(card_uuid)
    if error:
        return error

    deleted_count = delete_cards_for_user(g.api_user.id, [card])
    db.session.commit()
    return jsonify({'success': True, 'count': deleted_count})


@api_v1_bp.route('/cards/<card_uuid>.md', methods=['GET'])
@api_key_required
def get_card_markdown(card_uuid):
    """Return a card as a markdown document."""
    card, error = _get_card_or_404(card_uuid)
    if error:
        return error

    metadata = {
        'card_uuid': card.card_uuid,
        'tags': sorted(t.name for t in card.tags),
        'flagged': card.flagged,
    }
    body = (
        "---\n"
        f"{json.dumps(metadata, indent=2)}\n"
        "---\n\n"
        "# Front\n\n"
        f"{card.front}\n\n"
        "# Back\n\n"
        f"{card.back}\n"
    )
    return Response(body, mimetype='text/markdown')


@api_v1_bp.route('/tags.json', methods=['GET'])
@api_key_required
def list_tags():
    """Return the authenticated user's non-orphan tags."""
    return jsonify({'tags': [tag.name for tag in non_orphan_tags(g.api_user.id)]})


def _as_aware(value):
    if value is None or value.tzinfo:
        return value
    return value.replace(tzinfo=UTC)


def _owned_media(user_id, cards):
    """Map hash -> Media for every hosted image the given cards reference."""
    hashes = {h for card in cards for side in (card.front, card.back) for h in hosted_image_hashes(side)}
    if not hashes:
        return {}
    rows = Media.query.filter(Media.user_id == user_id, Media.hash.in_(hashes)).all()
    return {m.hash: m for m in rows}


def _card_needs_browser(card):
    return needs_browser(card.front) or needs_browser(card.back)


def _serialize_review_card(card, media=None):
    """Card JSON for device clients.

    ``images`` lists the hosted /media/ images the client should draw (above
    the text, in order). Their dimensions are those of the device variant
    served by ``GET /api/v1/media/<hash>?variant=device``. Those images are
    left out of ``front_text``/``back_text``; other images stay ``[image]``.
    ``needs_browser`` marks cards whose plain text loses too much (chord
    diagrams, maths, raw HTML) so the client can point to the web app.
    """
    if media is None:
        media = _owned_media(card.user_id, [card])
    images = []
    text = {}
    for side in ('front', 'back'):
        markdown = getattr(card, side)
        hosted = [h for h in hosted_image_hashes(markdown) if h in media]
        images.extend(
            {'side': side, 'hash': h, 'width': media[h].device_width, 'height': media[h].device_height}
            for h in hosted
        )
        text[side] = markdown_to_plain_text(markdown, hosted=frozenset(hosted))
    return {
        'card_uuid': card.card_uuid,
        'front': card.front,
        'back': card.back,
        'front_text': text['front'],
        'back_text': text['back'],
        'images': images,
        'needs_browser': _card_needs_browser(card),
        'tags': sorted(t.name for t in card.tags),
        'flagged': card.flagged,
        'next_due_at': _isoformat(card.next_due),
        'last_rating': card.last_rating,
    }


@api_v1_bp.route('/review/due.json', methods=['GET'])
@api_key_required
def list_due_cards():
    """Cards to review now: overdue first (oldest due first), then new cards.

    Query params: ``limit`` (default 20, max 200), ``tags`` (comma-separated),
    ``include_new`` (default true), ``skip_browser`` (default false: leave out
    cards that need a browser; ``skipped_total`` counts them).
    """
    limit = min(max(request.args.get('limit', REVIEW_DUE_DEFAULT_LIMIT, type=int), 1), REVIEW_DUE_MAX_LIMIT)
    include_new = request.args.get('include_new', '1').lower() not in ('0', 'false', 'no')
    skip_browser = request.args.get('skip_browser', '0').lower() in ('1', 'true', 'yes')
    tag_names = [t.strip().lower() for t in request.args.get('tags', '').split(',') if t.strip()]

    selection = select_due_cards(
        g.api_user.id,
        limit=limit,
        tag_names=tag_names,
        include_new=include_new,
        skip=_card_needs_browser if skip_browser else None,
    )

    media = _owned_media(g.api_user.id, selection.cards)
    return jsonify({
        'cards': [_serialize_review_card(card, media) for card in selection.cards],
        'due_total': selection.due_total,
        'new_total': selection.new_total,
        'skipped_total': selection.skipped_total,
    })


@api_v1_bp.route('/media', methods=['POST'])
@limiter.limit('60 per minute')
@api_key_required
def upload_media():
    """Upload an image (multipart field ``file``) for use in cards.

    Returns ``markdown`` (``![](/media/<hash>)``) to paste into a card's front
    or back. The image is re-encoded without metadata and deduplicated by
    content hash, so uploading the same file twice returns the same hash.
    """
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return _error('No file uploaded (send multipart/form-data with a "file" field)', 400)

    max_bytes = current_app.config['MEDIA_MAX_BYTES']
    data = upload.stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        return _error(f'Image is larger than {max_bytes // (1024 * 1024)} MB', 413)

    try:
        media = save_image(g.api_user.id, data)
    except InvalidImage as exc:
        return _error(str(exc), 415)
    return jsonify(media_json(media)), 201


@api_v1_bp.route('/media/<sha>', methods=['GET'])
@api_key_required
def get_media(sha):
    """Download one of the user's hosted images.

    ``?variant=device`` returns the ≤640x480 PNG/JPEG made for handheld
    clients (LÖVE can't decode WebP or animated GIF); without it, the
    sanitised original. Other users' images are 404.
    """
    media = Media.query.filter_by(user_id=g.api_user.id, hash=sha).first() if HASH_RE.match(sha) else None
    variant = 'device' if request.args.get('variant') == 'device' else None
    if media is None or not media_path(sha, variant).is_file():
        return _error('Image not found', 404)
    return send_media(media, variant)


@api_v1_bp.route('/review/<card_uuid>.json', methods=['POST'])
@api_key_required
def review_card(card_uuid):
    """Rate a card (``Again``/``Hard``/``Good``/``Easy``) and reschedule it with FSRS.

    Body: ``{"rating": "Good", "reviewed_at": "<ISO 8601>"}``. ``reviewed_at`` is
    optional and lets offline clients replay queued reviews; it is clamped to now
    if it lies in the future, and rejected with 409 if it predates the card's
    latest review (the card was reviewed elsewhere since).
    """
    card, error = _get_card_or_404(card_uuid)
    if error:
        return error

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error('Request body must be a JSON object', 400)

    rating_name = str(data.get('rating', '')).strip().capitalize()
    if rating_name not in ('Again', 'Hard', 'Good', 'Easy'):
        return _error('rating must be one of Again, Hard, Good, Easy', 400)
    rating = Rating[rating_name]

    now = datetime.now(UTC)
    reviewed_at = now
    if data.get('reviewed_at'):
        try:
            reviewed_at = _as_aware(datetime.fromisoformat(str(data['reviewed_at']).replace('Z', '+00:00')))
        except ValueError:
            return _error('reviewed_at must be an ISO 8601 timestamp', 400)
        reviewed_at = min(reviewed_at.astimezone(UTC), now)
        last_reviewed = _as_aware(card.last_reviewed)
        if last_reviewed and reviewed_at == last_reviewed and card.last_rating == rating_name:
            return jsonify({'card': _serialize_review_card(card)})
        if last_reviewed and reviewed_at <= last_reviewed:
            return _error('Card was reviewed more recently than reviewed_at', 409)

    apply_rating(card, g.api_user.id, rating, reviewed_at=reviewed_at)
    db.session.commit()
    return jsonify({'card': _serialize_card(card)})
