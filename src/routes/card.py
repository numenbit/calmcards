"""Card management routes."""
import io
import json
from datetime import UTC

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import bindparam, delete, or_, select, text
from sqlalchemy.orm import joinedload, selectinload

from src.card_import import (
    MAX_CARD_UUID_LENGTH,
    ImportCardSpec,
    get_or_create_tags,
    normalize_card_tags,
    sweep_orphan_tags,
    upsert_card_spec,
)
from src.content.markdown import preprocess_markdown
from src.extensions import db
from src.models import Card, Review, ReviewMode, Tag
from src.sanitize import sanitize_card_content

card_bp = Blueprint('card', __name__, url_prefix='/cards')


def _parse_tags_input(tags_string):
    """Parse a comma-separated tags string into a list of stripped, lowered, non-empty tag names."""
    if not tags_string:
        return []
    return [t.strip().lower() for t in tags_string.split(',') if t.strip()]


def delete_cards_for_user(user_id, cards):
    """Delete cards and related session/tag rows in a way that preserves ORM cleanup."""
    card_ids = [card.id for card in cards]
    if not card_ids:
        return 0

    db.session.execute(
        text(
            "DELETE FROM session_card_state WHERE card_id IN :card_ids"
        ).bindparams(bindparam("card_ids", expanding=True)),
        {"card_ids": card_ids},
    )
    db.session.execute(
        delete(ReviewMode).where(
            ReviewMode.review_id.in_(select(Review.id).where(Review.card_id.in_(card_ids)))
        )
    )
    db.session.execute(
        delete(Review).where(Review.card_id.in_(card_ids))
    )

    for card in cards:
        db.session.delete(card)

    sweep_orphan_tags(user_id)
    return len(card_ids)


@card_bp.route('/')
@login_required
def view_cards():
    """View all cards with pagination, sorting, filtering, and tag filtering."""
    view_mode = request.args.get('view', 'deck')
    if view_mode != 'table':
        view_mode = 'deck'
    default_per_page = 15 if view_mode == 'table' else 10
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', default_per_page, type=int)
    sort_by = request.args.get('sort_by', 'id')
    sort_order = request.args.get('sort_order', 'asc')
    status_filter = request.args.get('status', 'all')
    search_query = request.args.get('search', '')
    tags_param = request.args.get('tags', '')

    # Start building the query
    query = Card.query.options(selectinload(Card.tags)).filter_by(user_id=current_user.id)

    # Apply tag filtering
    tag_names = _parse_tags_input(tags_param)
    if tag_names:
        query = query.filter(Card.tags.any(Tag.name.in_(tag_names)))

    # Apply search if provided
    if search_query:
        query = query.filter(or_(
            Card.front.ilike(f'%{search_query}%'),
            Card.back.ilike(f'%{search_query}%')
        ))

    # Apply status filter
    if status_filter != 'all':
        if status_filter == 'no_reviews':
            query = query.filter(Card.last_rating.is_(None))
        else:
            query = query.filter(Card.last_rating == status_filter)

    # Apply sorting
    if sort_by == 'next_due':
        if sort_order == 'asc':
            query = query.order_by(Card.next_due.is_(None), Card.next_due.asc())
        else:
            query = query.order_by(Card.next_due.is_(None).desc(), Card.next_due.desc())
    elif sort_by == 'last_reviewed':
        if sort_order == 'asc':
            query = query.order_by(Card.last_reviewed.is_(None), Card.last_reviewed.asc())
        else:
            query = query.order_by(Card.last_reviewed.is_(None).desc(), Card.last_reviewed.desc())
    else:
        query = query.order_by(Card.id.asc()) if sort_order == 'asc' else query.order_by(Card.id.desc())

    # Eagerly load tags to avoid N+1 query issue when iterating through cards
    query = query.options(selectinload(Card.tags))

    # Paginate the results
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    cards = pagination.items

    card_statuses = []
    for card in cards:
        card_display = {
            'id': card.id,
            'front': preprocess_markdown(card.front),
            'back': preprocess_markdown(card.back),
            'user_id': card.user_id,
            'tags': [t.name for t in card.tags]
        }

        last_rating = card.last_rating
        next_due = card.next_due
        last_reviewed = card.last_reviewed

        if next_due:
            if next_due.tzinfo is None:
                next_due = next_due.replace(tzinfo=UTC)
            due_str = next_due.isoformat()
        else:
            due_str = None

        if last_reviewed:
            if last_reviewed.tzinfo is None:
                last_reviewed = last_reviewed.replace(tzinfo=UTC)
            last_reviewed_str = last_reviewed.isoformat()
        else:
            last_reviewed_str = None

        card_statuses.append({
            'card': card_display,
            'last_rating': last_rating,
            'due_str': due_str,
            'last_reviewed_str': last_reviewed_str
        })

    status_options = ['all', 'no_reviews', 'Again', 'Hard', 'Good', 'Easy']

    total_card_count = Card.query.filter_by(user_id=current_user.id).count()

    # Get all tags for the user (for the filter UI)
    all_tags = Tag.query.filter_by(user_id=current_user.id).order_by(Tag.name).all()

    return render_template(
        'cards.html',
        view_mode=view_mode,
        card_statuses=card_statuses,
        pagination=pagination,
        current_page=page,
        per_page=per_page,
        sort_by=sort_by,
        sort_order=sort_order,
        status_filter=status_filter,
        search_query=search_query,
        status_options=status_options,
        total_card_count=total_card_count,
        all_tags=all_tags,
        active_tags=tag_names,
        tags_param=tags_param
    )


@card_bp.route('/add', methods=['GET', 'POST'])
@login_required
def add_card():
    """Add a new card."""
    if request.method == 'GET':
        card_count = Card.query.filter_by(user_id=current_user.id).count()
        all_tags = Tag.query.filter_by(user_id=current_user.id).order_by(Tag.name).all()
        return render_template('add_card.html', card_count=card_count, all_tags=all_tags)

    # POST
    front = sanitize_card_content(request.form['front'])
    back = sanitize_card_content(request.form['back'])
    tags_input = request.form.get('tags', '')

    card = Card(front=front, back=back, user_id=current_user.id)

    tag_names = _parse_tags_input(tags_input)
    if tag_names:
        card.tags = get_or_create_tags(current_user.id, tag_names)

    db.session.add(card)
    db.session.commit()

    if request.form.get('add_another'):
        return redirect(url_for('card.add_card'))
    return redirect(url_for('card.view_cards'))


@card_bp.route('/upload', methods=['GET', 'POST'])
@login_required
def upload_cards():
    """Upload multiple cards from a JSON file."""
    if request.method == 'GET':
        return render_template('upload_cards.html')

    # POST request - handle file upload
    if 'file' not in request.files:
        flash('No file uploaded', 'error')
        return render_template('upload_cards.html')

    file = request.files['file']
    if file.filename == '':
        flash('No file selected', 'error')
        return render_template('upload_cards.html')

    if not file.filename.lower().endswith('.json'):
        flash('Please upload a JSON file', 'error')
        return render_template('upload_cards.html')

    try:
        data = json.load(file)

        # Handle both formats: array of cards OR object with cards
        cards_data = []
        if isinstance(data, list):
            cards_data = data
        elif isinstance(data, dict) and 'cards' in data:
            cards_data = data.get('cards', [])
        else:
            flash('JSON file must contain either an array of cards or an object with cards', 'error')
            return render_template('upload_cards.html')

        if not cards_data:
            flash('No cards found in the file', 'error')
            return render_template('upload_cards.html')

        # Process cards with UUID-aware logic
        new_cards_added = 0
        cards_updated = 0
        duplicates_skipped = 0
        seen_added_fronts = set()

        for card_data in cards_data:
            if not isinstance(card_data, dict) or 'front' not in card_data or 'back' not in card_data:
                continue

            front = sanitize_card_content(str(card_data['front']).strip())
            back = sanitize_card_content(str(card_data['back']).strip())

            if not front or not back:
                continue

            # Extract card_uuid if present
            card_uuid = card_data.get('card_uuid')
            if card_uuid:
                card_uuid = str(card_uuid).strip() or None
                if card_uuid and len(card_uuid) > MAX_CARD_UUID_LENGTH:
                    flash(f'Error: card_uuid "{card_uuid[:20]}..." is too long (max 36 characters). Upload aborted.', 'error')
                    db.session.rollback()
                    return render_template('upload_cards.html')

            card_tag_names, tags_provided = normalize_card_tags(card_data, strict=False)
            spec = ImportCardSpec(
                front=front,
                back=back,
                card_uuid=card_uuid,
                tags=card_tag_names,
                tags_provided=tags_provided,
            )
            outcome = upsert_card_spec(current_user.id, spec, seen_added_fronts=seen_added_fronts)
            if outcome == 'added':
                new_cards_added += 1
            elif outcome == 'updated':
                cards_updated += 1
            else:
                duplicates_skipped += 1

        db.session.flush()
        sweep_orphan_tags(current_user.id)
        db.session.commit()

        messages = []
        if new_cards_added > 0:
            messages.append(f'{new_cards_added} new cards added')
        if cards_updated > 0:
            messages.append(f'{cards_updated} cards updated')
        if duplicates_skipped > 0:
            messages.append(f'{duplicates_skipped} duplicates skipped')

        if messages:
            flash('. '.join(messages).capitalize() + '.', 'success')
        else:
            flash('No valid cards found in the file.', 'warning')

        return redirect(url_for('card.view_cards'))

    except json.JSONDecodeError as e:
        flash(f'Invalid JSON file format: {str(e)}. Please check your file syntax.', 'error')
        return render_template('upload_cards.html')
    except Exception:
        flash('An error occurred while uploading cards. Please try again.', 'error')
        return render_template('upload_cards.html')


@card_bp.route('/<int:card_id>/delete', methods=['POST'])
@login_required
def delete_card(card_id):
    """Delete a card."""
    card = db.session.get(Card, card_id)

    if not card or card.user_id != current_user.id:
        abort(404)

    try:
        delete_cards_for_user(current_user.id, [card])
        db.session.commit()

        flash('Card deleted successfully.')
    except Exception:
        db.session.rollback()
        flash('Error deleting card. Please try again.', 'error')

    return redirect(url_for('card.view_cards'))


@card_bp.route('/export')
@login_required
def export_cards():
    """Export cards to JSON format, optionally filtered by tags."""
    tags_param = request.args.get('tags', '')
    tag_names = _parse_tags_input(tags_param)

    query = Card.query.filter_by(user_id=current_user.id).options(joinedload(Card.tags))
    if tag_names:
        query = query.filter(Card.tags.any(Tag.name.in_(tag_names)))

    cards = query.all()
    export_data = {
        'cards': [
            {
                'card_uuid': card.card_uuid,
                'front': card.front,
                'back': card.back,
                'tags': [t.name for t in card.tags]
            } for card in cards
        ]
    }

    filename = "cards"
    if tag_names:
        filename = f"cards_{'_'.join(tag_names)}"

    return send_file(
        io.BytesIO(json.dumps(export_data, indent=2).encode('utf-8')),
        mimetype='application/json',
        as_attachment=True,
        download_name=f"{filename}.json"
    )


@card_bp.route('/import', methods=['GET', 'POST'])
@login_required
def import_cards():
    """Import cards from JSON file."""
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file part', 'error')
            return redirect(request.url)
        file = request.files['file']
        if file.filename == '':
            flash('No selected file', 'error')
            return redirect(request.url)
        if file:
            try:
                data = json.load(file)
                cards = data.get('cards', [])

                # If the file has a deck_name, use it as a tag
                import_tag_name = None
                deck_name = data.get('deck_name', data.get('deck', ''))
                custom_tag = request.form.get('import_tag', '').strip().lower()
                if custom_tag:
                    import_tag_name = custom_tag
                elif deck_name:
                    import_tag_name = deck_name.strip().lower()

                if not cards:
                    flash('No cards found in the import file', 'error')
                    return redirect(request.url)

                import_tags = []
                if import_tag_name:
                    import_tags = get_or_create_tags(current_user.id, [import_tag_name])

                for c in cards:
                    card_tag_names = []
                    if 'tags' in c and isinstance(c['tags'], list):
                        card_tag_names = [str(t).strip().lower() for t in c['tags'] if str(t).strip()]

                    card = Card(front=c['front'], back=c['back'], user_id=current_user.id)

                    # Combine import tag with card-level tags
                    all_tag_names = list(set(
                        [t.name for t in import_tags] + card_tag_names
                    ))
                    if all_tag_names:
                        card.tags = get_or_create_tags(current_user.id, all_tag_names)

                    db.session.add(card)

                db.session.commit()
                flash(f'Successfully imported {len(cards)} cards!', 'success')
                return redirect(url_for('card.view_cards'))
            except json.JSONDecodeError:
                flash('Invalid JSON file', 'error')
                return redirect(request.url)
            except KeyError as e:
                flash(f'Missing required field in JSON: {str(e)}', 'error')
                return redirect(request.url)
            except Exception as e:
                flash(f'Error importing cards: {str(e)}', 'error')
                return redirect(request.url)

    return render_template('import_cards.html')
