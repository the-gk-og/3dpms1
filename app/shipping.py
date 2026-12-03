"""Shipping: carrier + tracking number on jobs, the customer "shipped" email, and
optional weight-based postage bands that suggest a "Postage" line item on quotes
and invoices.

The postage line is never added automatically — the quote/invoice page shows a
suggestion button and staff choose whether to click it.
"""
import json
from datetime import datetime, date
from urllib.parse import quote as _urlquote

from flask import Blueprint, request, redirect, url_for, flash
from flask_login import login_required

from app import db

shipping_bp = Blueprint('shipping', __name__, url_prefix='/dash')


# --- Carriers ------------------------------------------------------------------------

# (key, label, tracking URL template or None). {n} is the URL-encoded tracking number.
CARRIERS = (
    ('auspost', 'Australia Post', 'https://auspost.com.au/mypost/track/details/{n}'),
    ('sendle', 'Sendle', 'https://track.sendle.com/tracking?ref={n}'),
    ('startrack', 'StarTrack', 'https://startrack.com.au/track/details/{n}'),
    ('courier', 'Courier', None),
    ('pickup', 'Pickup', None),
    ('other', 'Other', None),
)
DEFAULT_CARRIER = 'auspost'
_CARRIER_LABELS = {key: label for key, label, _ in CARRIERS}
_CARRIER_URLS = {key: url for key, _, url in CARRIERS}


def carrier_label(key):
    if not key:
        return ''
    return _CARRIER_LABELS.get(key, key)


def tracking_url(carrier, number):
    """Public tracking link for a carrier + tracking number, or None when the carrier
    has no tracking page (courier, pickup, other) or there's no number."""
    number = (number or '').strip()
    template = _CARRIER_URLS.get(carrier or '')
    if not number or not template:
        return None
    return template.format(n=_urlquote(number, safe=''))


def shipping_context(job):
    """Email-template variables describing a job's shipment ('' when not set)."""
    return {
        'carrier': carrier_label(job.shipping_carrier) if job.tracking_number or job.shipped_at else '',
        'tracking_number': job.tracking_number or '',
        'tracking_link': job.tracking_url or '',
        'shipped_date': job.shipped_at.strftime('%d %B %Y') if job.shipped_at else '',
    }


def shipping_email_block(context):
    """Branded HTML snippet with the carrier and tracking link, for status emails.
    `context` comes from shipping_context(); returns '' when there's no tracking."""
    from app.helpers import _esc, _email_button
    if not context.get('tracking_number'):
        return ''
    carrier = _esc(context.get('carrier') or 'the carrier')
    number = _esc(context.get('tracking_number'))
    return (
        '<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;'
        'padding:14px 16px;margin:16px 0;">'
        f'<p style="margin:0 0 4px;">Shipped with <strong>{carrier}</strong></p>'
        f'<p style="margin:0;">Tracking number: <strong>{number}</strong></p></div>'
        + (_email_button(context.get('tracking_link'), 'Track your parcel') if context.get('tracking_link') else '')
    )


# --- "Shipped" customer email --------------------------------------------------------

def send_job_shipped_notification(job, business):
    """Emails the customer that their order is on its way, with the carrier and
    tracking link. Only once per job (shipped_notified_at), only once a tracking
    number is on file, and only if the customer opted into status emails (the same
    rule as the "order ready" email). Returns True if an email went out."""
    from app.helpers import (
        job_should_notify, _email_shell, _esc, send_plain_email, html_to_text,
    )
    if job.shipped_notified_at or not job.tracking_number:
        return False
    if job.package_status != 'Shipped':
        return False
    if not job.client or not job.client.email or not job_should_notify(job):
        return False

    ctx = shipping_context(job)
    body = (
        '<h2 style="margin:0 0 16px;color:#111827;">Your order is on its way 📦</h2>'
        f'<p>Hi {_esc(job.client.name or "there")},</p>'
        f'<p>Your order <strong>{_esc(job.client_number)}</strong> ({_esc(job.title or "")}) '
        'has been shipped' + (f' on {_esc(ctx["shipped_date"])}' if ctx['shipped_date'] else '') + '.</p>'
        + shipping_email_block(ctx)
    )
    html_body = _email_shell(business, f'Order {job.client_number} has shipped', body)
    subject = f'Your order {job.client_number} has shipped — {business.name or ""}'.strip(' —')
    send_plain_email(business, job.client.email, subject, html_to_text(html_body), html_body=html_body)
    job.shipped_notified_at = datetime.utcnow()
    db.session.commit()
    return True


def notify_shipped_with_flash(job, business):
    """send_job_shipped_notification, reporting the outcome with flash()."""
    from app.helpers import EmailNotConfiguredError
    try:
        if send_job_shipped_notification(job, business):
            flash('Customer emailed that their order has shipped.')
            return True
    except EmailNotConfiguredError:
        flash('Email is not configured, so the customer was not told it shipped.')
    except Exception as e:  # SMTP failure — keep the saved changes, report it
        flash(f'The shipped email failed to send: {e}')
    return False


def _parse_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


@shipping_bp.route('/jobs/<int:job_id>/shipping', methods=['POST'])
@login_required
def save_job_shipping(job_id):
    from app.models import Job
    from app.helpers import get_business_settings, log_audit
    job = Job.query.get_or_404(job_id)
    carrier = request.form.get('shipping_carrier') or DEFAULT_CARRIER
    job.shipping_carrier = carrier if carrier in _CARRIER_LABELS else 'other'
    job.tracking_number = (request.form.get('tracking_number') or '').strip()[:100] or None
    job.shipped_at = _parse_date(request.form.get('shipped_at'))
    if request.form.get('mark_shipped'):
        if job.shipping_carrier == 'pickup':
            job.package_status = 'Ready for Pickup'
        else:
            job.package_status = 'Shipped'
            job.shipped_at = job.shipped_at or date.today()
    db.session.commit()
    log_audit('job_shipping_updated', target_type='job', target_id=job.id,
              detail=f'{carrier_label(job.shipping_carrier)} {job.tracking_number or ""}'.strip())
    flash('Shipping details saved')
    notify_shipped_with_flash(job, get_business_settings())
    return redirect(url_for('main.job_detail', job_id=job.id))


# --- Postage bands -------------------------------------------------------------------

DEFAULT_PACKAGING_G = 150.0


def postage_bands(business):
    """[(max_g, price)] sorted lightest first; empty when postage pricing is off."""
    try:
        raw = json.loads(business.postage_bands or '[]')
    except (ValueError, TypeError):
        return []
    bands = []
    for b in raw if isinstance(raw, list) else []:
        try:
            max_g, price = float(b.get('max_g')), float(b.get('price'))
        except (TypeError, ValueError, AttributeError):
            continue
        if max_g > 0 and price >= 0:
            bands.append((max_g, round(price, 2)))
    return sorted(bands)


def _fmt_weight(grams):
    if grams >= 1000:
        return f'{grams / 1000:g} kg'
    return f'{grams:g} g'


def estimated_parcel_weight(doc, business):
    """Filament grams across the document's print lines (× quantity) plus the
    packaging allowance. Returns (parts_g, total_g)."""
    parts = 0.0
    for item in doc.items:
        if (item.item_type or 'print') == 'print':
            parts += (item.weight_g or 0) * (item.quantity or 1)
    packaging = business.postage_packaging_g
    if packaging is None:
        packaging = DEFAULT_PACKAGING_G
    return round(parts, 1), round(parts + max(0.0, packaging), 1)


def postage_suggestion(doc, business):
    """What the "Add postage" button would add, as a dict — or None when postage
    bands aren't set up, there's nothing printed to weigh, or a postage line is
    already on the document. Parcels heavier than the top band get no suggestion
    (flagged with over_max so the page can say so)."""
    bands = postage_bands(business)
    if not bands or doc is None:
        return None
    if any((item.description or '').strip().lower().startswith('postage') for item in doc.items):
        return None
    parts_g, total_g = estimated_parcel_weight(doc, business)
    if parts_g <= 0:
        return None
    for max_g, price in bands:
        if total_g <= max_g:
            return {
                'weight_g': total_g, 'parts_g': parts_g, 'band_g': max_g, 'price': price,
                'description': f'Postage (up to {_fmt_weight(max_g)})', 'over_max': False,
            }
    return {'weight_g': total_g, 'parts_g': parts_g, 'band_g': bands[-1][0], 'price': None,
            'description': None, 'over_max': True}


def _add_postage(doc, item_model, fk, recalc):
    from app.helpers import get_business_settings
    suggestion = postage_suggestion(doc, get_business_settings())
    if not suggestion or suggestion['over_max']:
        flash('No postage suggestion for this document.')
        return False
    item = item_model(description=suggestion['description'], item_type='flat', quantity=1,
                      rate=suggestion['price'], unit_price=suggestion['price'],
                      weight_g=0, hardware_cost=0, print_time_hours=0, **{fk: doc.id})
    doc.items.append(item)  # via the relationship so recalc sees it
    recalc(doc)
    db.session.commit()
    flash(f'Added {suggestion["description"]} — ${suggestion["price"]:.2f}')
    return True


@shipping_bp.route('/quotes/<int:quote_id>/postage', methods=['POST'])
@login_required
def add_quote_postage(quote_id):
    from app.models import Quote, QuoteItem
    from app.helpers import recalculate_quote_total
    quote = Quote.query.get_or_404(quote_id)
    _add_postage(quote, QuoteItem, 'quote_id', recalculate_quote_total)
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@shipping_bp.route('/invoices/<int:invoice_id>/postage', methods=['POST'])
@login_required
def add_invoice_postage(invoice_id):
    from app.models import Invoice, InvoiceItem
    from app.helpers import recalculate_invoice_total
    invoice = Invoice.query.get_or_404(invoice_id)
    _add_postage(invoice, InvoiceItem, 'invoice_id', recalculate_invoice_total)
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@shipping_bp.route('/settings/postage', methods=['POST'])
@login_required
def save_postage_settings():
    """Saves the postage bands from Settings → Business (rows of max weight + price;
    blank rows are dropped)."""
    from app.helpers import get_business_settings
    business = get_business_settings()
    weights = request.form.getlist('band_max_g')
    prices = request.form.getlist('band_price')
    bands = []
    for w, p in zip(weights, prices):
        try:
            w, p = float(w), float(p)
        except (TypeError, ValueError):
            continue
        if w > 0 and p >= 0:
            bands.append({'max_g': w, 'price': round(p, 2)})
    bands.sort(key=lambda b: b['max_g'])
    business.postage_bands = json.dumps(bands) if bands else None
    try:
        business.postage_packaging_g = max(0.0, float(request.form.get('postage_packaging_g') or 0))
    except ValueError:
        pass
    db.session.commit()
    flash('Postage bands saved' if bands else 'Postage bands cleared — no postage will be suggested')
    return redirect(url_for('settings.settings', tab='business') + '#postage')


# Suggested starting bands (roughly Australia Post parcel prices) shown as
# placeholders in Settings — not saved unless the owner types them in.
EXAMPLE_BANDS = ((250, 10.95), (500, 14.95), (1000, 18.95), (3000, 24.95), (5000, 29.95))


@shipping_bp.app_template_global('postage_suggestion')
def _postage_suggestion_global(doc):
    from app.helpers import get_business_settings
    return postage_suggestion(doc, get_business_settings())


@shipping_bp.app_template_global('configured_postage_bands')
def _configured_bands_global():
    from app.helpers import get_business_settings
    return postage_bands(get_business_settings())


@shipping_bp.record_once
def _register_constants(state):
    state.app.jinja_env.globals.update(
        shipping_carriers=CARRIERS, example_postage_bands=EXAMPLE_BANDS)
