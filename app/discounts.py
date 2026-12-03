"""Discount codes.

* Dashboard page (/dash/discounts): create, edit and disable codes; usage counts.
* Owner can apply/remove a code on a quote or invoice (POST /dash/discounts/apply/...).
* Public live check for the order form (POST /order/discount, rate-limited).

Totals: a document's discount is worked out on the marked-up subtotal (after markup)
and taken off *before* the payment surcharge — see `document_totals`, which
`recalculate_quote_total` / `recalculate_invoice_total` in helpers.py use.

Quotes and invoices keep a snapshot of the code (code, kind, value) so editing or
disabling a code later never changes a document that's already been issued.

Redemptions: one `DiscountRedemption` row per quote→invoice chain, recorded when a
quote carrying a code is accepted (online, by signed copy, or by the owner setting
the status) or when an invoice carrying a code is created/applied. Usage limits
(max total uses, once per customer) are enforced at that point; the code's dates
and minimum order are checked when the code is *applied*, so a quote issued while
a code was valid is honoured after it expires.
"""
from datetime import date, datetime

from flask import Blueprint, request, redirect, url_for, flash, jsonify, abort
from flask_login import login_required

from app import db, limiter
from app.models import DiscountCode, DiscountRedemption, Quote, Invoice, Client
from app.helpers import log_audit, render_template

discounts_bp = Blueprint('discounts', __name__)

KINDS = ('percent', 'fixed')
CODE_MAX = 40


# --- Pure helpers ---------------------------------------------------------------------

def normalize_code(raw):
    """Codes are matched case-insensitively and ignore spaces: ' summer 10 ' -> 'SUMMER10'."""
    return ''.join((raw or '').split()).upper()[:CODE_MAX]


def discount_for(kind, value, base):
    """Dollar discount for `base` (never negative, never more than `base`)."""
    base = round(base or 0, 2)
    value = value or 0
    if base <= 0 or value <= 0:
        return 0.0
    if kind == 'fixed':
        return round(min(value, base), 2)
    return round(base * min(value, 100) / 100, 2)


def document_totals(doc):
    """Breakdown used for totals everywhere (dashboard, PDFs, public quote page):
    marked-up subtotal -> minus discount -> plus surcharge = total."""
    from app.helpers import compute_marked_items
    _, marked = compute_marked_items(doc.items, doc.markup_percent)
    discount = discount_for(doc.discount_kind, doc.discount_value, marked) if doc.discount_code else 0.0
    after = round(marked - discount, 2)
    total = round(after * (1 + (doc.surcharge_percent or 0) / 100), 2)
    return {'marked_subtotal': marked, 'discount': discount, 'after_discount': after,
            'surcharge': round(total - after, 2), 'total': total}


def document_discount_amount(doc):
    if not getattr(doc, 'discount_code', None):
        return 0.0
    return document_totals(doc)['discount']


def discount_label(doc):
    """'Discount (SUMMER10, 10% off)' — for PDFs and pages."""
    if not doc.discount_code:
        return ''
    what = f'${doc.discount_value or 0:,.2f} off' if doc.discount_kind == 'fixed' else f'{doc.discount_value or 0:g}% off'
    return f'Discount ({doc.discount_code}, {what})'


# --- Validation -----------------------------------------------------------------------

def _client_ids(client_id=None, email=None):
    ids = set()
    if client_id:
        ids.add(client_id)
    email = (email or '').strip()
    if email:
        ids.update(c.id for c in Client.query.filter(db.func.lower(Client.email) == email.lower()).all())
    return ids


def _other_redemptions(dc, quote_id=None, invoice_id=None):
    """Redemptions of `dc` other than the one belonging to this quote/invoice chain."""
    rows = []
    for r in dc.redemptions:
        if quote_id and r.quote_id == quote_id:
            continue
        if invoice_id and r.invoice_id == invoice_id:
            continue
        rows.append(r)
    return rows


def check_limits(dc, client_id=None, email=None, quote_id=None, invoice_id=None):
    """Usage limits only (max total uses, once per customer). Returns an error or None."""
    others = _other_redemptions(dc, quote_id, invoice_id)
    if dc.max_uses and len(others) >= dc.max_uses:
        return 'That code has been fully redeemed.'
    if dc.once_per_customer:
        ids = _client_ids(client_id, email)
        if ids and any(r.client_id in ids for r in others):
            return "You've already used that code."
    return None


def check_code(raw, subtotal=None, client_id=None, email=None, today=None,
               check_dates=True, quote_id=None, invoice_id=None):
    """Validate a code. Returns (DiscountCode, None) or (None, customer-friendly error).
    `subtotal=None` skips the minimum-order rule (e.g. order form — no price yet)."""
    code = normalize_code(raw)
    if not code:
        return None, 'Enter a code.'
    dc = DiscountCode.query.filter_by(code=code).first()
    if not dc or not dc.active:
        return None, "That code isn't valid."
    today = today or date.today()
    if check_dates:
        if dc.starts_on and today < dc.starts_on:
            return None, "That code isn't active yet."
        if dc.ends_on and today > dc.ends_on:
            return None, 'That code has expired.'
    err = check_limits(dc, client_id, email, quote_id, invoice_id)
    if err:
        return None, err
    if subtotal is not None and dc.min_order and round(subtotal, 2) < round(dc.min_order, 2):
        return None, f'That code needs a minimum order of ${dc.min_order:,.2f}.'
    return dc, None


# --- Applying & redeeming -------------------------------------------------------------

def apply_to_document(doc, dc):
    doc.discount_code = dc.code
    doc.discount_kind = dc.kind
    doc.discount_value = dc.value


def clear_from_document(doc):
    doc.discount_code = None
    doc.discount_kind = None
    doc.discount_value = 0.0


def _find_redemption(doc):
    if isinstance(doc, Quote):
        return DiscountRedemption.query.filter_by(quote_id=doc.id).first()
    r = DiscountRedemption.query.filter_by(invoice_id=doc.id).first()
    if r is None and doc.quote_id:
        r = DiscountRedemption.query.filter_by(quote_id=doc.quote_id).first()
    return r


def redeem(doc):
    """Record (or refresh) the redemption for a quote/invoice carrying a code.
    Returns None on success, or an error message if a usage limit stops it.
    Doesn't commit."""
    if not doc.discount_code:
        return None
    dc = DiscountCode.query.filter_by(code=doc.discount_code).first()
    if dc is None:
        return None  # code since deleted — the document's snapshot still stands
    is_quote = isinstance(doc, Quote)
    existing = _find_redemption(doc)
    if existing is not None and existing.discount_id != dc.id:
        db.session.delete(existing)
        existing = None
    if existing is None:
        quote_id = doc.id if is_quote else doc.quote_id
        err = check_limits(dc, client_id=doc.client_id, quote_id=quote_id,
                           invoice_id=None if is_quote else doc.id)
        if err:
            return err
        existing = DiscountRedemption(discount_id=dc.id, client_id=doc.client_id, quote_id=quote_id)
        db.session.add(existing)
    if not is_quote:
        existing.invoice_id = doc.id
    existing.amount = document_discount_amount(doc)
    return None


def release(doc):
    """Undo a document's redemption (code removed, or document deleted). An invoice
    made from a redeemed quote just unlinks itself; the quote's use stands."""
    r = _find_redemption(doc)
    if r is None:
        return
    if isinstance(doc, Invoice) and r.quote_id and Quote.query.get(r.quote_id) is not None:
        if r.invoice_id == doc.id:
            r.invoice_id = None
        return
    db.session.delete(r)


def carry_from_request(req, quote):
    """Copy an order-form code onto the quote made from it. Returns an error or None."""
    if not req.discount_code:
        return None
    dc, err = check_code(req.discount_code, client_id=req.client_id, check_dates=False)
    if err:
        return f'Discount code {req.discount_code} not applied: {err}'
    apply_to_document(quote, dc)
    return None


# --- Dashboard ------------------------------------------------------------------------

def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date() if value else None
    except ValueError:
        return None


def _float(value, default=0.0):
    try:
        return max(float(value), 0.0) if value not in (None, '') else default
    except (TypeError, ValueError):
        return default


def _fields_from_form(form, dc):
    """Fill `dc` from the form. Returns an error message or None."""
    code = normalize_code(form.get('code'))
    if not code:
        return 'Give the code a name, e.g. SUMMER10.'
    if not code.replace('-', '').replace('_', '').isalnum():
        return 'Codes can only use letters, numbers, - and _.'
    clash = DiscountCode.query.filter_by(code=code).first()
    if clash and clash.id != dc.id:
        return f'There is already a code called {code}.'
    kind = form.get('kind') if form.get('kind') in KINDS else 'percent'
    value = _float(form.get('value'))
    if value <= 0:
        return 'Enter how much the discount is.'
    if kind == 'percent' and value > 100:
        return "A percentage discount can't be more than 100%."
    starts, ends = _parse_date(form.get('starts_on')), _parse_date(form.get('ends_on'))
    if starts and ends and ends < starts:
        return 'The end date is before the start date.'
    try:
        max_uses = int(form.get('max_uses') or 0)
    except ValueError:
        max_uses = 0
    dc.code = code
    dc.kind = kind
    dc.value = round(value, 2)
    dc.min_order = round(_float(form.get('min_order')), 2)
    dc.starts_on = starts
    dc.ends_on = ends
    dc.max_uses = max_uses if max_uses > 0 else None
    dc.once_per_customer = form.get('once_per_customer') == 'on'
    dc.notes = (form.get('notes') or '').strip()[:2000]
    return None


def code_status(dc, today=None):
    today = today or date.today()
    if not dc.active:
        return 'Disabled'
    if dc.starts_on and today < dc.starts_on:
        return 'Scheduled'
    if dc.ends_on and today > dc.ends_on:
        return 'Expired'
    if dc.max_uses and dc.use_count >= dc.max_uses:
        return 'Used up'
    return 'Active'


@discounts_bp.route('/dash/discounts')
@login_required
def index():
    codes = DiscountCode.query.order_by(DiscountCode.active.desc(), DiscountCode.created_at.desc()).all()
    edit_id = request.args.get('edit', type=int)
    editing = DiscountCode.query.get(edit_id) if edit_id else None
    recent = DiscountRedemption.query.order_by(DiscountRedemption.created_at.desc()).limit(25).all()
    return render_template('discounts.html', codes=codes, editing=editing, recent=recent,
                           code_status=code_status)


@discounts_bp.route('/dash/discounts/new', methods=['POST'])
@login_required
def create():
    dc = DiscountCode(active=True)
    err = _fields_from_form(request.form, dc)
    if err:
        flash(err)
        return redirect(url_for('discounts.index'))
    db.session.add(dc)
    db.session.commit()
    log_audit('discount_created', target_type='discount_code', target_id=dc.id, detail=dc.code)
    flash(f'Discount code {dc.code} created.')
    return redirect(url_for('discounts.index'))


@discounts_bp.route('/dash/discounts/<int:code_id>/edit', methods=['POST'])
@login_required
def edit(code_id):
    dc = DiscountCode.query.get_or_404(code_id)
    err = _fields_from_form(request.form, dc)
    if err:
        db.session.rollback()
        flash(err)
        return redirect(url_for('discounts.index', edit=code_id))
    db.session.commit()
    log_audit('discount_edited', target_type='discount_code', target_id=dc.id, detail=dc.code)
    flash(f'Discount code {dc.code} saved.')
    return redirect(url_for('discounts.index'))


@discounts_bp.route('/dash/discounts/<int:code_id>/toggle', methods=['POST'])
@login_required
def toggle(code_id):
    dc = DiscountCode.query.get_or_404(code_id)
    dc.active = not dc.active
    db.session.commit()
    log_audit('discount_enabled' if dc.active else 'discount_disabled',
              target_type='discount_code', target_id=dc.id, detail=dc.code)
    flash(f'{dc.code} {"enabled" if dc.active else "disabled"}.')
    return redirect(url_for('discounts.index'))


@discounts_bp.route('/dash/discounts/apply/<kind>/<int:doc_id>', methods=['POST'])
@login_required
def apply_to(kind, doc_id):
    """Owner applies (or removes) a code on a quote or invoice from its detail page."""
    from app.helpers import recalculate_quote_total, recalculate_invoice_total
    if kind == 'quote':
        doc = Quote.query.get_or_404(doc_id)
        back = url_for('main.quote_detail', quote_id=doc.id)
        recalc = recalculate_quote_total
    elif kind == 'invoice':
        doc = Invoice.query.get_or_404(doc_id)
        back = url_for('main.invoice_detail', invoice_id=doc.id)
        recalc = recalculate_invoice_total
    else:
        abort(404)

    if request.form.get('action') == 'remove':
        release(doc)
        clear_from_document(doc)
        recalc(doc)
        db.session.commit()
        flash('Discount removed.')
        return redirect(back)

    from app.helpers import compute_marked_items
    _, marked = compute_marked_items(doc.items, doc.markup_percent)
    is_quote = kind == 'quote'
    dc, err = check_code(request.form.get('code'), subtotal=marked, client_id=doc.client_id,
                         quote_id=doc.id if is_quote else doc.quote_id,
                         invoice_id=None if is_quote else doc.id)
    if err:
        flash(f'Discount not applied: {err}')
        return redirect(back)
    if doc.discount_code and doc.discount_code != dc.code:
        release(doc)
    apply_to_document(doc, dc)
    recalc(doc)
    # Invoices count as a use straight away; quotes count once they're accepted.
    if not is_quote or doc.status in ('Accepted', 'Invoiced'):
        err = redeem(doc)
        if err:
            db.session.rollback()
            flash(f'Discount not applied: {err}')
            return redirect(back)
    db.session.commit()
    flash(f'{discount_label(doc)} applied.')
    return redirect(back)


# --- Public live check ----------------------------------------------------------------

@discounts_bp.route('/order/discount', methods=['POST'])
@limiter.limit('10 per minute')
def check_public():
    """Order form: is this code good? JSON in: {code, email}. Never reveals anything
    about a code beyond what applying it would."""
    data = request.get_json(silent=True) or request.form
    dc, err = check_code(data.get('code'), email=data.get('email'))
    if err:
        return jsonify(ok=False, error=err)
    return jsonify(ok=True, code=dc.code, kind=dc.kind, value=dc.value,
                   min_order=dc.min_order or 0, label=dc.describe)
