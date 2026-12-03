"""Website content managed from the dashboard (/dash/website):

* Home page wording (HomePageContent, one row; blank = built-in wording below)
* Reviews typed in by hand (Review) — merged with survey testimonials, see
  app/testimonials.py
* FAQ (FaqItem) — public /faq page and an optional block on the home page

Also serves the public /reviews and /faq pages.
"""
from datetime import datetime

from flask import Blueprint, request, redirect, url_for, flash, abort
from flask_login import login_required
from sqlalchemy import func

from app import db
from app.models import Review, FaqItem, HomePageContent, FeedbackSurvey
from app.helpers import log_audit, render_template, get_business_settings
from app.testimonials import all_public_reviews, rating_summary

website_bp = Blueprint('website', __name__)

REVIEWS_PER_PAGE = 24
FAQ_ON_HOME = 4
REVIEW_SOURCES = ['Google', 'Facebook', 'Etsy', 'Instagram', 'In person', 'Email', 'Other']

# The home page's built-in wording. Used for any field left blank in the dashboard,
# so the page reads exactly as it always has until someone edits it.
HOME_DEFAULTS = {
    'hero_eyebrow': 'Taking new orders',
    'hero_headline': 'Custom 3D printing,',
    'hero_highlight': 'done right.',
    'hero_intro': ("Send us your model — or tell us what you need designed — and we'll quote it, "
                   "print it, and keep you posted every step of the way."),
    'trust_1': 'Quote before we print',
    'trust_2': 'Design help available',
    'trust_3': "Notified when it's done",
    'step_1_title': 'Submit your order',
    'step_1_text': ('Upload your STL file, share a link, or tell us what you need designed. '
                    'Pick your materials and add any special instructions.'),
    'step_2_title': 'We quote it',
    'step_2_text': ('We review your order and send a clear quote covering materials, print time '
                    'and any design work — no surprises.'),
    'step_3_title': 'We print & let you know',
    'step_3_text': ("Once you're happy and the job is underway, opt in to get notified the "
                    "moment it's finished."),
}
_TEXT_LIMITS = {'hero_eyebrow': 120, 'hero_headline': 200, 'hero_highlight': 120, 'hero_intro': 1000,
                'trust_1': 120, 'trust_2': 120, 'trust_3': 120,
                'step_1_title': 120, 'step_1_text': 600, 'step_2_title': 120, 'step_2_text': 600,
                'step_3_title': 120, 'step_3_text': 600}


def get_home_content():
    row = HomePageContent.query.first()
    if row is None:
        row = HomePageContent()
        db.session.add(row)
        db.session.commit()
    return row


def home_text():
    """The home page wording to render: saved text, or the default where blank."""
    row = HomePageContent.query.first()
    text = {}
    for key, default in HOME_DEFAULTS.items():
        value = ((getattr(row, key, None) if row else None) or '').strip()
        text[key] = value or default
    # A custom headline with no highlight means "no highlighted part", not the
    # default "done right." tacked on the end.
    if row and (row.hero_headline or '').strip() and not (row.hero_highlight or '').strip():
        text['hero_highlight'] = ''
    text['show_reviews'] = row.show_reviews if row else True
    text['show_faq'] = row.show_faq if row else True
    return text


def published_faq(limit=None):
    q = FaqItem.query.filter(FaqItem.published.is_(True)).order_by(FaqItem.sort_order.asc(), FaqItem.id.asc())
    return q.limit(limit).all() if limit else q.all()


def has_public_reviews():
    if db.session.query(Review.id).filter(Review.published.is_(True)).first() is not None:
        return True
    return (db.session.query(FeedbackSurvey.id)
            .filter(FeedbackSurvey.featured.is_(True), FeedbackSurvey.testimonial_ok.is_(True),
                    FeedbackSurvey.responded_at.isnot(None), FeedbackSurvey.comments.isnot(None),
                    func.trim(FeedbackSurvey.comments) != '')
            .first() is not None)


def has_public_faq():
    return db.session.query(FaqItem.id).filter(FaqItem.published.is_(True)).first() is not None


@website_bp.app_context_processor
def _website_template_helpers():
    # Callables so the queries only run on templates that use them.
    return {'website_has_reviews': has_public_reviews, 'website_has_faq': has_public_faq}


# --- Public ------------------------------------------------------------------------

@website_bp.route('/reviews')
def public_reviews():
    reviews = all_public_reviews()
    pages = max(1, -(-len(reviews) // REVIEWS_PER_PAGE))
    page = request.args.get('page', 1, type=int) or 1
    if page < 1 or page > pages:
        abort(404)
    start = (page - 1) * REVIEWS_PER_PAGE
    return render_template('public/reviews.html', business=get_business_settings(),
                           reviews=reviews[start:start + REVIEWS_PER_PAGE], total=len(reviews),
                           page=page, pages=pages, rating=rating_summary())


@website_bp.route('/faq')
def public_faq():
    return render_template('public/faq.html', business=get_business_settings(), faqs=published_faq())


# --- Dashboard ---------------------------------------------------------------------

TABS = ('home', 'reviews', 'faq')


def _ordered_reviews():
    # Manually ordered first, then newest first — mirrors the public order.
    return (Review.query.order_by(Review.sort_order.is_(None), Review.sort_order.asc(),
                                  func.coalesce(Review.review_date, func.date(Review.created_at)).desc(),
                                  Review.id.desc()).all())


@website_bp.route('/dash/website/')
@login_required
def index():
    tab = request.args.get('tab', 'home')
    if tab not in TABS:
        tab = 'home'
    reviews = _ordered_reviews()
    faqs = FaqItem.query.order_by(FaqItem.sort_order.asc(), FaqItem.id.asc()).all()
    survey_count = (FeedbackSurvey.query.filter(FeedbackSurvey.featured.is_(True),
                                                FeedbackSurvey.testimonial_ok.is_(True)).count())
    return render_template('website.html', active_tab=tab, home=get_home_content(), defaults=HOME_DEFAULTS,
                           reviews=reviews, faqs=faqs, survey_count=survey_count, sources=REVIEW_SOURCES,
                           manually_ordered=any(r.sort_order is not None for r in reviews),
                           today=datetime.utcnow().date().isoformat())


def _back(tab, anchor=None):
    return redirect(url_for('website.index', tab=tab) + (f'#{anchor}' if anchor else ''))


@website_bp.route('/dash/website/home', methods=['POST'])
@login_required
def save_home():
    row = get_home_content()
    for key, limit in _TEXT_LIMITS.items():
        value = (request.form.get(key) or '').strip()[:limit]
        setattr(row, key, value or None)
    row.show_reviews = request.form.get('show_reviews') == 'on'
    row.show_faq = request.form.get('show_faq') == 'on'
    db.session.commit()
    log_audit('website_home_update', 'website', None)
    flash('Home page saved')
    return _back('home')


# Reviews ---------------------------------------------------------------------------

def _review_from_form(review):
    """Fill `review` from the posted form. Returns an error message or None."""
    name = (request.form.get('author_name') or '').strip()[:120]
    text = (request.form.get('text') or '').strip()[:5000]
    if not name or not text:
        return 'A review needs a name and the review text.'
    rating = request.form.get('rating', type=int)
    if rating is not None and not 1 <= rating <= 5:
        rating = None
    date_raw = (request.form.get('review_date') or '').strip()
    review_date = None
    if date_raw:
        try:
            review_date = datetime.strptime(date_raw, '%Y-%m-%d').date()
        except ValueError:
            return 'The review date should look like 2026-03-14.'
    review.author_name = name
    review.text = text
    review.rating = rating
    review.source = (request.form.get('source') or '').strip()[:60] or None
    review.review_date = review_date
    return None


@website_bp.route('/dash/website/reviews/new', methods=['POST'])
@login_required
def review_new():
    review = Review(published=request.form.get('published') == 'on',
                    featured=request.form.get('featured') == 'on')
    error = _review_from_form(review)
    if error:
        flash(error)
        return _back('reviews')
    db.session.add(review)
    db.session.flush()
    # Keep a manual order intact: new reviews go to the top of it.
    if db.session.query(Review.id).filter(Review.sort_order.isnot(None), Review.id != review.id).first():
        lowest = db.session.query(func.min(Review.sort_order)).scalar() or 0
        review.sort_order = lowest - 1
    db.session.commit()
    log_audit('review_create', 'review', review.id, review.author_name)
    flash('Review added' + ('' if review.published else ' (not published yet)'))
    return _back('reviews', f'review-{review.id}')


@website_bp.route('/dash/website/reviews/<int:review_id>/edit', methods=['POST'])
@login_required
def review_edit(review_id):
    review = Review.query.get_or_404(review_id)
    error = _review_from_form(review)
    if error:
        db.session.rollback()
        flash(error)
        return _back('reviews', f'review-{review_id}')
    db.session.commit()
    log_audit('review_update', 'review', review.id, review.author_name)
    flash('Review saved')
    return _back('reviews', f'review-{review.id}')


@website_bp.route('/dash/website/reviews/<int:review_id>/publish', methods=['POST'])
@login_required
def review_publish(review_id):
    review = Review.query.get_or_404(review_id)
    review.published = not review.published
    db.session.commit()
    log_audit('review_publish' if review.published else 'review_unpublish', 'review', review.id)
    flash('Review published to the website' if review.published else 'Review hidden from the website')
    return _back('reviews', f'review-{review.id}')


@website_bp.route('/dash/website/reviews/<int:review_id>/feature', methods=['POST'])
@login_required
def review_feature(review_id):
    review = Review.query.get_or_404(review_id)
    review.featured = not review.featured
    db.session.commit()
    log_audit('review_feature' if review.featured else 'review_unfeature', 'review', review.id)
    if review.featured and not review.published:
        flash('Featured — it will show on the home page once published')
    else:
        flash('Featured on the home page' if review.featured else 'No longer featured on the home page')
    return _back('reviews', f'review-{review.id}')


@website_bp.route('/dash/website/reviews/<int:review_id>/move/<direction>', methods=['POST'])
@login_required
def review_move(review_id, direction):
    if direction not in ('up', 'down'):
        abort(404)
    reviews = _ordered_reviews()
    idx = next((i for i, r in enumerate(reviews) if r.id == review_id), None)
    if idx is None:
        abort(404)
    swap = idx - 1 if direction == 'up' else idx + 1
    if 0 <= swap < len(reviews):
        reviews[idx], reviews[swap] = reviews[swap], reviews[idx]
        for i, r in enumerate(reviews):
            r.sort_order = i
        db.session.commit()
        log_audit('review_reorder', 'review', review_id, direction)
    return _back('reviews', f'review-{review_id}')


@website_bp.route('/dash/website/reviews/reset-order', methods=['POST'])
@login_required
def review_reset_order():
    Review.query.update({Review.sort_order: None})
    db.session.commit()
    log_audit('review_reorder', 'review', None, 'reset to newest first')
    flash('Reviews are back to newest first')
    return _back('reviews')


@website_bp.route('/dash/website/reviews/<int:review_id>/delete', methods=['POST'])
@login_required
def review_delete(review_id):
    review = Review.query.get_or_404(review_id)
    detail = review.author_name
    db.session.delete(review)
    db.session.commit()
    log_audit('review_delete', 'review', review_id, detail)
    flash('Review deleted')
    return _back('reviews')


# FAQ -------------------------------------------------------------------------------

def _faq_from_form(item):
    question = (request.form.get('question') or '').strip()[:300]
    answer = (request.form.get('answer') or '').strip()[:10000]
    if not question or not answer:
        return 'A question needs both the question and an answer.'
    item.question = question
    item.answer = answer
    return None


@website_bp.route('/dash/website/faq/new', methods=['POST'])
@login_required
def faq_new():
    highest = db.session.query(func.max(FaqItem.sort_order)).scalar()
    item = FaqItem(published=request.form.get('published') == 'on',
                   sort_order=(highest + 1) if highest is not None else 0)
    error = _faq_from_form(item)
    if error:
        flash(error)
        return _back('faq')
    db.session.add(item)
    db.session.commit()
    log_audit('faq_create', 'faq', item.id, item.question[:100])
    flash('Question added' + ('' if item.published else ' (not published yet)'))
    return _back('faq', f'faq-{item.id}')


@website_bp.route('/dash/website/faq/<int:item_id>/edit', methods=['POST'])
@login_required
def faq_edit(item_id):
    item = FaqItem.query.get_or_404(item_id)
    error = _faq_from_form(item)
    if error:
        db.session.rollback()
        flash(error)
        return _back('faq', f'faq-{item_id}')
    db.session.commit()
    log_audit('faq_update', 'faq', item.id, item.question[:100])
    flash('Question saved')
    return _back('faq', f'faq-{item.id}')


@website_bp.route('/dash/website/faq/<int:item_id>/publish', methods=['POST'])
@login_required
def faq_publish(item_id):
    item = FaqItem.query.get_or_404(item_id)
    item.published = not item.published
    db.session.commit()
    log_audit('faq_publish' if item.published else 'faq_unpublish', 'faq', item.id)
    flash('Question published' if item.published else 'Question hidden from the website')
    return _back('faq', f'faq-{item.id}')


@website_bp.route('/dash/website/faq/<int:item_id>/move/<direction>', methods=['POST'])
@login_required
def faq_move(item_id, direction):
    if direction not in ('up', 'down'):
        abort(404)
    items = FaqItem.query.order_by(FaqItem.sort_order.asc(), FaqItem.id.asc()).all()
    idx = next((i for i, f in enumerate(items) if f.id == item_id), None)
    if idx is None:
        abort(404)
    swap = idx - 1 if direction == 'up' else idx + 1
    if 0 <= swap < len(items):
        items[idx], items[swap] = items[swap], items[idx]
        for i, f in enumerate(items):
            f.sort_order = i
        db.session.commit()
        log_audit('faq_reorder', 'faq', item_id, direction)
    return _back('faq', f'faq-{item_id}')


@website_bp.route('/dash/website/faq/<int:item_id>/delete', methods=['POST'])
@login_required
def faq_delete(item_id):
    item = FaqItem.query.get_or_404(item_id)
    detail = item.question[:100]
    db.session.delete(item)
    db.session.commit()
    log_audit('faq_delete', 'faq', item_id, detail)
    flash('Question deleted')
    return _back('faq')
