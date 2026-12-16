"""Shared validation and upsert helpers for importing cards from JSON."""
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func

from src.extensions import db
from src.models import Card, Tag
from src.sanitize import sanitize_card_content

MAX_CARD_UUID_LENGTH = 36


class CardImportError(ValueError):
    """Raised when a bulk card import payload fails validation."""


@dataclass(frozen=True)
class ImportCardSpec:
    """Normalized input for a single imported card."""

    front: str
    back: str
    card_uuid: str | None
    tags: list[str]
    tags_provided: bool


@dataclass(frozen=True)
class ImportSummary:
    """Counts produced by a bulk card import operation."""

    added: int
    updated: int
    skipped: int

    @property
    def total(self) -> int:
        """Total number of cards processed in the import."""
        return self.added + self.updated + self.skipped

    def to_dict(self) -> dict[str, int]:
        """Serialize summary counts for JSON responses."""
        return {
            'added': self.added,
            'updated': self.updated,
            'skipped': self.skipped,
            'total': self.total,
        }


def get_or_create_tags(user_id, tag_names):
    """Get or create Tag objects for the given tag names. Returns a list of Tag instances."""
    if not tag_names:
        return []

    unique_names = list(dict.fromkeys(tag_names))
    existing_tags = Tag.query.filter(
        Tag.user_id == user_id,
        Tag.name.in_(unique_names),
    ).all()

    tags_by_name = {tag.name: tag for tag in existing_tags}

    tags = []
    new_tags = []

    for name in unique_names:
        if name in tags_by_name:
            tags.append(tags_by_name[name])
        else:
            new_tag = Tag(name=name, user_id=user_id)
            tags_by_name[name] = new_tag
            new_tags.append(new_tag)
            tags.append(new_tag)

    if new_tags:
        db.session.add_all(new_tags)
        db.session.flush()

    return tags


def sweep_orphan_tags(user_id):
    """Delete Tag rows for this user that no longer have any linked cards.

    Call after card delete or after reassigning card.tags on an existing card.
    """
    db.session.execute(
        delete(Tag).where(
            Tag.user_id == user_id,
            ~Tag.cards.any(),
        )
    )


def normalize_card_tags(card_data: dict, *, strict: bool = False) -> tuple[list[str], bool]:
    """Extract normalized tag names from ``tags`` and ``category`` fields.

    When ``strict`` is True, validates types strictly and marks ``tags_provided``
    whenever either ``tags`` or ``category`` is present in ``card_data`` (so
    explicit ``"tags": []`` clears existing tags on update).
    """
    tag_names: list[str] = []

    if strict:
        tags_provided = 'tags' in card_data or 'category' in card_data
        raw_tags = card_data.get('tags')
        if raw_tags is not None:
            if not isinstance(raw_tags, list):
                raise CardImportError('tags must be an array of strings')
            for tag in raw_tags:
                if not isinstance(tag, str):
                    raise CardImportError('tags must be an array of strings')
                cleaned = tag.strip().lower()
                if cleaned and cleaned not in tag_names:
                    tag_names.append(cleaned)

        raw_category = card_data.get('category')
        if raw_category is not None:
            if not isinstance(raw_category, str):
                raise CardImportError('category must be a string')
            cat = raw_category.strip().lower()
            if cat and cat not in tag_names:
                tag_names.append(cat)

        return tag_names, tags_provided

    if 'tags' in card_data and isinstance(card_data['tags'], list):
        for tag in card_data['tags']:
            cleaned = str(tag).strip().lower()
            if cleaned and cleaned not in tag_names:
                tag_names.append(cleaned)
    if 'category' in card_data and card_data['category']:
        cat = str(card_data['category']).strip().lower()
        if cat and cat not in tag_names:
            tag_names.append(cat)
    return tag_names, bool(tag_names)


def parse_bulk_import_cards(data) -> list[ImportCardSpec]:
    """Validate and normalize an entire bulk import JSON payload atomically."""
    if isinstance(data, list):
        cards_data = data
    elif isinstance(data, dict) and isinstance(data.get('cards'), list):
        cards_data = data['cards']
    else:
        raise CardImportError('Request body must be a JSON array or an object with a "cards" array')

    if not cards_data:
        raise CardImportError('cards must be a non-empty array')

    specs: list[ImportCardSpec] = []
    seen_uuids: set[str] = set()

    for idx, card_data in enumerate(cards_data):
        if not isinstance(card_data, dict):
            raise CardImportError(f'Card at index {idx} must be a JSON object')

        raw_front = card_data.get('front')
        raw_back = card_data.get('back')
        front = sanitize_card_content('' if raw_front is None else str(raw_front).strip()).strip()
        back = sanitize_card_content('' if raw_back is None else str(raw_back).strip()).strip()
        if not front or not back:
            raise CardImportError(f'Card at index {idx} must have non-empty front and back')

        raw_uuid = card_data.get('card_uuid')
        if raw_uuid is None:
            card_uuid = None
        elif not isinstance(raw_uuid, str):
            raise CardImportError(f'Card at index {idx}: card_uuid must be a string')
        else:
            card_uuid = raw_uuid.strip() or None
            if card_uuid and len(card_uuid) > MAX_CARD_UUID_LENGTH:
                raise CardImportError(
                    f'Card at index {idx}: card_uuid must be at most {MAX_CARD_UUID_LENGTH} characters'
                )

        if card_uuid:
            if card_uuid in seen_uuids:
                raise CardImportError(f'Card at index {idx}: duplicate card_uuid "{card_uuid}" in batch')
            seen_uuids.add(card_uuid)

        try:
            tags, tags_provided = normalize_card_tags(card_data, strict=True)
        except CardImportError as exc:
            raise CardImportError(f'Card at index {idx}: {exc}') from exc

        specs.append(
            ImportCardSpec(
                front=front,
                back=back,
                card_uuid=card_uuid,
                tags=tags,
                tags_provided=tags_provided,
            )
        )

    return specs


def upsert_card_spec(user_id: int, spec: ImportCardSpec, *, seen_added_fronts: set[str] | None = None) -> str:
    """Insert, update, or skip one card spec scoped to ``user_id``.

    Returns ``'added'``, ``'updated'``, or ``'skipped'``.
    """
    if spec.card_uuid:
        existing_card = Card.query.filter_by(user_id=user_id, card_uuid=spec.card_uuid).first()
        if existing_card:
            existing_card.front = spec.front
            existing_card.back = spec.back
            if spec.tags_provided:
                existing_card.tags = get_or_create_tags(user_id, spec.tags) if spec.tags else []
            return 'updated'

    normalized_front = spec.front.strip().lower()
    if seen_added_fronts is not None and normalized_front in seen_added_fronts:
        return 'skipped'

    existing_by_front = (
        Card.query
        .filter_by(user_id=user_id)
        .filter(func.lower(func.trim(Card.front)) == normalized_front)
        .first()
    )
    if existing_by_front:
        return 'skipped'

    new_card = Card(
        front=spec.front,
        back=spec.back,
        user_id=user_id,
        card_uuid=spec.card_uuid or str(uuid.uuid4()),
    )
    if spec.tags:
        new_card.tags = get_or_create_tags(user_id, spec.tags)
    db.session.add(new_card)
    if seen_added_fronts is not None:
        seen_added_fronts.add(normalized_front)
    return 'added'


def import_card_specs(user_id: int, specs: list[ImportCardSpec]) -> ImportSummary:
    """Apply validated card specs for ``user_id`` and sweep orphan tags."""
    added = 0
    updated = 0
    skipped = 0
    seen_added_fronts: set[str] = set()

    for spec in specs:
        outcome = upsert_card_spec(user_id, spec, seen_added_fronts=seen_added_fronts)
        if outcome == 'added':
            added += 1
        elif outcome == 'updated':
            updated += 1
        else:
            skipped += 1

    db.session.flush()
    sweep_orphan_tags(user_id)
    return ImportSummary(added=added, updated=updated, skipped=skipped)
