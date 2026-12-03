from datetime import datetime, timedelta
import os
import re
import secrets
import smtplib
from email.message import EmailMessage

import bleach
import markdown as _markdown
from flask import request, render_template as _flask_render_template
from markupsafe import Markup, escape

from app.models import BusinessSettings, Quote, Invoice, Job, Request, AuditLog, FeedbackSurvey


# Tags/attributes allowed through after Markdown conversion. Notes are written by
# staff (not the public), but they're rendered back to other staff — and, for the
# handful of fields that also land on client-facing documents, to clients too — so
# the HTML is still sanitized rather than trusted outright.
_MD_ALLOWED_TAGS = [
    'p', 'br', 'strong', 'em', 'code', 'pre', 'blockquote', 'hr',
    'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'a',
    'table', 'thead', 'tbody', 'tr', 'th', 'td',
]
_MD_ALLOWED_ATTRS = {'a': ['href', 'title', 'rel']}


def render_markdown(text):
    """Render Markdown text to sanitized, safe-to-embed HTML for on-screen display
    (note detail views, etc). Returns a Markup instance so Jinja won't re-escape it.
    Empty input renders to an empty string rather than an empty <p></p>.
    """
    text = (text or '').strip()
    if not text:
        return Markup('')
    html = _markdown.markdown(
        text, extensions=['nl2br', 'sane_lists', 'fenced_code', 'tables'],
    )
    clean = bleach.clean(html, tags=_MD_ALLOWED_TAGS, attributes=_MD_ALLOWED_ATTRS, strip=True)
    clean = bleach.linkify(clean, callbacks=[bleach.callbacks.nofollow])
    return Markup(clean)


# reportlab's Paragraph only understands a small, specific set of markup tags
# (b, i, u, font, br, super, sub...) — it is not an HTML renderer. So PDF notes get
# their own lightweight Markdown-ish pass rather than the full `markdown` library:
# just the everyday inline styling someone would actually type into a notes box.
def render_markdown_pdf(text, esc):
    """Convert Markdown-ish text to reportlab mini-markup for use inside a
    Paragraph. `esc` is the caller's existing HTML-escaping function — escaping
    happens first so user text can never inject reportlab markup of its own.
    """
    text = (text or '').strip()
    if not text:
        return ''
    lines = [esc(line) for line in text.split('\n')]
    out_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('### '):
            line = f'<b>{stripped[4:]}</b>'
        elif stripped.startswith('## '):
            line = f'<b>{stripped[3:]}</b>'
        elif stripped.startswith('# '):
            line = f'<b>{stripped[2:]}</b>'
        elif stripped.startswith(('- ', '* ')):
            line = f'&bull;&nbsp;{stripped[2:]}'
        elif stripped.startswith('&gt; '):
            line = f'<i>{stripped[5:]}</i>'
        out_lines.append(line)
    text = '<br/>'.join(out_lines)
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<i>\1</i>', text)
    text = re.sub(r'`(.+?)`', r'<font face="Courier">\1</font>', text)
    return text


# Matches common mobile/tablet user agents. Deliberately conservative — false
# negatives (a mobile device gets the desktop layout) are far less harmful than
# false positives (a desktop user gets a phone-width layout), so this only matches
# well-established device signatures rather than trying to catch everything.
_MOBILE_UA_RE = re.compile(
    r'Mobi|Android|iPhone|iPod|iPad|BlackBerry|IEMobile|Opera Mini|Windows Phone',
    re.IGNORECASE,
)


def is_mobile_request():
    """True if the request's User-Agent header identifies a phone or tablet.

    This is server-side user-agent sniffing, not a viewport check — it reflects
    what device made the request, not how wide the browser window currently is.
    A ?mobile=0 / ?mobile=1 query param can force either layout, mainly useful for
    testing and for anyone on a device this misses.
    """
    override = request.args.get('mobile')
    if override == '1':
        return True
    if override == '0':
        return False
    ua = request.user_agent.string or ''
    return bool(_MOBILE_UA_RE.search(ua))


def render_template(template_name, **context):
    """Drop-in replacement for Flask's render_template that transparently swaps in
    a `<name>.mobile.html` version when one exists and the request looks like it's
    coming from a phone or tablet. Falls back to the desktop template automatically
    if no mobile variant has been created for that page yet, so pages can be
    migrated to mobile versions incrementally without breaking anything.
    """
    if is_mobile_request() and not template_name.endswith('.mobile.html'):
        mobile_name = template_name.rsplit('.html', 1)[0] + '.mobile.html'
        try:
            return _flask_render_template(mobile_name, **context)
        except Exception as e:
            # jinja2.TemplateNotFound is the expected case (no mobile version yet for
            # this page) — anything else is a real bug in the mobile template and
            # should surface normally rather than silently masking it as "not found".
            from jinja2 import TemplateNotFound
            if not isinstance(e, TemplateNotFound):
                raise
    return _flask_render_template(template_name, **context)


def get_business_settings():
    business = BusinessSettings.query.first()
    if not business:
        business = BusinessSettings(name='Your Business')
        from app import db
        db.session.add(business)
        db.session.commit()
    return business


def log_audit(action, target_type=None, target_id=None, detail=None):
    """Record an audit trail entry for a sensitive action (login, delete, settings
    change, user management, 2FA change). Best-effort — a logging failure should
    never break the request that triggered it, so errors are swallowed.
    """
    try:
        from flask import request as flask_request
        from flask_login import current_user
        from app import db

        user_id = None
        username = None
        if current_user and getattr(current_user, 'is_authenticated', False):
            user_id = current_user.id
            username = current_user.username

        entry = AuditLog(
            user_id=user_id,
            username=username,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            detail=(detail or '')[:500],
            ip_address=flask_request.remote_addr if flask_request else None,
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        from app import db
        db.session.rollback()


PAYMENT_METHOD_DEFS = [
    ('bank_transfer', 'Bank Transfer'),
    ('pay_id', 'Pay ID'),
    ('cash', 'Cash'),
    ('eft', 'EFT'),
    ('credit_card', 'Credit Card'),
    ('stripe', 'Stripe'),
]


def parse_payment_methods_and_surcharges(form, business):
    """Read payment-method checkboxes + per-method surcharge overrides from a submitted
    form. Returns (payment_method_str, surcharge_overrides_dict, effective_surcharge_percent).

    Different payment methods often carry different processing costs (e.g. EFT vs bank
    transfer), so each selected method can have its own surcharge %, defaulting to the
    business-wide default for that method. The effective surcharge is baked into the
    document total automatically only when a single payment method is selected — if
    several are offered, each one's surcharge is shown as an advisory note on the PDF
    instead, since which one actually applies depends on how the client pays.
    """
    selected = []
    overrides = {}
    for key, label in PAYMENT_METHOD_DEFS:
        if form.get(f'payment_{key}') == 'on':
            selected.append(label)
            raw = form.get(f'surcharge_{key}')
            try:
                overrides[label] = float(raw) if raw not in (None, '') else (getattr(business, f'surcharge_{key}', 0) or 0)
            except ValueError:
                overrides[label] = 0.0
    payment_method_str = ', '.join(selected) if selected else 'Bank Transfer'
    effective_surcharge = overrides.get(selected[0], 0.0) if len(selected) == 1 else 0.0
    return payment_method_str, overrides, effective_surcharge


def compute_marked_items(items, markup_percent):
    """Apply a markup % to each item's price (rounded per line) and return the
    (list_of_display_amounts, marked_up_subtotal). Used consistently by both the total
    calculation and the PDF renderer so the numbers always reconcile exactly.
    """
    mult = 1 + (markup_percent or 0) / 100
    amounts = [round(item.unit_price * mult, 2) for item in items]
    return amounts, round(sum(amounts), 2)


def calculate_line_price(item_type, filament, weight_g, hardware_cost, print_time_hours,
                          hourly_rate=0, quantity=1, rate=0):
    if item_type == 'flat':
        return round((quantity or 0) * (rate or 0), 2)
    if item_type == 'hourly':
        return round((quantity or 0) * (rate or 0), 2)
    material = 0.0
    if filament:
        material = (weight_g / 1000.0) * filament.sell_price_per_kg
    time_cost = print_time_hours * hourly_rate
    return round(material + hardware_cost + time_cost, 2)


def recalculate_quote_total(quote):
    # marked-up subtotal - discount code (app/discounts.py) + surcharge
    from app.discounts import document_totals
    quote.total = document_totals(quote)['total']
    return quote.total


def recalculate_invoice_total(invoice):
    from app.discounts import document_totals
    invoice.total = document_totals(invoice)['total']
    return invoice.total


def _next_numbered(model, column, prefix):
    """Next 'PREFIX-YEAR-NNNN' value for a model, based on the highest suffix
    currently in use for this year rather than a row count \u2014 a row count breaks
    the moment the sequence has any gap (a deleted row, an out-of-sequence number
    from a CSV import, etc.) and produces a duplicate that then fails to save.
    """
    year = datetime.utcnow().year
    full_prefix = f'{prefix}-{year}-'
    highest = 0
    values = model.query.with_entities(column).filter(column.like(f'{full_prefix}%')).all()
    for (value,) in values:
        try:
            highest = max(highest, int(value.rsplit('-', 1)[-1]))
        except (ValueError, AttributeError, IndexError):
            continue
    return f'{full_prefix}{highest + 1:04d}'


def generate_quote_number():
    return _next_numbered(Quote, Quote.quote_number, 'Q')


def generate_invoice_number():
    return _next_numbered(Invoice, Invoice.invoice_number, 'INV')


def generate_job_number():
    return _next_numbered(Job, Job.job_number, 'JOB')


def generate_request_number():
    return _next_numbered(Request, Request.request_number, 'REQ')


def generate_reference_number():
    """One tracking number assigned once at the start of a pipeline (a public
    Request, or a Quote created directly with no request) and copied unchanged to
    every stage that follows it (Quote, Job, Invoice) \u2014 REF-2026-0001 stays the
    same number all the way through, unlike the per-document Q-/JOB-/INV- numbers.

    Since the same string ends up stored on multiple rows for one chain, the next
    number is the highest suffix seen anywhere this year, not a row count.
    """
    year = datetime.utcnow().year
    prefix = f'REF-{year}-'
    highest = 0
    for model in (Request, Quote, Job, Invoice):
        values = model.query.with_entities(model.reference_number).filter(
            model.reference_number.like(f'{prefix}%')
        ).all()
        for (value,) in values:
            try:
                highest = max(highest, int(value.rsplit('-', 1)[-1]))
            except (ValueError, AttributeError, IndexError):
                continue
    return f'{prefix}{highest + 1:04d}'


def get_reference_chain(record):
    """Given any one stage of a pipeline (Request, Quote, Job, or Invoice), return
    every stage that shares its chain: the originating Request (if any), the Quote,
    and every Job/Invoice created from that Quote. Order is request -> quote ->
    jobs -> invoices. The passed-in record itself is included.
    """
    quote = None
    if isinstance(record, Quote):
        quote = record
    elif isinstance(record, (Job, Invoice)):
        quote = record.quote
    elif isinstance(record, Request):
        quote = record.quote

    req = None
    jobs = []
    invoices = []
    if quote:
        req = Request.query.filter_by(quote_id=quote.id).first()
        jobs = Job.query.filter_by(quote_id=quote.id).order_by(Job.id).all()
        invoices = Invoice.query.filter_by(quote_id=quote.id).order_by(Invoice.id).all()
    elif isinstance(record, Request):
        req = record

    chain = []
    for item in ([req, quote] + jobs + invoices):
        if item is not None and item not in chain:
            chain.append(item)
    if record not in chain:
        chain.insert(0, record)
    return chain


def reference_chain_type_key(record):
    """Short type tag ('request'/'quote'/'job'/'invoice') for a chain member,
    used to build stable keys like 'job:5' in reference-number edit forms."""
    if isinstance(record, Request):
        return 'request'
    if isinstance(record, Quote):
        return 'quote'
    if isinstance(record, Job):
        return 'job'
    if isinstance(record, Invoice):
        return 'invoice'
    return 'unknown'


def find_reference_number_conflicts():
    """Scan every pipeline chain (anchored on each Quote) for stages whose
    reference_number doesn't match the rest of the chain -- the kind of mismatch
    legacy or imported data can end up with. Returns a list of dicts:
    {'chain': [...], 'numbers': {ref_number: [records]}} for each chain that has
    more than one distinct non-blank reference number.
    """
    results = []
    for quote in Quote.query.order_by(Quote.id).all():
        chain = get_reference_chain(quote)
        numbers = {}
        for r in chain:
            ref = (r.reference_number or '').strip()
            if not ref:
                continue
            numbers.setdefault(ref, []).append(r)
        if len(numbers) > 1:
            results.append({'chain': chain, 'numbers': numbers})
    return results


def default_due_date(days=14):
    return (datetime.utcnow() + timedelta(days=days)).date()


def copy_quote_items_to_invoice(quote, invoice):
    from app.models import InvoiceItem
    for item in quote.items:
        invoice.items.append(InvoiceItem(
            description=item.description,
            item_type=item.item_type,
            weight_g=item.weight_g,
            filament_id=item.filament_id,
            hardware_cost=item.hardware_cost,
            print_time_hours=item.print_time_hours,
            quantity=item.quantity,
            rate=item.rate,
            unit_price=item.unit_price,
        ))
    invoice.total = quote.total
    invoice.surcharge_percent = quote.surcharge_percent
    invoice.surcharge_overrides = quote.surcharge_overrides
    invoice.markup_percent = quote.markup_percent
    invoice.show_markup_to_client = quote.show_markup_to_client
    invoice.discount_code = quote.discount_code
    invoice.discount_kind = quote.discount_kind
    invoice.discount_value = quote.discount_value
    invoice.payment_method = quote.payment_method
    invoice.notes = quote.notes
    invoice.due_date = default_due_date()


def generate_upload_token():
    """A 256-bit (32-byte / 64 hex char) random token used for the signed-quote upload link."""
    return secrets.token_hex(32)


def render_email_template(template_str, context, escape_html=False):
    """Simple {{placeholder}} substitution — deliberately not a full template engine,
    since this content is rendered from business-authored settings rather than trusted
    application code, and plain substitution avoids any template-injection risk.

    Pass escape_html=True when the result becomes an HTML email body (as opposed to a
    plain-text subject line) — context values like client_name originate from the
    public, unauthenticated order form, and without escaping, a name containing HTML
    would be interpreted as real markup by the recipient's email client rather than
    shown as literal text. Left off by default since escaping would be wrong for a
    plain-text subject line (a literal '&' would incorrectly show as '&amp;').
    """
    if not template_str:
        return None
    result = template_str
    for key, value in context.items():
        value_str = str(value)
        if escape_html:
            from html import escape as _html_escape
            value_str = _html_escape(value_str)
        result = result.replace('{{' + key + '}}', value_str)
    return result


def html_to_text(html):
    """Rough plain-text fallback for an HTML email body, for clients that don't render HTML."""
    text = re.sub(r'<(br|/p|/div|/li|/h[1-6]|/tr)\s*/?>', '\n', html, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


# --- Default HTML email design ------------------------------------------------------
#
# Every outgoing email type has an optional business-authored custom body (see
# render_email_template above). When a business hasn't written one, the app used to
# fall back to a plain-text-only message. default_email_html() below gives every
# email type a polished, on-brand HTML look out of the box instead — a shared,
# email-client-safe shell (table-based layout, inline styles) wrapping content
# tailored to that email type. Both the real send sites and the Settings > Email
# preview button use this same function, so what you preview is what gets sent.

_EMAIL_ACCENT = '#6366f1'


def _esc(value):
    from html import escape
    return escape(str(value)) if value is not None else ''


def _email_button(url, label):
    if not url:
        return ''
    return (
        f'<div style="text-align:center;margin:28px 0 4px;">'
        f'<a href="{_esc(url)}" style="background:{_EMAIL_ACCENT};color:#ffffff;text-decoration:none;'
        f'padding:12px 30px;border-radius:8px;font-weight:600;font-size:14px;display:inline-block;">'
        f'{_esc(label)}</a></div>'
    )


def _email_shell(business, preheader, body_html):
    """Wraps inner body_html in a branded, responsive, table-based HTML email shell."""
    name = _esc(business.name or 'Notification')
    footer_bits = []
    if business.website:
        footer_bits.append(f'<a href="{_esc(business.website)}" style="color:{_EMAIL_ACCENT};text-decoration:none;">{_esc(business.website)}</a>')
    contact = business.contact_email or business.email
    if contact:
        footer_bits.append(_esc(contact))
    if business.phone:
        footer_bits.append(_esc(business.phone))
    footer_line = ' &middot; '.join(footer_bits)
    address_line = f'<div style="margin-top:4px;">{_esc(business.address)}</div>' if business.address else ''
    footer_contact_line = f'<div style="margin-top:4px;">{footer_line}</div>' if footer_line else ''

    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#f3f4f6;'
        'font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">'
        f'<span style="display:none;font-size:1px;color:#f3f4f6;line-height:1px;max-height:0;'
        f'max-width:0;opacity:0;overflow:hidden;">{_esc(preheader)}</span>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="background:#f3f4f6;padding:32px 16px;"><tr><td align="center">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;background:#ffffff;border-radius:10px;overflow:hidden;border:1px solid #e5e7eb;">'
        f'<tr><td style="padding:22px 32px;border-bottom:3px solid {_EMAIL_ACCENT};">'
        f'<span style="font-size:18px;font-weight:700;color:#111827;">{name}</span></td></tr>'
        f'<tr><td style="padding:32px;color:#1f2937;font-size:15px;line-height:1.6;">{body_html}</td></tr>'
        '<tr><td style="padding:18px 32px;background:#f9fafb;border-top:1px solid #e5e7eb;'
        f'color:#9ca3af;font-size:12px;line-height:1.6;"><div>{name}</div>{address_line}'
        f'{footer_contact_line}'
        '</td></tr></table></td></tr></table></body></html>'
    )


def default_email_html(template_key, context, business):
    """Builds the default branded HTML body for a given email type from its context
    dict (the same dict already passed to render_email_template for the custom-body
    path), so this can be used interchangeably at send time and in the Settings
    preview. context values are treated as untrusted display text and escaped.
    """
    c = {k: _esc(v) for k, v in context.items()}
    client_name = c.get('client_name', 'there')

    if template_key == 'quote':
        version = context.get('version')
        is_revision = bool(version) and str(version) != '1'
        revision_notice = (
            f'<p style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;'
            f'padding:10px 14px;color:#1e3a8a;font-size:14px;">'
            f'This is a revised quote — <strong>version {c.get("version","")}</strong>. '
            f'Please disregard any earlier version you may have received.</p>'
        ) if is_revision else ''
        valid_line = f'<p>This quote is valid until <strong>{c["valid_until"]}</strong>.</p>' if context.get('valid_until') else ''
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Your quote is ready</h2>'
            f'<p>Hi {client_name},</p>'
            f'{revision_notice}'
            f'<p>Please find attached quote <strong>{c.get("document_number","")}</strong> '
            f'for <strong>${c.get("total","")}</strong>.</p>'
            f'{valid_line}'
            f'{_email_button(context.get("upload_link"), "View & Sign Quote")}'
        )
        subject_number = c.get("document_number","")
        if is_revision and f'v{c.get("version","")}' not in subject_number:
            subject_number = f'{subject_number} (v{c.get("version","")})'
        return _email_shell(business, f'Quote {subject_number} — ${c.get("total","")}', body)

    if template_key == 'invoice':
        version = context.get('version')
        is_revision = bool(version) and str(version) != '1'
        revision_notice = (
            f'<p style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;'
            f'padding:10px 14px;color:#1e3a8a;font-size:14px;">'
            f'This is a revised invoice — <strong>version {c.get("version","")}</strong>. '
            f'Please disregard any earlier version you may have received.</p>'
        ) if is_revision else ''
        due_line = f'<p>Payment is due by <strong>{c["due_date"]}</strong>.</p>' if context.get('due_date') else ''
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Invoice from {c.get("business_name","")}</h2>'
            f'<p>Hi {client_name},</p>'
            f'{revision_notice}'
            f'<p>Please find attached invoice <strong>{c.get("document_number","")}</strong> '
            f'for <strong>${c.get("total","")}</strong>.</p>'
            f'{due_line}'
            f'{_email_button(context.get("pay_link"), "Pay Now")}'
        )
        subject_number = c.get("document_number","")
        if is_revision and f'v{c.get("version","")}' not in subject_number:
            subject_number = f'{subject_number} (v{c.get("version","")})'
        return _email_shell(business, f'Invoice {subject_number} — ${c.get("total","")}', body)

    if template_key == 'job_complete':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Your order is ready 🎉</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>Good news — your order <strong>{c.get("document_number","")}</strong> '
            f'({c.get("job_title","")}) is complete.</p>'
        )
        from app.shipping import shipping_email_block
        body += shipping_email_block(context)
        return _email_shell(business, f'Order {c.get("document_number","")} is ready', body)

    if template_key == 'invoice_reminder':
        # Scheduled reminders (app/invoice_reminders.py) — quotes the balance still
        # owing, not the invoice total, since deposits/part payments may be in.
        overdue, until = context.get('days_overdue'), context.get('days_until_due')
        if overdue and str(overdue) != '0':
            when = f'was due on <strong>{c.get("due_date","")}</strong> and is now <strong>{c["days_overdue"]} day{"s" if str(overdue) != "1" else ""} overdue</strong>'
        elif until and str(until) != '0':
            when = f'is due on <strong>{c.get("due_date","")}</strong> (in {c["days_until_due"]} day{"s" if str(until) != "1" else ""})'
        else:
            when = f'is due <strong>today</strong> ({c.get("due_date","")})'
        paid_line = (
            f'<p style="color:#6b7280;font-size:14px;">Invoice total ${c.get("total","")}, '
            f'${c["amount_paid"]} already received — thank you.</p>'
        ) if context.get('amount_paid') else ''
        message = ''.join(
            f'<p>{_esc(para).replace(chr(10), "<br>")}</p>'
            for para in str(context.get('message') or '').replace('\r\n', '\n').split('\n\n') if para.strip()
        )
        link = context.get('invoice_link')
        link_line = (
            f'<p style="font-size:13px;color:#6b7280;">Or open your invoice here: '
            f'<a href="{_esc(link)}">{_esc(link)}</a></p>'
        ) if link else ''
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Payment reminder</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>Just a reminder that invoice <strong>{c.get("document_number","")}</strong> {when}.</p>'
            f'<p style="font-size:18px;margin:16px 0;">Amount owing: <strong>${c.get("balance_due","")}</strong></p>'
            f'{paid_line}'
            f'{message}'
            f'<p>A copy of the invoice is attached. If you\u2019ve already paid, please ignore this email.</p>'
            f'{_email_button(link, "View & Pay Invoice")}'
            f'{link_line}'
        )
        return _email_shell(business, f'Payment reminder — {c.get("document_number","")} — ${c.get("balance_due","")} owing', body)

    if template_key == 'overdue_reminder':
        days = context.get('days_overdue')
        overdue_line = (
            f'is now <strong>{c["days_overdue"]} day{"s" if str(days) != "1" else ""} overdue</strong>'
            if days and str(days) != '0' else f'is due on <strong>{c.get("due_date","")}</strong>'
        )
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Payment Reminder</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>This is a friendly reminder that invoice <strong>{c.get("document_number","")}</strong> '
            f'for <strong>${c.get("total","")}</strong> {overdue_line}.</p>'
            f'<p>The invoice is attached again for your convenience.</p>'
            f'{_email_button(context.get("pay_link"), "Pay Now")}'
        )
        return _email_shell(business, f'Payment reminder — {c.get("document_number","")}', body)

    if template_key == 'contact_notification':
        mailto = f'mailto:{context.get("contact_email", "")}'
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">New contact form message</h2>'
            f'<p><strong>{c.get("contact_name","")}</strong> ({c.get("contact_email","")}) wrote:</p>'
            f'<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;'
            f'white-space:pre-wrap;">{c.get("message","")}</div>'
            f'{_email_button(mailto, "Reply")}'
        )
        return _email_shell(business, f'New message from {c.get("contact_name","")}', body)

    if template_key == 'order_confirmation':
        rows = context.get('estimate_lines') or []
        estimate_block = ''
        if context.get('estimate'):
            row_html = ''.join(
                f'<tr><td style="padding:4px 0;">{_esc(name)}</td>'
                f'<td style="padding:4px 0 4px 12px;color:#6b7280;">{_esc(fil)}</td>'
                f'<td style="padding:4px 0 4px 12px;text-align:right;">≈{float(g):.0f} g</td></tr>'
                for name, fil, g in rows)
            estimate_block = (
                f'<div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;padding:14px 16px;margin:16px 0;">'
                f'<p style="margin:0 0 6px;font-weight:600;">Rough estimate: {c.get("estimate","")}</p>'
                + (f'<table style="width:100%;border-collapse:collapse;font-size:14px;">{row_html}</table>' if row_html else '')
                + '<p style="margin:8px 0 0;color:#6b7280;font-size:13px;">This was worked out automatically from your '
                  'files and is a ballpark only — your quote may be higher or lower once we\u2019ve checked the model.</p></div>'
            )
        summary = (f'<p style="color:#4b5563;">{c.get("summary","")}</p>' if context.get('summary') else '')
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">We\u2019ve got your order</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>Thanks for your order — your reference number is <strong>{c.get("document_number","")}</strong>. '
            f'We\u2019ll review it and send you a quote shortly.</p>'
            f'{summary}{estimate_block}'
            f'<p>You can check on it any time using your reference number and email address.</p>'
            f'{_email_button(context.get("track_link"), "Track your order")}'
        )
        return _email_shell(business, f'Order {c.get("document_number","")} received', body)

    if template_key == 'signed_quote_notification' and context.get('accepted_by'):
        # Same switch and template as a signed upload, worded for an online acceptance.
        version = f' (v{c.get("version","")})' if context.get('version') else ''
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">✅ Quote accepted online</h2>'
            f'<p>Quote <strong>{c.get("document_number","")}</strong>{version} (${c.get("total","")}) was '
            f'accepted online by <strong>{c.get("accepted_by","")}</strong> for {client_name}.</p>'
            f'<p style="color:#6b7280;font-size:13px;">Accepted {c.get("uploaded_at","")}</p>'
            f'{_email_button(context.get("dashboard_link"), "Open the quote")}'
        )
        return _email_shell(business, f'Quote {c.get("document_number","")} accepted online', body)

    if template_key == 'quote_accepted':
        version = f' (version {c.get("version","")})' if context.get('version') else ''
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Thanks — your quote is accepted</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>This confirms that quote <strong>{c.get("document_number","")}</strong>{version} for '
            f'<strong>${c.get("total","")}</strong> was accepted online by {c.get("accepted_by","")} '
            f'on {c.get("accepted_at","")}.</p>'
            f'<p>We\u2019ll be in touch shortly about next steps.</p>'
            f'{_email_button(context.get("quote_link"), "View your quote")}'
        )
        return _email_shell(business, f'Quote {c.get("document_number","")} accepted', body)

    if template_key == 'signed_quote_notification':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">✍️ Signed quote received</h2>'
            f'<p><strong>{client_name}</strong> uploaded a signed copy of quote '
            f'<strong>{c.get("document_number","")}</strong> (${c.get("total","")}).</p>'
            f'<p style="color:#6b7280;font-size:13px;">Uploaded {c.get("uploaded_at","")}'
            f'{" · " + c.get("note","") if context.get("note") else ""}</p>'
            f'{_email_button(context.get("dashboard_link"), "Open the quote")}'
        )
        return _email_shell(business, f'Signed quote {c.get("document_number","")} received', body)

    if template_key == 'feedback_notification':
        stars = '★' * int(context.get('rating') or 0) + '☆' * (5 - int(context.get('rating') or 0))
        quote_block = (
            f'<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;'
            f'white-space:pre-wrap;">{c.get("comments","")}</div>' if context.get('comments') else '')
        improve = (f'<p style="margin-top:12px;"><strong>Could improve:</strong> {c.get("improvements","")}</p>'
                   if context.get('improvements') else '')
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">New feedback</h2>'
            f'<p><strong>{client_name}</strong> rated {c.get("about","their order")}:</p>'
            f'<p style="font-size:22px;color:#f59e0b;letter-spacing:2px;margin:8px 0;">{stars}</p>'
            f'<p style="color:#6b7280;font-size:13px;">Would recommend: {c.get("recommend","—")}'
            f'{" · OK to use as a testimonial" if context.get("testimonial_ok") else ""}</p>'
            f'{quote_block}{improve}'
            f'{_email_button(context.get("dashboard_link"), "View feedback")}'
        )
        return _email_shell(business, f'New feedback — {context.get("rating") or "?"}/5', body)

    if template_key == 'part_payment_notification':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">💳 Payment received</h2>'
            f'<p><strong>{client_name}</strong> paid <strong>${c.get("amount","")}</strong> by card towards '
            f'invoice <strong>{c.get("document_number","")}</strong>.</p>'
            f'<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;">'
            f'Paid so far: <strong>${c.get("paid_to_date","")}</strong> of ${c.get("total","")}<br>'
            f'Balance due: <strong>${c.get("balance","")}</strong></div>'
            f'{_email_button(context.get("dashboard_link"), "View invoice")}'
        )
        return _email_shell(business, f'Payment received on {c.get("document_number","")}', body)

    if template_key == 'order_notification':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">New order request</h2>'
            f'<p>Reference <strong>{c.get("document_number","")}</strong> from '
            f'<strong>{c.get("contact_name","")}</strong> ({c.get("contact_email","")}).</p>'
            f'<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;">'
            f'{c.get("summary","")}</div>'
            f'{_email_button(context.get("dashboard_link"), "Review in Dashboard")}'
        )
        return _email_shell(business, f'New order request — {c.get("document_number","")}', body)

    if template_key == 'invoice_paid_notification':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">💰 Invoice Paid</h2>'
            f'<p><strong>{client_name}</strong> just paid invoice <strong>{c.get("document_number","")}</strong> '
            f'for <strong>${c.get("total","")}</strong> via Stripe.</p>'
            f'<p style="color:#6b7280;font-size:13px;">Paid at {c.get("paid_at","")}</p>'
            f'{_email_button(context.get("dashboard_link"), "View Invoice")}'
        )
        return _email_shell(business, f'Invoice {c.get("document_number","")} paid — ${c.get("total","")}', body)

    if template_key == 'feedback_survey':
        doc_num = context.get('document_number')
        job_title = context.get('job_title')
        if doc_num:
            detail = f' <strong>{c.get("document_number","")}</strong>'
            if job_title:
                detail += f' ({c.get("job_title","")})'
            order_line = f'<p>We\u2019d love to hear how your order{detail} went. It only takes a minute.</p>'
            preheader = f'How did we do? — {c.get("document_number","")}'
        else:
            order_line = '<p>We\u2019d love to hear about your recent experience with us. It only takes a minute.</p>'
            preheader = 'How did we do?'
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">How did we do?</h2>'
            f'<p>Hi {client_name},</p>'
            f'{order_line}'
            f'{_email_button(context.get("survey_url"), "Leave Feedback")}'
        )
        return _email_shell(business, preheader, body)

    if template_key == 'portal_sign_in':
        body = (
            f'<h2 style="margin:0 0 16px;color:#111827;">Sign in to your account</h2>'
            f'<p>Hi {client_name},</p>'
            f'<p>Use the button below to sign in to your {c.get("business_name","")} account. '
            f'The link works once and expires in {c.get("expires_minutes","30")} minutes.</p>'
            f'{_email_button(context.get("sign_in_link"), "Sign in")}'
            + (f'<p style="margin:20px 0 6px;">Or enter this code on the sign-in page:</p>'
               f'<p style="margin:0 0 8px;font-size:28px;font-weight:700;letter-spacing:6px;color:#111827;">'
               f'{escape(context.get("sign_in_code") or "")}</p>' if context.get('sign_in_code') else '')
            + f'<p style="color:#6b7280;font-size:13px;margin-top:24px;">If you didn\u2019t ask to sign in, '
            f'you can ignore this email \u2014 nobody can get into your account without this link or code.</p>'
        )
        return _email_shell(business, f'Your sign-in link for {c.get("business_name","")}', body)

    return _email_shell(business, '', '<p>Notification</p>')


def verify_turnstile(secret_key, token, remote_ip=None):
    """Verify a Cloudflare Turnstile token server-side. Returns True/False — fails
    closed (False) on any network or parsing error rather than raising, so a broken
    connection to Cloudflare blocks the submission instead of silently letting it through.
    """
    if not secret_key or not token:
        return False
    from urllib import request as urllib_request, parse as urllib_parse, error as urllib_error
    import json as _json

    data = {'secret': secret_key, 'response': token}
    if remote_ip:
        data['remoteip'] = remote_ip
    try:
        req = urllib_request.Request(
            'https://challenges.cloudflare.com/turnstile/v0/siteverify',
            data=urllib_parse.urlencode(data).encode('utf-8'),
            method='POST',
        )
        with urllib_request.urlopen(req, timeout=10) as resp:
            result = _json.loads(resp.read().decode('utf-8'))
        return bool(result.get('success'))
    except (urllib_error.URLError, ValueError, OSError):
        return False


class EmailNotConfiguredError(Exception):
    """Raised when a business has not set up SMTP details."""


def _smtp_send(business, msg):
    if not business.smtp_host or not business.smtp_username or not business.smtp_password:
        raise EmailNotConfiguredError(
            'Email is not configured yet. Add your SMTP details under Settings → Email.'
        )
    port = business.smtp_port or 587
    with smtplib.SMTP(business.smtp_host, port, timeout=20) as server:
        server.ehlo()
        if port != 465:
            server.starttls()
            server.ehlo()
        server.login(business.smtp_username, business.smtp_password)
        server.send_message(msg)


def _build_email_message(business, to_email, subject, body_text, html_body=None):
    if not to_email:
        raise EmailNotConfiguredError('No recipient email address on file.')
    from_email = business.smtp_from_email or business.smtp_username
    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = f'{business.name} <{from_email}>' if business.name else from_email
    msg['To'] = to_email
    msg.set_content(body_text)
    if html_body:
        msg.add_alternative(html_body, subtype='html')
    return msg


def send_document_email(business, to_email, subject, body_text, pdf_bytes, filename, html_body=None):
    """Send an email with a PDF attachment using the business's configured SMTP server.

    If html_body is given, the email is sent as multipart/alternative (plain text +
    HTML) so it renders nicely in HTML-capable clients while still degrading to the
    plain-text version elsewhere. Raises EmailNotConfiguredError if SMTP hasn't been
    set up, or smtplib exceptions if the send itself fails (bad credentials,
    unreachable host, etc.) so callers can show the user an accurate error instead of
    a false "sent" message.
    """
    msg = _build_email_message(business, to_email, subject, body_text, html_body)
    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=filename)
    _smtp_send(business, msg)


def send_plain_email(business, to_email, subject, body_text, html_body=None):
    """Send a plain notification email (no attachment) — used for order-status
    notifications and the public contact form.
    """
    msg = _build_email_message(business, to_email, subject, body_text, html_body)
    _smtp_send(business, msg)


# Owner notifications that can be switched off in Settings -> Email.
# (event key, BusinessSettings flag, label shown in Settings)
OWNER_NOTIFICATIONS = (
    ('new_order', 'notify_new_order', 'A new order request comes in'),
    ('contact', 'notify_contact', 'Someone sends a message through the contact form'),
    ('signed_quote', 'notify_signed_quote', 'A customer uploads a signed quote'),
    ('feedback', 'notify_feedback', 'A customer answers a feedback survey'),
    ('payments', 'notify_payments', 'A customer pays online — deposits, part payments and full payments'),
    ('customer_message', 'notify_customer_message', 'A customer sends a message about their order'),
)
_OWNER_FLAGS = {event: flag for event, flag, _ in OWNER_NOTIFICATIONS}

# Attach uploaded files to owner emails only when they're small enough not to bounce.
MAX_NOTIFICATION_ATTACHMENT_BYTES = 8 * 1024 * 1024


def owner_wants(business, event):
    """True unless the owner switched this notification off (NULL counts as on)."""
    flag = _OWNER_FLAGS.get(event)
    return flag is None or getattr(business, flag, None) is not False


def notify_admin_new_submission(business, subject, body_text, html_body=None, event=None, attachment=None):
    """Email the business owner about something a customer did (new order, enquiry,
    signed quote, feedback, payment...). Skipped if `event` is switched off in
    Settings. `attachment` is an optional (bytes, filename, mime type) tuple.
    Best-effort — the caller should swallow failures so a broken SMTP config never
    blocks the customer's submission from completing.
    """
    if event and not owner_wants(business, event):
        return False
    target = business.contact_email or business.smtp_from_email
    if not target:
        return False
    msg = _build_email_message(business, target, subject, body_text, html_body)
    if attachment:
        data, filename, mimetype = attachment
        maintype, _, subtype = (mimetype or 'application/octet-stream').partition('/')
        msg.add_attachment(data, maintype=maintype, subtype=subtype or 'octet-stream', filename=filename)
    _smtp_send(business, msg)
    return True


# --- File upload storage -----------------------------------------------------------

ALLOWED_SIGNED_COPY_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg'}
ALLOWED_ORDER_FILE_EXTENSIONS = {
    'stl', '3mf', 'obj', 'step', 'stp', 'gcode', 'zip',
    'png', 'jpg', 'jpeg', 'pdf',
}
MAX_UPLOAD_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB


def _uploads_subdir(name):
    from flask import current_app
    path = os.path.join(current_app.root_path, 'uploads', name)
    os.makedirs(path, exist_ok=True)
    return path


def signed_uploads_dir():
    return _uploads_subdir('signed_quotes')


def order_uploads_dir():
    return _uploads_subdir('order_files')


# Job working files can be broader than customer order uploads — staff attach source
# files, slicer profiles, reference photos, etc. while working the job.
ALLOWED_JOB_FILE_EXTENSIONS = ALLOWED_ORDER_FILE_EXTENSIONS | {
    'txt', 'csv', 'ini', 'json', 'blend', 'skp', 'f3d', 'iges', 'igs', 'dxf',
}


def job_uploads_dir():
    return _uploads_subdir('job_files')


def document_versions_dir():
    return _uploads_subdir('document_versions')


def save_job_file(job, file_storage, uploaded_by=None):
    """Save a staff-uploaded FileStorage against a job and return the new JobFile
    row, or None if the file was empty/disallowed/oversized. Mirrors the validation
    used for public order uploads (_save_uploaded_files in public.py)."""
    import secrets as _secrets
    from werkzeug.utils import secure_filename
    from app.models import JobFile

    if not file_storage or not file_storage.filename:
        return None
    ext = file_storage.filename.rsplit('.', 1)[-1].lower() if '.' in file_storage.filename else ''
    if ext not in ALLOWED_JOB_FILE_EXTENSIONS:
        return None

    pos = file_storage.stream.tell()
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(pos)
    if size > MAX_UPLOAD_SIZE_BYTES:
        return None

    target_dir = os.path.join(job_uploads_dir(), job.job_number or f'JOB-{job.id:04d}')
    os.makedirs(target_dir, exist_ok=True)
    safe_name = secure_filename(file_storage.filename) or 'file'
    stored_name = f'{_secrets.token_hex(6)}_{safe_name}'
    file_storage.save(os.path.join(target_dir, stored_name))

    job_file = JobFile(
        job_id=job.id, stored_filename=stored_name,
        original_filename=file_storage.filename, size_bytes=size,
        uploaded_by=uploaded_by,
    )
    from app import db
    db.session.add(job_file)
    db.session.commit()
    return job_file


def save_document_version(entity_type, entity, pdf_bytes, created_by=None):
    """Snapshot a Quote/Invoice's current rendered PDF to disk under the version
    label it's about to be superseded from, so it stays downloadable after the
    document moves on to the next revision. Returns the new DocumentVersion row.
    """
    import secrets as _secrets
    from app.models import DocumentVersion

    target_dir = document_versions_dir()
    os.makedirs(target_dir, exist_ok=True)
    stored_name = f'{entity_type}-{entity.id}-{_secrets.token_hex(6)}.pdf'
    with open(os.path.join(target_dir, stored_name), 'wb') as f:
        f.write(pdf_bytes)

    version = DocumentVersion(
        entity_type=entity_type, entity_id=entity.id,
        version_label=entity.version or '1', stored_filename=stored_name,
        total=entity.total, created_by=created_by,
    )
    from app import db
    db.session.add(version)
    db.session.commit()
    return version


# --- Job status notifications -------------------------------------------------------

def job_should_notify(job):
    """A job's customer gets notified on completion if they opted in on the order form
    (or the quote's signed-copy upload page), OR if the business manually enabled it
    on the related invoice for jobs that didn't come through the public form.
    """
    if job.notify_me:
        return True
    if job.quote_id:
        invoice = Invoice.query.filter_by(quote_id=job.quote_id).first()
        if invoice and invoice.notify_me:
            return True
    return False


def send_job_complete_notification(job, business):
    """Emails the customer that their job is finished. Idempotent — only sends once per
    job (tracked via notify_sent_at) even if the status flips back and forth later.
    """
    if job.notify_sent_at:
        return False
    if not job.client or not job.client.email:
        return False

    default_subject = f'Your order {job.client_number} is ready — {business.name or ""}'.strip()
    context = {
        'client_name': job.client.name, 'business_name': business.name or '',
        'document_number': job.client_number, 'job_title': job.title or '',
    }
    from app.shipping import shipping_context
    context.update(shipping_context(job))
    subject = render_email_template(business.job_complete_email_subject, context) or default_subject
    custom_html = render_email_template(business.job_complete_email_body_html, context, escape_html=True)
    html_body = custom_html or default_email_html('job_complete', context, business)
    body = html_to_text(html_body)

    send_plain_email(business, job.client.email, subject, body, html_body=html_body)
    from app import db
    job.notify_sent_at = datetime.utcnow()
    db.session.commit()
    return True


# --- Feedback surveys ----------------------------------------------------------------

def get_or_create_job_survey(job):
    """Returns the job's in-progress (unresponded) FeedbackSurvey if one exists, so
    re-sending the survey re-uses the same link rather than minting a new one every
    time. Once a client has responded, the next send starts a fresh survey instead.
    """
    from app import db
    existing = FeedbackSurvey.query.filter_by(job_id=job.id, responded_at=None).first()
    if existing:
        return existing
    survey = FeedbackSurvey(
        job_id=job.id, client_id=job.client_id, quote_id=job.quote_id,
        respondent_name=job.client.name if job.client else None,
        respondent_email=job.client.email if job.client else None,
    )
    db.session.add(survey)
    db.session.commit()
    return survey


def send_feedback_survey_email(job, business=None, to_email=None):
    """Emails the job's client (or an override address) a link to the public
    feedback survey. Raises ValueError if there's no client email on file and no
    override was given, EmailNotConfiguredError if SMTP isn't set up. Returns the
    FeedbackSurvey row on success.
    """
    from flask import url_for
    from app import db

    business = business or get_business_settings()
    to_email = (to_email or '').strip() or (job.client.email if job.client else None)
    if not to_email:
        raise ValueError('This client has no email address on file.')

    survey = get_or_create_job_survey(job)
    survey_url = url_for('public.feedback_survey', token=survey.token, _external=True)

    subject = f'How did we do? — {job.client_number} from {business.name or "us"}'
    context = {
        'client_name': job.client.name if job.client else '', 'business_name': business.name or '',
        'document_number': job.client_number, 'job_title': job.title or '',
        'survey_url': survey_url,
    }
    html_body = default_email_html('feedback_survey', context, business)
    body = html_to_text(html_body)

    send_plain_email(business, to_email, subject, body, html_body=html_body)
    survey.sent_at = datetime.utcnow()
    db.session.commit()
    return survey


def send_feedback_link_email(survey, to_email, business=None):
    """Emails a standalone (not job-linked) feedback survey link to an arbitrary
    address the user typed in \u2014 for purchases that never went through a job/quote,
    e.g. a walk-in or marketplace sale. Raises EmailNotConfiguredError if SMTP isn't
    set up.
    """
    from flask import url_for
    from app import db

    business = business or get_business_settings()
    survey_url = url_for('public.feedback_survey', token=survey.token, _external=True)

    subject = f'We\u2019d love your feedback \u2014 {business.name or "us"}'
    context = {'business_name': business.name or '', 'survey_url': survey_url}
    html_body = default_email_html('feedback_survey', context, business)
    body = html_to_text(html_body)

    send_plain_email(business, to_email, subject, body, html_body=html_body)
    survey.sent_at = datetime.utcnow()
    db.session.commit()
    return survey


# --- Public order tracking -----------------------------------------------------------

class TrackableOrder:
    """Lightweight, read-only view of a pipeline chain for the public tracking page.
    Built from whichever record (Request, Quote, Job, or Invoice) actually matched
    the reference number the customer typed in — so tracking works even for orders
    that started life as a quote and never had a public Request (e.g. staff-created
    quotes for walk-ins/phone orders)."""

    def __init__(self, client_number, title, tracking_status, created_at, source=None, job=None):
        self.client_number = client_number
        self.title = title
        self.tracking_status = tracking_status
        self.created_at = created_at
        # The Request or Quote that matched — used for shipping details and the
        # message thread (app/messages.py). None for hand-built instances.
        self.source = source
        self.job = job  # the job behind tracking_status, if any (for live progress)

    @property
    def jobs(self):
        src = self.source
        quote = getattr(src, 'quote', None) if src is not None and hasattr(src, 'request_number') else src
        return [j for j in (getattr(quote, 'jobs', None) or []) if not j.archived]

    @property
    def shipments(self):
        """Jobs with shipping details to show the customer."""
        return [j for j in self.jobs if j.has_shipping_info]

    @property
    def live_progress(self):
        """'Printing — 64%, about 2 h left' while the job is live on a Bambu printer
        (see app/bambu.py), else None."""
        if self.job is None:
            return None
        from app.bambu import customer_progress
        return customer_progress(self.job)

    @property
    def live_percent(self):
        if not self.live_progress:
            return None
        status = self.job.printer.live_status
        return status.percent if status else None


def _tracking_status_for_quote(quote):
    """Same status ladder as Request.tracking_status, but starting from the quote
    itself rather than requiring an originating Request."""
    if quote.archived:
        return 'Archived'
    if quote.jobs:
        return quote.jobs[0].status
    if quote.status in ('Sent', 'Draft'):
        return 'Quote Sent' if quote.status == 'Sent' else 'Received'
    if quote.status == 'Invoiced':
        # An invoice was generated from this quote, but if every invoice tied to
        # it is still sitting in Draft, none has actually gone out to the
        # customer yet — showing "Invoiced" here would leak an internal stage
        # before it's real to them.
        if quote.invoices and all(inv.status == 'Draft' for inv in quote.invoices):
            return 'Accepted'
    return quote.status


def find_trackable_order(order_number, verify_method, contact_value):
    """Looks up a customer's order by reference number for the public /track page,
    verifying it against the client's email or phone on file. Checks Request first
    (the original public-form pipeline), then falls back to Quote directly so
    quotes staff created by hand — with no originating Request — are trackable too.
    Returns a TrackableOrder, or None if nothing matched / contact didn't verify.
    """
    from app.models import Request as OrderRequest, Quote

    if not order_number:
        return None

    def _contact_matches(client):
        if not client or not contact_value:
            return False
        if verify_method == 'phone':
            stored = (client.phone or '').strip().lower()
            digits = re.sub(r'\D', '', contact_value)
            return bool(stored) and re.sub(r'\D', '', stored) == digits
        stored = (client.email or '').strip().lower()
        return stored == contact_value

    req = OrderRequest.query.filter(OrderRequest.reference_number.ilike(order_number)).first()
    if req and _contact_matches(req.client):
        job = req.quote.jobs[0] if req.status == 'Converted' and req.quote and req.quote.jobs else None
        return TrackableOrder(req.client_number, req.title, req.tracking_status, req.created_at, source=req, job=job)

    quote = Quote.query.filter(Quote.reference_number.ilike(order_number)).first()
    if quote and _contact_matches(quote.client):
        title = f'Order for {quote.client.name}' if quote.client else 'Order'
        return TrackableOrder(
            quote.client_number, title, _tracking_status_for_quote(quote), quote.created_at,
            source=quote,
            job=quote.jobs[0] if quote.jobs and not quote.archived else None,
        )

    return None
