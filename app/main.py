from datetime import datetime
import json
import os
import re

from flask import Blueprint, request, redirect, url_for, flash, send_file, abort, jsonify
from flask_login import login_required

from app import db
from app.models import (
    Client, Quote, QuoteItem, Filament, Invoice, InvoiceItem, Job, BusinessSettings, Request,
    JobFile, DocumentVersion,
)
from app.note_fields import NOTE_FIELDS
from app.helpers import (
    calculate_line_price, recalculate_quote_total, recalculate_invoice_total,
    generate_quote_number, generate_invoice_number, generate_job_number, generate_reference_number,
    copy_quote_items_to_invoice, get_business_settings, default_due_date,
    send_document_email, EmailNotConfiguredError,
    parse_payment_methods_and_surcharges, compute_marked_items,
    generate_upload_token, render_email_template, html_to_text,
    signed_uploads_dir, job_should_notify, send_job_complete_notification,
    order_uploads_dir, log_audit, render_template,
    send_feedback_survey_email, default_email_html,
    get_reference_chain, reference_chain_type_key, find_reference_number_conflicts,
    job_uploads_dir, save_job_file, document_versions_dir, save_document_version,
)
from app.pdf_utils import build_pdf, build_payment_details, build_packing_slip_pdf
from app.inventory import (
    deduct_filament_for_job, restore_filament_for_job, describe_deduction, low_stock_filaments,
)
from app.job_schedule import parse_due_date, due_soon_jobs, assign_to_printer
from app.stripe_checkout import stripe_ready
from app import discounts as discount_codes

main_bp = Blueprint('main', __name__, url_prefix='/dash')


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return None


def _safe_filename_part(value):
    return re.sub(r'[^A-Za-z0-9_.-]+', '-', value or '').strip('-')


def _safe_join(directory, filename):
    """Join `directory` and a user-supplied `filename`, returning None if the
    resolved path would escape `directory` (e.g. via `../` segments or an absolute
    path). Prevents path traversal on the authenticated file-download routes.
    """
    directory = os.path.abspath(directory)
    candidate = os.path.abspath(os.path.join(directory, filename))
    if os.path.commonpath([directory, candidate]) != directory:
        return None
    return candidate


def _item_fields_from_form(form, business):
    """Parse a line-item form into (field_dict, unit_price), handling all three item types:
    'print' (filament weight + hardware + print time), 'flat' (qty x price), and
    'hourly' (hours x rate) — e.g. design services or per-item hardware like bolts.
    """
    item_type = form.get('item_type', 'print')
    if item_type not in ('print', 'flat', 'hourly'):
        item_type = 'print'

    filament = Filament.query.get(form.get('filament_id')) if item_type == 'print' else None

    if item_type == 'print':
        weight_g = float(form.get('weight_g', 0) or 0)
        hardware_cost = float(form.get('hardware_cost', 0) or 0)
        print_time_hours = float(form.get('print_time_hours', 0) or 0)
        quantity = 1.0
        rate = 0.0
    else:
        weight_g = 0.0
        hardware_cost = 0.0
        print_time_hours = 0.0
        quantity = float(form.get('quantity', 1) or 0)
        rate = float(form.get('rate', 0) or 0)

    unit_price = calculate_line_price(
        item_type, filament, weight_g, hardware_cost, print_time_hours,
        business.hourly_rate or 0, quantity, rate,
    )

    fields = {
        'description': form.get('description') or ('Print job' if item_type == 'print' else 'Item'),
        'item_type': item_type,
        'weight_g': weight_g,
        'filament_id': filament.id if filament else None,
        'hardware_cost': hardware_cost,
        'print_time_hours': print_time_hours,
        'quantity': quantity,
        'rate': rate,
        'unit_price': unit_price,
    }
    return fields


def _items_and_totals_for_pdf(doc):
    """Build the (items, subtotal, markup_percent_shown, markup_amount_shown) used for
    PDF rendering. If show_markup_to_client is off, the markup is baked invisibly into
    each line's displayed amount so the numbers still add up without revealing it. If
    it's on, items show their raw price and an explicit 'Markup' line is added.
    """
    display_amounts, marked_subtotal = compute_marked_items(doc.items, doc.markup_percent)
    show_markup = bool(doc.show_markup_to_client and doc.markup_percent)
    if show_markup:
        items = [{'description': it.description, 'detail': it.detail_line, 'line_total': it.unit_price}
                 for it in doc.items]
        raw_subtotal = sum(it.unit_price for it in doc.items)
        markup_amount = round(marked_subtotal - raw_subtotal, 2)
        subtotal = raw_subtotal
    else:
        items = [{'description': it.description, 'detail': it.detail_line, 'line_total': amt}
                 for it, amt in zip(doc.items, display_amounts)]
        subtotal = marked_subtotal
        markup_amount = 0
    return items, subtotal, (doc.markup_percent if show_markup else 0), markup_amount


def _surcharge_notes(doc):
    """When more than one payment method is offered, the surcharge isn't baked into a
    single total (since it depends on how the client ends up paying) — instead list
    each method's surcharge as an advisory note on the PDF.
    """
    methods = [m.strip() for m in (doc.payment_method or '').split(',') if m.strip()]
    if len(methods) <= 1:
        return []
    smap = doc.surcharge_map
    notes = []
    for m in methods:
        pct = smap.get(m, 0) or 0
        notes.append(f'{m}: +{pct:.1f}% surcharge applies' if pct else f'{m}: no surcharge')
    return notes


def _quote_pdf_bytes(quote):
    business = get_business_settings()
    items, subtotal, markup_percent, markup_amount = _items_and_totals_for_pdf(quote)
    logo_path = None
    if business.logo_path:
        from flask import current_app
        logo_path = current_app.root_path + '/static/uploads/' + business.logo_path

    document_number = quote.client_number
    if quote.version:
        document_number = f'{document_number} · v{quote.version}'

    return build_pdf(
        'Quote', business, quote.client, items, quote.total,
        business.quote_footer or '',
        header_text=business.quote_header or '',
        payment_method=quote.payment_method or '',
        payment_details=build_payment_details(business),
        payment_terms=business.payment_terms or '',
        terms_of_service=business.terms_of_service or '',
        signature_enabled=quote.digital_signature_enabled,
        document_number=document_number,
        subtotal=subtotal,
        surcharge_percent=quote.surcharge_percent or 0,
        markup_percent=markup_percent,
        markup_amount=markup_amount,
        discount_label=discount_codes.discount_label(quote),
        discount_amount=quote.discount_amount,
        surcharge_notes=_surcharge_notes(quote),
        notes=quote.notes or '',
        logo_path=logo_path,
        valid_until=quote.valid_until,
        payment_terms_font_size=business.payment_terms_font_size or 9,
        tos_font_size=business.tos_font_size or 8,
        accepted_line=(
            f'Accepted online by {quote.accepted_name}, {quote.accepted_at.strftime("%d %B %Y")}'
            + (f' (v{quote.accepted_version})' if quote.accepted_version and quote.accepted_version != (quote.version or '1') else '')
        ) if quote.accepted_at else '',
    )


def _invoice_pdf_bytes(invoice):
    business = get_business_settings()
    items, subtotal, markup_percent, markup_amount = _items_and_totals_for_pdf(invoice)
    if not items:
        items = [{'description': 'Invoice total', 'detail': '—', 'line_total': invoice.total}]
        subtotal = invoice.total

    logo_path = None
    if business.logo_path:
        from flask import current_app
        logo_path = current_app.root_path + '/static/uploads/' + business.logo_path

    payment_details = build_payment_details(business)
    if stripe_ready(business) and invoice.stripe_enabled and invoice.status not in ('Paid', 'Cancelled') and invoice.pay_token:
        pay_url = url_for('public.pay_invoice', token=invoice.pay_token, _external=True)
        payment_details.append(f'Pay online now: {pay_url}')

    document_number = invoice.client_number
    if invoice.version and invoice.version != '1':
        document_number = f'{document_number} · v{invoice.version}'

    return build_pdf(
        'Invoice', business, invoice.client, items, invoice.total,
        business.invoice_footer or '',
        header_text=business.invoice_header or '',
        payment_method=invoice.payment_method or '',
        payment_details=payment_details,
        payment_terms=business.payment_terms or '',
        document_number=document_number,
        subtotal=subtotal,
        surcharge_percent=invoice.surcharge_percent or 0,
        markup_percent=markup_percent,
        markup_amount=markup_amount,
        discount_label=discount_codes.discount_label(invoice),
        discount_amount=invoice.discount_amount,
        surcharge_notes=_surcharge_notes(invoice),
        notes=invoice.notes or '',
        logo_path=logo_path,
        due_date=invoice.due_date,
        payment_terms_font_size=business.payment_terms_font_size or 9,
        tos_font_size=business.tos_font_size or 8,
        amount_paid=invoice.amount_paid if invoice.payments else None,
        balance_due=invoice.balance_due if invoice.payments else None,
    )


def send_invoice_reminder(invoice, business=None):
    """Send (or re-send) a payment reminder email for a single invoice, with the
    invoice PDF re-attached. Shared by the manual "Send Reminder" button on the
    invoice page and the automated `flask send-overdue-reminders` CLI command, so
    both use the same subject/body customization and the same
    Invoice.last_reminder_sent_at bookkeeping.

    Raises EmailNotConfiguredError if SMTP isn't set up, or ValueError if the
    client has no email on file. Returns True on success.
    """
    business = business or get_business_settings()
    if not invoice.client or not invoice.client.email:
        raise ValueError('This client has no email address on file.')

    pdf = _invoice_pdf_bytes(invoice)
    days_overdue = (datetime.utcnow().date() - invoice.due_date).days if invoice.due_date else 0

    default_subject = f'Payment reminder: Invoice {invoice.client_number} from {business.name or "us"}'
    context = {
        'client_name': invoice.client.name,
        'business_name': business.name or '',
        'document_number': invoice.client_number,
        'total': f'{invoice.total:,.2f}',
        'due_date': invoice.due_date.strftime('%d %B %Y') if invoice.due_date else '',
        'days_overdue': str(max(days_overdue, 0)),
    }
    if stripe_ready(business) and invoice.stripe_enabled and invoice.status not in ('Paid', 'Cancelled') and invoice.pay_token:
        context['pay_link'] = url_for('public.pay_invoice', token=invoice.pay_token, _external=True)

    subject = render_email_template(business.overdue_reminder_email_subject, context) or default_subject
    custom_html = render_email_template(business.overdue_reminder_email_body_html, context, escape_html=True)
    html_body = custom_html or default_email_html('overdue_reminder', context, business)
    body_text = html_to_text(html_body)

    send_document_email(
        business, invoice.client.email,
        subject=subject, body_text=body_text, html_body=html_body,
        pdf_bytes=pdf, filename=f'{invoice.client_number}.pdf',
    )
    invoice.last_reminder_sent_at = datetime.utcnow()
    db.session.commit()
    return True


def _job_packing_slip_bytes(job):
    business = get_business_settings()
    invoice = Invoice.query.filter_by(quote_id=job.quote_id).first() if job.quote_id else None

    logo_path = None
    if business.logo_path:
        from flask import current_app
        logo_path = current_app.root_path + '/static/uploads/' + business.logo_path

    invoice_items, invoice_subtotal, invoice_surcharge_notes = None, 0, None
    if invoice:
        invoice_items, invoice_subtotal, _markup_pct, _markup_amt = _items_and_totals_for_pdf(invoice)
        if not invoice_items:
            invoice_items = [{'description': 'Invoice total', 'detail': '—', 'line_total': invoice.total}]
            invoice_subtotal = invoice.total
        invoice_surcharge_notes = _surcharge_notes(invoice)

    return build_packing_slip_pdf(
        business, job, invoice=invoice, logo_path=logo_path,
        invoice_items=invoice_items, invoice_subtotal=invoice_subtotal,
        invoice_surcharge_notes=invoice_surcharge_notes,
    )


@main_bp.route('/jobs/<int:job_id>/packing-slip', methods=['POST'])
@login_required
def generate_job_packing_slip(job_id):
    job = Job.query.get_or_404(job_id)
    pdf = _job_packing_slip_bytes(job)
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=True, download_name=f'{job.client_number}-delivery-slip.pdf',
    )


@main_bp.route('/jobs/<int:job_id>/packing-slip/preview', methods=['GET'])
@login_required
def preview_job_packing_slip(job_id):
    """Same PDF as the download button, but rendered inline in a new tab instead of
    forcing a save-to-disk dialog — same pattern as the quote/invoice PDF previews.
    """
    job = Job.query.get_or_404(job_id)
    pdf = _job_packing_slip_bytes(job)
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=False, download_name=f'{job.client_number}-delivery-slip.pdf',
    )


# --- Warranty replacements ---------------------------------------------------------

_WARRANTY_QTY = re.compile(r'^\s*(\d{1,4})\s*[x×]\s+(.+)$', re.I)
_WARRANTY_QTY_AFTER = re.compile(r'^(.+?)\s+[x×]\s*(\d{1,4})\s*$', re.I)


def _parse_warranty_items(text):
    """One item per line, with an optional quantity: '2 x Bracket' or 'Bracket x2'."""
    items = []
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        m, m_after = _WARRANTY_QTY.match(line), _WARRANTY_QTY_AFTER.match(line)
        if m:
            qty, desc = int(m.group(1)), m.group(2).strip()
        elif m_after:
            qty, desc = int(m_after.group(2)), m_after.group(1).strip()
        else:
            qty, desc = 1, line
        items.append({'description': desc[:300], 'qty': max(1, min(qty, 9999))})
    return items[:50]


def warranty_default_items(job):
    """Pre-fills the 'items being replaced' box from the job's quote lines."""
    lines = []
    for item in (job.quote.items if job.quote else []):
        qty = item.quantity if item.item_type != 'print' else 1
        qty = int(qty) if qty and float(qty).is_integer() else 1
        lines.append(f'{qty} x {item.description}' if qty > 1 else (item.description or ''))
    return '\n'.join(l for l in lines if l) or job.title


def _warranty_slip_bytes(replacement):
    from app.pdf_utils import build_warranty_slip_pdf
    business = get_business_settings()
    logo_path = None
    if business.logo_path:
        from flask import current_app
        logo_path = current_app.root_path + '/static/uploads/' + business.logo_path
    return build_warranty_slip_pdf(business, replacement.job, replacement, logo_path=logo_path)


@main_bp.route('/jobs/<int:job_id>/warranty', methods=['POST'])
@login_required
def create_warranty_replacement(job_id):
    from app.models import WarrantyReplacement
    from app.pdf_utils import WARRANTY_REASONS, WARRANTY_ORIGINAL_PART
    job = Job.query.get_or_404(job_id)
    items = _parse_warranty_items(request.form.get('items'))
    if not items:
        flash('Add at least one item being replaced.')
        return redirect(url_for('main.job_detail', job_id=job.id) + '#warranty')
    reason = request.form.get('reason')
    if reason not in dict(WARRANTY_REASONS):
        reason = 'other'
    original_part = request.form.get('original_part')
    if original_part not in dict(WARRANTY_ORIGINAL_PART):
        original_part = None
    try:
        original_date = datetime.strptime(request.form.get('original_date', ''), '%Y-%m-%d').date()
    except ValueError:
        original_date = None
    number = max([r.number for r in job.warranty_replacements] or [0]) + 1
    replacement = WarrantyReplacement(
        job_id=job.id, number=number, items=json.dumps(items), reason=reason,
        details=(request.form.get('details') or '').strip()[:1000] or None,
        original_part=original_part, original_date=original_date,
        notes=(request.form.get('notes') or '').strip() or None,
    )
    db.session.add(replacement)
    db.session.commit()
    flash(f'Warranty replacement {replacement.reference} saved.')
    # The form posts into a new tab, so this lands straight on the slip to print.
    return redirect(url_for('main.warranty_slip', job_id=job.id, replacement_id=replacement.id))


@main_bp.route('/jobs/<int:job_id>/warranty/<int:replacement_id>/slip')
@login_required
def warranty_slip(job_id, replacement_id):
    from app.models import WarrantyReplacement
    replacement = WarrantyReplacement.query.filter_by(id=replacement_id, job_id=job_id).first_or_404()
    return send_file(
        __import__('io').BytesIO(_warranty_slip_bytes(replacement)), mimetype='application/pdf',
        as_attachment=False, download_name=f'{replacement.reference}-warranty-replacement.pdf',
    )


@main_bp.route('/jobs/<int:job_id>/warranty/<int:replacement_id>/delete', methods=['POST'])
@login_required
def delete_warranty_replacement(job_id, replacement_id):
    from app.models import WarrantyReplacement
    replacement = WarrantyReplacement.query.filter_by(id=replacement_id, job_id=job_id).first_or_404()
    ref = replacement.reference
    db.session.delete(replacement)
    db.session.commit()
    flash(f'Deleted warranty replacement {ref}.')
    return redirect(url_for('main.job_detail', job_id=job_id) + '#warranty')


@main_bp.route('/')
@login_required
def index():
    from datetime import date
    settings = get_business_settings()

    quotes = Quote.query.order_by(Quote.created_at.desc()).limit(10).all()
    invoices = Invoice.query.order_by(Invoice.created_at.desc()).limit(10).all()
    clients = Client.query.order_by(Client.created_at.desc()).limit(10).all()
    filaments = Filament.query.all()

    # Pipeline: value of quotes still awaiting a decision (not yet accepted/declined/expired)
    open_quotes = Quote.query.filter(
        Quote.archived.is_(False), Quote.status.in_(['Draft', 'Sent'])
    ).all()
    quote_pipeline_total = sum(q.total or 0 for q in open_quotes)

    # Outstanding: money owed right now, across every non-cancelled unpaid invoice
    unpaid_invoices = Invoice.query.filter(
        Invoice.archived.is_(False), Invoice.status.notin_(['Paid', 'Cancelled'])
    ).all()
    # balance_due == total for invoices with no payments; less for part-paid ones.
    outstanding_total = sum(i.balance_due for i in unpaid_invoices)
    overdue_count = sum(1 for i in unpaid_invoices if i.is_overdue)
    overdue_total = sum(i.balance_due for i in unpaid_invoices if i.is_overdue)

    # Revenue: paid invoices, by when they were actually paid (not when created/sent) —
    # paid_at is set by both the manual status-change path and the Stripe webhook.
    today = date.today()
    month_start = today.replace(day=1)
    paid_this_month = Invoice.query.filter(
        Invoice.status == 'Paid', Invoice.paid_at.isnot(None),
        Invoice.paid_at >= month_start,
    ).all()
    revenue_this_month = sum(i.total or 0 for i in paid_this_month)

    year_start = today.replace(month=1, day=1)
    paid_this_year = Invoice.query.filter(
        Invoice.status == 'Paid', Invoice.paid_at.isnot(None),
        Invoice.paid_at >= year_start,
    ).all()
    revenue_this_year = sum(i.total or 0 for i in paid_this_year)

    return render_template(
        'index.html', settings=settings, quotes=quotes,
        invoices=invoices, clients=clients, filament_count=len(filaments),
        quote_pipeline_total=quote_pipeline_total, open_quotes_count=len(open_quotes),
        outstanding_total=outstanding_total, overdue_count=overdue_count,
        overdue_total=overdue_total, revenue_this_month=revenue_this_month,
        revenue_this_year=revenue_this_year,
        low_stock=low_stock_filaments(settings.low_stock_threshold_g),
        low_stock_threshold=settings.low_stock_threshold_g if settings.low_stock_threshold_g is not None else 200,
        due_soon=due_soon_jobs(today),
    )


@main_bp.route('/quotes', methods=['GET'])
@login_required
def quotes():
    show_archived = request.args.get('archived') == '1'
    q = (request.args.get('q') or '').strip()
    query = Quote.query.join(Client, isouter=True)
    if not show_archived:
        query = query.filter(Quote.archived.is_(False))
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Quote.quote_number.ilike(like), Quote.reference_number.ilike(like), Client.name.ilike(like)))
    quotes = query.order_by(Quote.created_at.desc()).all()
    return render_template('quotes.html', quotes=quotes, show_archived=show_archived, q=q)


@main_bp.route('/quotes/new', methods=['GET', 'POST'])
@login_required
def new_quote():
    business = get_business_settings()
    if request.method == 'POST':
        client = Client.query.get(request.form.get('client_id'))
        client_name = (request.form.get('client_name') or '').strip()
        client_email = (request.form.get('client_email') or '').strip()
        client_phone = (request.form.get('client_phone') or '').strip()
        if client:
            # The name/email/phone fields double as an inline editor for the
            # selected client — whatever's in them when the form is submitted
            # becomes that client's record, whether the user changed them or not.
            if client_name:
                client.name = client_name
            client.email = client_email
            client.phone = client_phone
            db.session.commit()
        else:
            client = Client(
                name=client_name or 'New Client',
                email=client_email,
                phone=client_phone,
            )
            db.session.add(client)
            db.session.commit()

        payment_method_str, overrides, effective_surcharge = parse_payment_methods_and_surcharges(
            request.form, business,
        )

        quote = Quote(
            quote_number=generate_quote_number(),
            reference_number=generate_reference_number(),
            client=client,
            notes=request.form.get('notes', ''),
            internal_notes=request.form.get('internal_notes', ''),
            payment_method=payment_method_str,
            surcharge_overrides=json.dumps(overrides),
            surcharge_percent=effective_surcharge,
            markup_percent=float(request.form.get('markup_percent', 0) or 0),
            show_markup_to_client=request.form.get('show_markup_to_client') == 'on',
            digital_signature_enabled=request.form.get('digital_signature_enabled') == 'on',
            valid_until=_parse_date(request.form.get('valid_until')),
            upload_token=generate_upload_token(),
        )
        db.session.add(quote)
        db.session.commit()
        flash('Quote created')
        return redirect(url_for('main.quote_detail', quote_id=quote.id))
    clients = Client.query.order_by(Client.name).all()
    return render_template('new_quote.html', clients=clients, business=business)


@main_bp.route('/quotes/<int:quote_id>')
@login_required
def quote_detail(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    filaments = Filament.query.order_by(Filament.name).all()
    business = get_business_settings()
    existing_invoice = Invoice.query.filter_by(quote_id=quote.id).first()
    existing_job = Job.query.filter_by(quote_id=quote.id).first()
    versions = DocumentVersion.query.filter_by(
        entity_type='quote', entity_id=quote.id,
    ).order_by(DocumentVersion.created_at.desc()).all()
    return render_template(
        'quote_detail.html', quote=quote, filaments=filaments,
        business=business, existing_invoice=existing_invoice, existing_job=existing_job,
        versions=versions,
    )


@main_bp.route('/quotes/<int:quote_id>/edit', methods=['POST'])
@login_required
def edit_quote(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    business = get_business_settings()
    # notes/internal_notes are edited via the standalone note editor
    # (main.edit_note / main.save_note) now, not this form.
    previous_status = quote.status
    quote.status = request.form.get('status', quote.status)
    quote.digital_signature_enabled = request.form.get('digital_signature_enabled') == 'on'
    quote.markup_percent = float(request.form.get('markup_percent', 0) or 0)
    quote.show_markup_to_client = request.form.get('show_markup_to_client') == 'on'
    if 'valid_until' in request.form:
        quote.valid_until = _parse_date(request.form.get('valid_until'))

    payment_method_str, overrides, effective_surcharge = parse_payment_methods_and_surcharges(
        request.form, business,
    )
    quote.payment_method = payment_method_str
    quote.surcharge_overrides = json.dumps(overrides)
    quote.surcharge_percent = effective_surcharge

    recalculate_quote_total(quote)
    if quote.discount_code and quote.status == 'Accepted' and previous_status != 'Accepted':
        discount_err = discount_codes.redeem(quote)
        if discount_err:
            flash(f'Heads up: discount code {quote.discount_code} wasn\'t counted as used — {discount_err}')
    db.session.commit()
    flash('Quote updated')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/set-version', methods=['POST'])
@login_required
def set_quote_version(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    new_version = (request.form.get('version') or '').strip()
    if not new_version:
        flash('Enter a version number')
        return redirect(url_for('main.quote_detail', quote_id=quote.id))

    old_version = quote.version or '1'
    from flask_login import current_user
    try:
        save_document_version(
            'quote', quote, _quote_pdf_bytes(quote),
            created_by=getattr(current_user, 'username', None),
        )
    except Exception:
        pass  # snapshotting is best-effort — never block the version bump on it
    quote.version = new_version
    log_line = f'{datetime.utcnow().strftime("%Y-%m-%d %H:%M")} UTC: v{old_version} \u2192 v{new_version}'
    quote.version_history = f'{quote.version_history}\n{log_line}' if quote.version_history else log_line
    db.session.commit()
    flash(f'Quote updated to version {new_version} — v{old_version} saved to revision history')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/delete', methods=['POST'])
@login_required
def delete_quote(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    quote_number = quote.display_number
    discount_codes.release(quote)
    db.session.delete(quote)
    db.session.commit()
    log_audit('quote_deleted', target_type='quote', target_id=quote_id, detail=quote_number)
    flash('Quote deleted')
    return redirect(url_for('main.quotes'))


def _archive_pipeline(archived, quote=None, req=None, job=None, invoice=None):
    """Archiving (or restoring) any one part of a request→quote→job→invoice chain
    archives (or restores) the whole chain together, so an archived job or invoice
    never gets left dangling under a still-active quote, and vice versa.

    Pass whichever single object triggered the action; the rest of the chain is
    resolved from it via the existing pipeline relationships.
    """
    if req and req.quote_id and not quote:
        quote = req.quote
    if job and job.quote_id and not quote:
        quote = job.quote
    if invoice and invoice.quote_id and not quote:
        quote = invoice.quote
    if quote and not req:
        req = quote.originating_request

    jobs = quote.jobs if quote else ([job] if job else [])
    invoices = quote.invoices if quote else ([invoice] if invoice else [])

    if req:
        req.status = 'Archived' if archived else ('Converted' if req.quote_id else 'New')
    if quote:
        quote.archived = archived
    for j in jobs:
        j.archived = archived
    for inv in invoices:
        inv.archived = archived
    db.session.commit()


@main_bp.route('/quotes/<int:quote_id>/archive', methods=['POST'])
@login_required
def archive_quote(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    _archive_pipeline(True, quote=quote)
    flash('Quote and its linked request, jobs, and invoices were archived')
    return redirect(url_for('main.quotes'))


@main_bp.route('/quotes/<int:quote_id>/unarchive', methods=['POST'])
@login_required
def unarchive_quote(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    _archive_pipeline(False, quote=quote)
    flash('Quote and its linked request, jobs, and invoices were restored')
    return redirect(url_for('main.quotes', archived='1'))


@main_bp.route('/quotes/<int:quote_id>/add-item', methods=['POST'])
@login_required
def add_quote_item(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    business = get_business_settings()
    fields = _item_fields_from_form(request.form, business)
    item = QuoteItem(quote_id=quote.id, **fields)
    db.session.add(item)
    recalculate_quote_total(quote)
    db.session.commit()
    flash('Item added')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/items/<int:item_id>/edit', methods=['POST'])
@login_required
def edit_quote_item(quote_id, item_id):
    quote = Quote.query.get_or_404(quote_id)
    item = QuoteItem.query.filter_by(id=item_id, quote_id=quote.id).first_or_404()
    business = get_business_settings()
    fields = _item_fields_from_form(request.form, business)
    for key, value in fields.items():
        setattr(item, key, value)
    recalculate_quote_total(quote)
    db.session.commit()
    flash('Item updated')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/items/<int:item_id>/delete', methods=['POST'])
@login_required
def delete_quote_item(quote_id, item_id):
    quote = Quote.query.get_or_404(quote_id)
    item = QuoteItem.query.filter_by(id=item_id, quote_id=quote.id).first_or_404()
    db.session.delete(item)
    recalculate_quote_total(quote)
    db.session.commit()
    flash('Item removed')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/pdf', methods=['POST'])
@login_required
def generate_quote_pdf(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    pdf = _quote_pdf_bytes(quote)
    filename = _safe_filename_part(quote.client_number)
    if quote.version:
        filename += f'-v{_safe_filename_part(quote.version)}'
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=True, download_name=f'{filename}.pdf',
    )


@main_bp.route('/quotes/<int:quote_id>/pdf/preview', methods=['GET'])
@login_required
def preview_quote_pdf(quote_id):
    """Same PDF as the download button, but as_attachment=False so the browser renders
    it inline in a new tab instead of forcing a save-to-disk dialog.
    """
    quote = Quote.query.get_or_404(quote_id)
    pdf = _quote_pdf_bytes(quote)
    filename = _safe_filename_part(quote.client_number)
    if quote.version:
        filename += f'-v{_safe_filename_part(quote.version)}'
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=False, download_name=f'{filename}.pdf',
    )


@main_bp.route('/quotes/<int:quote_id>/email', methods=['POST'])
@login_required
def generate_quote_email(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    business = get_business_settings()
    to_email = (request.form.get('to_email') or '').strip() or quote.client.email
    try:
        pdf = _quote_pdf_bytes(quote)
        if not quote.upload_token:
            quote.upload_token = generate_upload_token()
            db.session.commit()
        upload_link = url_for('public.upload_signed_quote', token=quote.upload_token, _external=True)

        default_subject = f'Quote {quote.client_number} from {business.name or "us"}'

        context = {
            'client_name': quote.client.name,
            'business_name': business.name or '',
            'document_number': quote.client_number,
            'total': f'{quote.total:,.2f}',
            'valid_until': quote.valid_until.strftime('%d %B %Y') if quote.valid_until else '',
            'upload_link': upload_link,
            'version': quote.version or '1',
        }
        if quote.version and quote.version != '1':
            default_subject = f'{default_subject} (v{quote.version})'
        subject = render_email_template(business.quote_email_subject, context) or default_subject
        if quote.version and quote.version != '1' and f'v{quote.version}' not in subject:
            subject = f'{subject} (v{quote.version})'
        custom_html = render_email_template(business.quote_email_body_html, context, escape_html=True)
        html_body = custom_html or default_email_html('quote', context, business)
        body_text = html_to_text(html_body)

        send_document_email(
            business, to_email,
            subject=subject,
            body_text=body_text, html_body=html_body,
            pdf_bytes=pdf, filename=f'{quote.client_number}.pdf',
        )
        if quote.status == 'Draft':
            quote.status = 'Sent'
            db.session.commit()
        flash(f'Quote emailed to {to_email}')
    except EmailNotConfiguredError as e:
        flash(str(e))
    except Exception as e:
        flash(f'Could not send email: {e}')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/quotes/<int:quote_id>/convert-to-invoice', methods=['POST'])
@login_required
def convert_quote_to_invoice(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    existing = Invoice.query.filter_by(quote_id=quote.id).first()
    if existing:
        flash('Invoice already exists for this quote.')
        return redirect(url_for('main.invoice_detail', invoice_id=existing.id))

    invoice = Invoice(
        invoice_number=generate_invoice_number(),
        reference_number=quote.reference_number or generate_reference_number(),
        client=quote.client,
        quote_id=quote.id,
        status='Draft',
    )
    copy_quote_items_to_invoice(quote, invoice)
    db.session.add(invoice)
    quote.status = 'Invoiced'
    if invoice.discount_code:
        db.session.flush()
        discount_err = discount_codes.redeem(invoice)
        if discount_err:
            flash(f'Discount code {invoice.discount_code} left off the invoice: {discount_err}')
            discount_codes.clear_from_document(invoice)
            recalculate_invoice_total(invoice)
    db.session.commit()
    if not quote.reference_number:
        quote.reference_number = invoice.reference_number
        db.session.commit()
    flash('Invoice created from quote.')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/quotes/<int:quote_id>/create-job', methods=['POST'])
@login_required
def create_job_from_quote(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    existing = Job.query.filter_by(quote_id=quote.id).first()
    if existing:
        flash('Job already exists for this quote.')
        return redirect(url_for('main.jobs'))

    title = f'Print job for {quote.client.name}'
    if quote.items:
        title = quote.items[0].description or title

    job = Job(
        job_number=generate_job_number(),
        reference_number=quote.reference_number or generate_reference_number(),
        quote_id=quote.id,
        client_id=quote.client_id,
        title=title,
        status='Queued',
        notes=quote.notes or '',
        notify_me=quote.notify_me,
    )
    db.session.add(job)
    quote.status = 'In Production'
    db.session.commit()
    if not quote.reference_number:
        quote.reference_number = job.reference_number
        db.session.commit()
    flash('Job created from quote.')
    return redirect(url_for('main.jobs'))


@main_bp.route('/invoices/<int:invoice_id>/create-job', methods=['POST'])
@login_required
def create_job_from_invoice(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    existing = Job.query.filter_by(invoice_id=invoice.id).first()
    if existing:
        flash('Job already exists for this invoice.')
        return redirect(url_for('main.job_detail', job_id=existing.id))
    if invoice.quote_id:
        existing_from_quote = Job.query.filter_by(quote_id=invoice.quote_id).first()
        if existing_from_quote:
            flash('Job already exists for this invoice\u2019s quote.')
            return redirect(url_for('main.job_detail', job_id=existing_from_quote.id))

    title = f'Print job for {invoice.client.name}'
    if invoice.items:
        title = invoice.items[0].description or title

    job = Job(
        job_number=generate_job_number(),
        reference_number=invoice.reference_number or generate_reference_number(),
        quote_id=invoice.quote_id,
        invoice_id=invoice.id,
        client_id=invoice.client_id,
        title=title,
        status='Queued',
        notes=invoice.notes or '',
    )
    db.session.add(job)
    db.session.commit()
    if not invoice.reference_number:
        invoice.reference_number = job.reference_number
        db.session.commit()
    flash('Job created from invoice.')
    return redirect(url_for('main.job_detail', job_id=job.id))


@main_bp.route('/jobs/new', methods=['GET', 'POST'])
@login_required
def new_job():
    """Standalone job creation, independent of any quote or invoice — for clients
    who don't need a quote (or invoice) at all but still need a job tracked."""
    business = get_business_settings()
    clients = Client.query.order_by(Client.name).all()
    if request.method == 'POST':
        client_id = request.form.get('client_id')
        client = Client.query.get(client_id) if client_id else None
        if not client:
            client_name = (request.form.get('client_name') or '').strip()
            if not client_name:
                flash('Enter a client name.')
                return render_template('new_job.html', clients=clients, business=business)
            client = Client(
                name=client_name,
                phone=(request.form.get('client_phone') or '').strip(),
                email=(request.form.get('client_email') or '').strip(),
            )
            db.session.add(client)
            db.session.flush()
        else:
            client.name = (request.form.get('client_name') or client.name).strip()
            client.phone = (request.form.get('client_phone') or '').strip()
            client.email = (request.form.get('client_email') or '').strip()

        title = (request.form.get('title') or '').strip() or f'Print job for {client.name}'
        job = Job(
            job_number=generate_job_number(),
            reference_number=generate_reference_number(),
            client_id=client.id,
            title=title,
            status='Queued',
            notes=(request.form.get('notes') or '').strip(),
            internal_notes=(request.form.get('internal_notes') or '').strip(),
            due_date=parse_due_date(request.form.get('due_date')),
        )
        db.session.add(job)
        db.session.commit()
        flash('Job created.')
        return redirect(url_for('main.job_detail', job_id=job.id))
    return render_template('new_job.html', clients=clients, business=business)


@main_bp.route('/invoices', methods=['GET'])
@login_required
def invoices():
    show_archived = request.args.get('archived') == '1'
    q = (request.args.get('q') or '').strip()
    query = Invoice.query.join(Client, isouter=True)
    if not show_archived:
        query = query.filter(Invoice.archived.is_(False))
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Invoice.invoice_number.ilike(like), Invoice.reference_number.ilike(like), Client.name.ilike(like)))
    invoices = query.order_by(Invoice.created_at.desc()).all()
    return render_template('invoices.html', invoices=invoices, show_archived=show_archived, q=q)


@main_bp.route('/invoices/new', methods=['GET', 'POST'])
@login_required
def new_invoice():
    business = get_business_settings()
    if request.method == 'POST':
        client = Client.query.get(request.form.get('client_id'))
        client_name = (request.form.get('client_name') or '').strip()
        client_email = (request.form.get('client_email') or '').strip()
        client_phone = (request.form.get('client_phone') or '').strip()
        if client:
            if client_name:
                client.name = client_name
            client.email = client_email
            client.phone = client_phone
            db.session.commit()
        else:
            client = Client(
                name=client_name or 'New Client',
                email=client_email,
                phone=client_phone,
            )
            db.session.add(client)
            db.session.commit()

        due_date = _parse_date(request.form.get('due_date')) or default_due_date()
        payment_method_str, overrides, effective_surcharge = parse_payment_methods_and_surcharges(
            request.form, business,
        )

        invoice = Invoice(
            invoice_number=generate_invoice_number(),
            client=client,
            notes=request.form.get('notes', ''),
            internal_notes=request.form.get('internal_notes', ''),
            payment_method=payment_method_str,
            surcharge_overrides=json.dumps(overrides),
            surcharge_percent=effective_surcharge,
            markup_percent=float(request.form.get('markup_percent', 0) or 0),
            show_markup_to_client=request.form.get('show_markup_to_client') == 'on',
            due_date=due_date,
            status='Draft',
        )
        db.session.add(invoice)
        db.session.commit()
        flash('Invoice created')
        return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))
    clients = Client.query.order_by(Client.name).all()
    return render_template(
        'new_invoice.html', clients=clients, business=business,
        default_due_date=default_due_date(),
    )


@main_bp.route('/invoices/<int:invoice_id>')
@login_required
def invoice_detail(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    filaments = Filament.query.order_by(Filament.name).all()
    business = get_business_settings()
    versions = DocumentVersion.query.filter_by(
        entity_type='invoice', entity_id=invoice.id,
    ).order_by(DocumentVersion.created_at.desc()).all()
    existing_job = Job.query.filter_by(invoice_id=invoice.id).first()
    if not existing_job and invoice.quote_id:
        existing_job = Job.query.filter_by(quote_id=invoice.quote_id).first()
    from app.invoice_reminders import schedule_for, is_eligible
    return render_template(
        'invoice_detail.html', invoice=invoice, filaments=filaments, business=business,
        versions=versions, existing_job=existing_job,
        reminder_schedule=schedule_for(invoice, business), reminders_eligible=is_eligible(invoice),
    )


@main_bp.route('/invoices/<int:invoice_id>/edit', methods=['POST'])
@login_required
def edit_invoice(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    business = get_business_settings()
    new_status = request.form.get('status', invoice.status)
    # notes/internal_notes are edited via the standalone note editor
    # (main.edit_note / main.save_note) now, not this form.
    invoice.markup_percent = float(request.form.get('markup_percent', 0) or 0)
    invoice.show_markup_to_client = request.form.get('show_markup_to_client') == 'on'
    invoice.notify_me = request.form.get('notify_me') == 'on'
    if 'due_date' in request.form:
        invoice.due_date = _parse_date(request.form.get('due_date'))

    payment_method_str, overrides, effective_surcharge = parse_payment_methods_and_surcharges(
        request.form, business,
    )
    invoice.payment_method = payment_method_str
    invoice.surcharge_overrides = json.dumps(overrides)
    invoice.surcharge_percent = effective_surcharge

    if new_status == 'Paid' and invoice.status != 'Paid':
        invoice.paid_at = datetime.utcnow()
    elif new_status != 'Paid':
        invoice.paid_at = None
    invoice.status = new_status

    recalculate_invoice_total(invoice)
    db.session.commit()
    flash('Invoice updated')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/invoices/<int:invoice_id>/delete', methods=['POST'])
@login_required
def delete_invoice(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    invoice_number = invoice.display_number
    discount_codes.release(invoice)
    db.session.delete(invoice)
    db.session.commit()
    log_audit('invoice_deleted', target_type='invoice', target_id=invoice_id, detail=invoice_number)
    flash('Invoice deleted')
    return redirect(url_for('main.invoices'))


@main_bp.route('/invoices/<int:invoice_id>/archive', methods=['POST'])
@login_required
def archive_invoice(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    _archive_pipeline(True, invoice=invoice)
    flash('Invoice and its linked request, quote, and jobs were archived')
    return redirect(url_for('main.invoices'))


@main_bp.route('/invoices/<int:invoice_id>/send-reminder', methods=['POST'])
@login_required
def send_invoice_reminder_route(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    business = get_business_settings()
    try:
        send_invoice_reminder(invoice, business)
        log_audit('invoice_reminder_sent', target_type='invoice', target_id=invoice_id, detail='manual')
        flash(f'Payment reminder sent to {invoice.client.email}')
    except EmailNotConfiguredError:
        flash('Email sending isn\u2019t set up yet \u2014 configure SMTP under Settings \u2192 Email.')
    except ValueError as e:
        flash(str(e))
    except Exception:
        flash('Couldn\u2019t send the reminder email. Please try again.')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice_id))


@main_bp.route('/invoices/<int:invoice_id>/toggle-reminders', methods=['POST'])
@login_required
def toggle_invoice_reminders(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    invoice.send_reminders = invoice.send_reminders is False
    db.session.commit()
    log_audit(
        'invoice_reminders_toggled', target_type='invoice', target_id=invoice_id,
        detail='enabled' if invoice.send_reminders else 'disabled',
    )
    flash(f'Automatic reminders {"turned on" if invoice.send_reminders else "turned off"} for {invoice.display_number}')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice_id))


@main_bp.route('/invoices/<int:invoice_id>/toggle-stripe', methods=['POST'])
@login_required
def toggle_invoice_stripe(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    invoice.stripe_enabled = not invoice.stripe_enabled
    db.session.commit()
    log_audit(
        'invoice_stripe_toggled', target_type='invoice', target_id=invoice_id,
        detail='enabled' if invoice.stripe_enabled else 'disabled',
    )
    flash(f'Stripe payment link {"enabled" if invoice.stripe_enabled else "disabled"} for {invoice.display_number}')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice_id))


@main_bp.route('/invoices/<int:invoice_id>/unarchive', methods=['POST'])
@login_required
def unarchive_invoice(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    _archive_pipeline(False, invoice=invoice)
    flash('Invoice and its linked request, quote, and jobs were restored')
    return redirect(url_for('main.invoices', archived='1'))


@main_bp.route('/invoices/<int:invoice_id>/add-item', methods=['POST'])
@login_required
def add_invoice_item(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    business = get_business_settings()
    fields = _item_fields_from_form(request.form, business)
    item = InvoiceItem(invoice_id=invoice.id, **fields)
    db.session.add(item)
    recalculate_invoice_total(invoice)
    db.session.commit()
    flash('Item added')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/invoices/<int:invoice_id>/items/<int:item_id>/edit', methods=['POST'])
@login_required
def edit_invoice_item(invoice_id, item_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    item = InvoiceItem.query.filter_by(id=item_id, invoice_id=invoice.id).first_or_404()
    business = get_business_settings()
    fields = _item_fields_from_form(request.form, business)
    for key, value in fields.items():
        setattr(item, key, value)
    recalculate_invoice_total(invoice)
    db.session.commit()
    flash('Item updated')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/invoices/<int:invoice_id>/items/<int:item_id>/delete', methods=['POST'])
@login_required
def delete_invoice_item(invoice_id, item_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    item = InvoiceItem.query.filter_by(id=item_id, invoice_id=invoice.id).first_or_404()
    db.session.delete(item)
    recalculate_invoice_total(invoice)
    db.session.commit()
    flash('Item removed')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/invoices/<int:invoice_id>/pdf', methods=['POST'])
@login_required
def generate_invoice_pdf(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    pdf = _invoice_pdf_bytes(invoice)
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=True, download_name=f'{invoice.client_number}.pdf',
    )


@main_bp.route('/invoices/<int:invoice_id>/pdf/preview', methods=['GET'])
@login_required
def preview_invoice_pdf(invoice_id):
    """Same PDF as the download button, but as_attachment=False so the browser renders
    it inline in a new tab instead of forcing a save-to-disk dialog.
    """
    invoice = Invoice.query.get_or_404(invoice_id)
    pdf = _invoice_pdf_bytes(invoice)
    return send_file(
        __import__('io').BytesIO(pdf), mimetype='application/pdf',
        as_attachment=False, download_name=f'{invoice.client_number}.pdf',
    )


@main_bp.route('/invoices/<int:invoice_id>/set-version', methods=['POST'])
@login_required
def set_invoice_version(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    new_version = (request.form.get('version') or '').strip()
    if not new_version:
        flash('Enter a version number')
        return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))

    old_version = invoice.version or '1'
    from flask_login import current_user
    try:
        save_document_version(
            'invoice', invoice, _invoice_pdf_bytes(invoice),
            created_by=getattr(current_user, 'username', None),
        )
    except Exception:
        pass
    invoice.version = new_version
    log_line = f'{datetime.utcnow().strftime("%Y-%m-%d %H:%M")} UTC: v{old_version} \u2192 v{new_version}'
    invoice.version_history = f'{invoice.version_history}\n{log_line}' if invoice.version_history else log_line
    db.session.commit()
    flash(f'Invoice updated to version {new_version} — v{old_version} saved to revision history')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/documents/<entity_type>/<int:entity_id>/versions/<int:version_id>/pdf')
@login_required
def download_document_version(entity_type, entity_id, version_id):
    """Download a previously superseded quote/invoice PDF snapshot."""
    if entity_type not in ('quote', 'invoice'):
        abort(404)
    version = DocumentVersion.query.filter_by(
        id=version_id, entity_type=entity_type, entity_id=entity_id,
    ).first_or_404()
    file_path = _safe_join(document_versions_dir(), version.stored_filename)
    if file_path is None or not os.path.isfile(file_path):
        abort(404)
    return send_file(
        file_path, mimetype='application/pdf', as_attachment=True,
        download_name=f'{entity_type}-{entity_id}-v{version.version_label}.pdf',
    )


@main_bp.route('/invoices/<int:invoice_id>/email', methods=['POST'])
@login_required
def generate_invoice_email(invoice_id):
    invoice = Invoice.query.get_or_404(invoice_id)
    business = get_business_settings()
    to_email = (request.form.get('to_email') or '').strip() or invoice.client.email
    try:
        pdf = _invoice_pdf_bytes(invoice)
        default_subject = f'Invoice {invoice.client_number} from {business.name or "us"}'

        context = {
            'client_name': invoice.client.name,
            'business_name': business.name or '',
            'document_number': invoice.client_number,
            'total': f'{invoice.total:,.2f}',
            'due_date': invoice.due_date.strftime('%d %B %Y') if invoice.due_date else '',
            'version': invoice.version or '1',
        }
        if stripe_ready(business) and invoice.stripe_enabled and invoice.status not in ('Paid', 'Cancelled') and invoice.pay_token:
            context['pay_link'] = url_for('public.pay_invoice', token=invoice.pay_token, _external=True)
        if invoice.version and invoice.version != '1':
            default_subject = f'{default_subject} (v{invoice.version})'

        subject = render_email_template(business.invoice_email_subject, context) or default_subject
        if invoice.version and invoice.version != '1' and f'v{invoice.version}' not in subject:
            subject = f'{subject} (v{invoice.version})'
        custom_html = render_email_template(business.invoice_email_body_html, context, escape_html=True)
        html_body = custom_html or default_email_html('invoice', context, business)
        body_text = html_to_text(html_body)

        send_document_email(
            business, to_email,
            subject=subject,
            body_text=body_text, html_body=html_body,
            pdf_bytes=pdf, filename=f'{invoice.client_number}.pdf',
        )
        if invoice.status == 'Draft':
            invoice.status = 'Sent'
            db.session.commit()
        flash(f'Invoice emailed to {to_email}')
    except EmailNotConfiguredError as e:
        flash(str(e))
    except Exception as e:
        flash(f'Could not send email: {e}')
    return redirect(url_for('main.invoice_detail', invoice_id=invoice.id))


@main_bp.route('/clients', methods=['GET', 'POST'])
@login_required
def clients():
    if request.method == 'POST':
        client = Client(
            name=request.form['name'],
            phone=request.form.get('phone', ''),
            email=request.form.get('email', ''),
            notes=request.form.get('notes', ''),
        )
        db.session.add(client)
        db.session.commit()
        flash('Client saved')
        return redirect(url_for('main.clients'))
    q = (request.args.get('q') or '').strip()
    query = Client.query
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(
            Client.name.ilike(like),
            Client.email.ilike(like),
            Client.phone.ilike(like),
        ))
    clients = query.order_by(Client.name).all()
    return render_template('clients.html', clients=clients, q=q)


@main_bp.route('/clients/<int:client_id>/edit', methods=['POST'])
@login_required
def edit_client(client_id):
    client = Client.query.get_or_404(client_id)
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Client name is required')
        return redirect(url_for('main.clients', q=request.form.get('q', '')))
    client.name = name
    client.phone = request.form.get('phone', '').strip()
    client.email = request.form.get('email', '').strip()
    client.notes = request.form.get('notes', '').strip()
    db.session.commit()
    flash('Client updated')
    return redirect(url_for('main.clients', q=request.form.get('q', '')))


@main_bp.route('/clients/<int:client_id>/delete', methods=['POST'])
@login_required
def delete_client(client_id):
    client = Client.query.get_or_404(client_id)
    client_name = client.name
    q = request.form.get('q', '')

    linked = []
    if client.quotes:
        linked.append(f'{len(client.quotes)} quote(s)')
    if client.invoices:
        linked.append(f'{len(client.invoices)} invoice(s)')
    if client.jobs:
        linked.append(f'{len(client.jobs)} job(s)')
    if client.requests:
        linked.append(f'{len(client.requests)} request(s)')
    if linked:
        flash(f'Can\u2019t delete {client_name} \u2014 they still have {", ".join(linked)} on file. Delete or reassign those first.')
        return redirect(url_for('main.clients', q=q))

    db.session.delete(client)
    db.session.commit()
    log_audit('client_deleted', target_type='client', target_id=client_id, detail=client_name)
    flash('Client deleted')
    return redirect(url_for('main.clients', q=q))


@main_bp.route('/jobs')
@login_required
def jobs():
    show_archived = request.args.get('archived') == '1'
    q = (request.args.get('q') or '').strip()
    query = Job.query.join(Client, isouter=True)
    if not show_archived:
        query = query.filter(Job.archived.is_(False))
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Job.title.ilike(like), Job.reference_number.ilike(like), Client.name.ilike(like)))
    sort = 'due' if request.args.get('sort') == 'due' else 'newest'
    if sort == 'due':
        # Soonest due first; jobs without a due date go last, newest first.
        query = query.order_by(Job.due_date.is_(None), Job.due_date, Job.created_at.desc())
    else:
        query = query.order_by(Job.created_at.desc())
    jobs = query.all()
    return render_template('jobs.html', jobs=jobs, show_archived=show_archived, q=q, sort=sort)


@main_bp.route('/jobs/<int:job_id>/edit', methods=['POST'])
@login_required
def edit_job(job_id):
    job = Job.query.get_or_404(job_id)
    old_status = job.status
    job.title = request.form.get('title', job.title)
    new_status = request.form.get('status', job.status)
    job.status = new_status
    if 'package_status' in request.form:
        job.package_status = request.form.get('package_status', job.package_status)
    if 'due_date' in request.form:
        job.due_date = parse_due_date(request.form.get('due_date'))
    if 'printer_id' in request.form:
        assign_to_printer(job, request.form.get('printer_id', type=int))
    # notes/internal_notes are edited via the standalone note editor
    # (main.edit_note / main.save_note) now, not this form.
    filament_note = _deduct_on_complete(job, old_status)
    _track_completed_at(job, old_status)
    db.session.commit()

    if new_status == 'Complete' and job_should_notify(job):
        business = get_business_settings()
        try:
            if send_job_complete_notification(job, business):
                flash('Job updated — customer notified by email.')
            else:
                flash('Job updated')
        except EmailNotConfiguredError:
            flash('Job updated — but email is not configured, so the customer was not notified.')
        except Exception as e:
            flash(f'Job updated — but the notification email failed to send: {e}')
    else:
        flash('Job updated')
    if filament_note:
        flash(filament_note)
    if job.package_status == 'Shipped' and job.tracking_number:
        # Shipping details saved earlier, package only now marked Shipped.
        from app.shipping import notify_shipped_with_flash
        notify_shipped_with_flash(job, get_business_settings())
    return redirect(url_for('main.jobs'))


def _deduct_on_complete(job, old_status):
    """When a job moves into Complete, take its filament off the spools (once).
    Returns a flash-ready sentence, or '' when nothing was deducted."""
    if job.status != 'Complete' or old_status == 'Complete':
        return ''
    result = deduct_filament_for_job(job)
    if result:
        log_audit('filament_deducted', target_type='job', target_id=job.id,
                  detail=describe_deduction(result))
    return describe_deduction(result)


def _track_completed_at(job, old_status):
    """Stamp Job.completed_at on the move into Complete; clear it if the job is
    moved back out (so the automatic feedback survey waits for the real finish)."""
    if job.status == 'Complete' and (old_status != 'Complete' or not job.completed_at):
        job.completed_at = datetime.utcnow()
    elif job.status != 'Complete':
        job.completed_at = None


@main_bp.route('/jobs/<int:job_id>/filament/deduct', methods=['POST'])
@login_required
def deduct_job_filament(job_id):
    job = Job.query.get_or_404(job_id)
    result = deduct_filament_for_job(job)
    if result:
        db.session.commit()
        log_audit('filament_deducted', target_type='job', target_id=job.id, detail=describe_deduction(result))
        flash(describe_deduction(result))
    elif job.filament_deducted_at:
        flash('Filament for this job has already been taken off inventory.')
    else:
        flash('This job has no print items with a filament and weight to deduct.')
    return redirect(url_for('main.job_detail', job_id=job.id))


@main_bp.route('/jobs/<int:job_id>/filament/restore', methods=['POST'])
@login_required
def restore_job_filament(job_id):
    job = Job.query.get_or_404(job_id)
    if not job.filament_deducted_at:
        flash('Nothing to undo — no filament has been deducted for this job.')
    else:
        grams = restore_filament_for_job(job)
        db.session.commit()
        log_audit('filament_restored', target_type='job', target_id=job.id, detail=f'{grams:g}g')
        flash(f'Put {grams:g}g back on the spools.')
    return redirect(url_for('main.job_detail', job_id=job.id))


@main_bp.route('/jobs/<int:job_id>/send-survey', methods=['POST'])
@login_required
def send_job_survey(job_id):
    job = Job.query.get_or_404(job_id)
    to_email = (request.form.get('to_email') or '').strip() or (job.client.email if job.client else None)
    try:
        survey = send_feedback_survey_email(job, to_email=to_email)
        log_audit('feedback_survey_sent', target_type='job', target_id=job_id, detail=job.display_number)
        flash(f'Feedback survey sent to {to_email}')
    except EmailNotConfiguredError:
        flash('Email sending isn\u2019t set up yet \u2014 configure SMTP under Settings \u2192 Email.')
    except ValueError as e:
        flash(str(e))
    except Exception:
        flash('Couldn\u2019t send the feedback survey. Please try again.')
    return redirect(url_for('main.jobs'))


@main_bp.route('/jobs/<int:job_id>/archive', methods=['POST'])
@login_required
def archive_job(job_id):
    job = Job.query.get_or_404(job_id)
    _archive_pipeline(True, job=job)
    flash('Job and its linked request, quote, and invoices were archived')
    return redirect(url_for('main.jobs'))


@main_bp.route('/jobs/<int:job_id>/unarchive', methods=['POST'])
@login_required
def unarchive_job(job_id):
    job = Job.query.get_or_404(job_id)
    _archive_pipeline(False, job=job)
    flash('Job and its linked request, quote, and invoices were restored')
    return redirect(url_for('main.jobs', archived='1'))


@main_bp.route('/jobs/<int:job_id>/delete', methods=['POST'])
@login_required
def delete_job(job_id):
    job = Job.query.get_or_404(job_id)
    job_number = job.job_number
    db.session.delete(job)
    db.session.commit()
    log_audit('job_deleted', target_type='job', target_id=job_id, detail=job_number)
    flash('Job deleted')
    return redirect(url_for('main.jobs'))


@main_bp.route('/jobs/<int:job_id>/files/<path:filename>')
@login_required
def download_order_file(job_id, filename):
    job = Job.query.get_or_404(job_id)
    directory = os.path.join(order_uploads_dir(), job.job_number or f'JOB-{job.id:04d}')
    file_path = _safe_join(directory, filename)
    if file_path is None or not os.path.isfile(file_path):
        abort(404)
    return send_file(file_path, as_attachment=True)


@main_bp.route('/jobs/<int:job_id>')
@login_required
def job_detail(job_id):
    job = Job.query.get_or_404(job_id)
    from app.inventory import job_filament_needs
    needs = job_filament_needs(job) if not job.filament_deducted_at else {}
    needs_list = [(Filament.query.get(fid), grams) for fid, grams in needs.items()]
    from app.pdf_utils import WARRANTY_REASONS, WARRANTY_ORIGINAL_PART
    original = job.shipped_at or (job.completed_at.date() if job.completed_at else None)
    return render_template(
        'job_detail.html', job=job, filament_needs=[n for n in needs_list if n[0]],
        warranty_reasons=WARRANTY_REASONS, warranty_original_part=WARRANTY_ORIGINAL_PART,
        warranty_items_default=warranty_default_items(job),
        warranty_original_default=original.isoformat() if original else '',
    )


@main_bp.route('/notes/<field_key>/<int:record_id>/edit')
@login_required
def edit_note(field_key, record_id):
    entry = NOTE_FIELDS.get(field_key)
    if entry is None:
        abort(404)
    Model, field_name, label, client_visible, back_endpoint, id_kwarg = entry
    record = Model.query.get_or_404(record_id)

    back_kwargs = {id_kwarg: record_id} if id_kwarg else {}
    return render_template(
        'note_edit.html',
        label=label,
        client_visible=client_visible,
        content=getattr(record, field_name) or '',
        back_url=url_for(back_endpoint, **back_kwargs),
        save_url=url_for('main.save_note', field_key=field_key, record_id=record_id),
    )


@main_bp.route('/notes/<field_key>/<int:record_id>/edit', methods=['POST'])
@login_required
def save_note(field_key, record_id):
    entry = NOTE_FIELDS.get(field_key)
    if entry is None:
        abort(404)
    Model, field_name, label, client_visible, back_endpoint, id_kwarg = entry
    record = Model.query.get_or_404(record_id)

    payload = request.get_json(silent=True) or {}
    setattr(record, field_name, payload.get('content', ''))
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/jobs/<int:job_id>/notes', methods=['POST'])
@login_required
def update_job_notes(job_id):
    job = Job.query.get_or_404(job_id)
    old_status = job.status
    job.title = request.form.get('title', job.title)
    job.status = request.form.get('status', job.status)
    if 'package_status' in request.form:
        job.package_status = request.form.get('package_status', job.package_status)
    job.notes = request.form.get('notes', '')
    job.internal_notes = request.form.get('internal_notes', '')
    new_status = job.status
    filament_note = _deduct_on_complete(job, old_status)
    _track_completed_at(job, old_status)
    db.session.commit()

    if new_status == 'Complete' and job_should_notify(job):
        business = get_business_settings()
        try:
            if send_job_complete_notification(job, business):
                flash('Job updated — customer notified by email.')
            else:
                flash('Job updated')
        except EmailNotConfiguredError:
            flash('Job updated — but email is not configured, so the customer was not notified.')
        except Exception as e:
            flash(f'Job updated — but the notification email failed to send: {e}')
    else:
        flash('Job updated')
    if filament_note:
        flash(filament_note)
    return redirect(url_for('main.job_detail', job_id=job.id))


@main_bp.route('/jobs/<int:job_id>/upload', methods=['POST'])
@login_required
def upload_job_files(job_id):
    from flask_login import current_user
    job = Job.query.get_or_404(job_id)
    files = request.files.getlist('files')
    saved = 0
    for f in files:
        result = save_job_file(job, f, uploaded_by=getattr(current_user, 'username', None))
        if result:
            saved += 1
    if saved:
        flash(f'{saved} file{"s" if saved != 1 else ""} added to the job')
    else:
        flash('No files were saved — check the file type and size (max 15 MB).')
    return redirect(url_for('main.job_detail', job_id=job.id))


@main_bp.route('/jobs/<int:job_id>/storage/<int:file_id>')
@login_required
def download_job_file(job_id, file_id):
    job = Job.query.get_or_404(job_id)
    job_file = JobFile.query.filter_by(id=file_id, job_id=job.id).first_or_404()
    directory = os.path.join(job_uploads_dir(), job.job_number or f'JOB-{job.id:04d}')
    file_path = _safe_join(directory, job_file.stored_filename)
    if file_path is None or not os.path.isfile(file_path):
        abort(404)
    return send_file(file_path, as_attachment=True, download_name=job_file.original_filename)


@main_bp.route('/jobs/<int:job_id>/storage/<int:file_id>/delete', methods=['POST'])
@login_required
def delete_job_file(job_id, file_id):
    job = Job.query.get_or_404(job_id)
    job_file = JobFile.query.filter_by(id=file_id, job_id=job.id).first_or_404()
    directory = os.path.join(job_uploads_dir(), job.job_number or f'JOB-{job.id:04d}')
    file_path = _safe_join(directory, job_file.stored_filename)
    if file_path and os.path.isfile(file_path):
        os.remove(file_path)
    db.session.delete(job_file)
    db.session.commit()
    flash('File removed')
    return redirect(url_for('main.job_detail', job_id=job.id))


# --- Requests (public order-form submissions awaiting triage) ----------------------

@main_bp.route('/requests')
@login_required
def requests_list():
    show_archived = request.args.get('archived') == '1'
    q = (request.args.get('q') or '').strip()
    query = Request.query.join(Client, isouter=True)
    if not show_archived:
        query = query.filter(Request.status != 'Archived')
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Client.name.ilike(like), Request.request_number.ilike(like), Request.reference_number.ilike(like)))
    reqs = query.order_by(Request.created_at.desc()).all()
    return render_template('requests.html', requests=reqs, show_archived=show_archived, q=q)


@main_bp.route('/requests/<int:request_id>')
@login_required
def request_detail(request_id):
    req = Request.query.get_or_404(request_id)
    estimate = req.order_data.get('estimate') or {}
    return render_template('request_detail.html', req=req, order_estimate_lines=estimate.get('lines') or [])


_REFERENCE_MODELS = {'request': Request, 'quote': Quote, 'job': Job, 'invoice': Invoice}
_REFERENCE_DETAIL_ENDPOINTS = {
    'request': lambda r: url_for('main.request_detail', request_id=r.id),
    'quote': lambda r: url_for('main.quote_detail', quote_id=r.id),
    'job': lambda r: url_for('main.job_detail', job_id=r.id),
    'invoice': lambda r: url_for('main.invoice_detail', invoice_id=r.id),
}


@main_bp.route('/reference/<entity_type>/<int:entity_id>/edit', methods=['POST'])
@login_required
def edit_reference_number(entity_type, entity_id):
    """Edit the reference number on one pipeline stage. By default the new value
    is propagated to every other stage in the same chain (request/quote/job(s)/
    invoice(s)) that is currently blank or already matches. If a linked stage has
    a *different* non-blank reference number \u2014 typically legacy data that predates
    this field, or rows brought in via CSV import \u2014 nothing is overwritten until
    the user resolves the conflict explicitly.
    """
    model = _REFERENCE_MODELS.get(entity_type)
    if not model:
        abort(404)
    record = model.query.get_or_404(entity_id)

    new_value = (request.form.get('reference_number') or '').strip()
    force_all = request.form.get('resolution') == 'overwrite_all'
    overwrite_keys = set(request.form.getlist('overwrite'))

    chain = get_reference_chain(record)

    conflicts = []
    for r in chain:
        if r is record:
            continue
        key = f'{reference_chain_type_key(r)}:{r.id}'
        current = (r.reference_number or '').strip()
        if not current or current == new_value or force_all or key in overwrite_keys:
            continue
        conflicts.append(r)

    if conflicts and not force_all and request.form.get('confirmed') != '1':
        return render_template(
            'reference_conflict.html',
            record=record, entity_type=entity_type, new_value=new_value,
            conflicts=conflicts, type_key=reference_chain_type_key,
            detail_url=lambda r: _REFERENCE_DETAIL_ENDPOINTS[reference_chain_type_key(r)](r),
        )

    updated = 0
    for r in chain:
        key = f'{reference_chain_type_key(r)}:{r.id}'
        current = (r.reference_number or '').strip()
        if r is record or not current or current == new_value or force_all or key in overwrite_keys:
            r.reference_number = new_value
            updated += 1

    log_audit(
        'reference_number_updated', target_type=entity_type, target_id=record.id,
        detail=f'set to "{new_value}" across {updated} linked record(s)',
    )
    db.session.commit()

    skipped = len(chain) - updated
    msg = f'Reference number updated across {updated} record{"s" if updated != 1 else ""}.'
    if skipped:
        msg += f' {skipped} linked record{"s" if skipped != 1 else ""} left unchanged (different reference number).'
    flash(msg)
    return redirect(_REFERENCE_DETAIL_ENDPOINTS[entity_type](record))


@main_bp.route('/reference-audit')
@login_required
def reference_audit():
    """Maintenance page listing every pipeline chain where the reference number
    doesn't line up across its stages \u2014 the situation legacy data or CSV imports
    that predate this field can leave behind."""
    mismatches = find_reference_number_conflicts()
    return render_template('reference_audit.html', mismatches=mismatches, type_key=reference_chain_type_key)


@main_bp.route('/requests/<int:request_id>/convert-to-quote', methods=['POST'])
@login_required
def convert_request_to_quote(request_id):
    req = Request.query.get_or_404(request_id)
    if req.quote_id:
        flash('This request has already been converted to a quote.')
        return redirect(url_for('main.quote_detail', quote_id=req.quote_id))

    order = req.order_data
    notes_parts = []
    if order.get('description'):
        notes_parts.append(f"Description: {order['description']}")
    if order.get('materials'):
        notes_parts.append(f"Materials requested: {', '.join(order['materials'])}")
    if order.get('other_material'):
        notes_parts.append(f"Other material requested: {order['other_material']}")
    if order.get('model_links'):
        notes_parts.append(f"Model links: {order['model_links']}")
    if order.get('reference_links'):
        notes_parts.append(f"Reference links: {order['reference_links']}")
    if order.get('shipping_address'):
        notes_parts.append(f"Shipping to: {order['shipping_address']}")
    if order.get('notes'):
        notes_parts.append(f"Customer notes: {order['notes']}")

    quote = Quote(
        quote_number=generate_quote_number(),
        reference_number=req.reference_number or generate_reference_number(),
        client_id=req.client_id,
        notes='\n'.join(notes_parts),
        notify_me=req.notify_me,
        upload_token=generate_upload_token(),
    )
    discount_err = discount_codes.carry_from_request(req, quote)
    if discount_err:
        flash(discount_err)
    db.session.add(quote)
    db.session.commit()

    if not req.reference_number:
        req.reference_number = quote.reference_number
        db.session.commit()

    req.status = 'Converted'
    req.quote_id = quote.id
    db.session.commit()

    flash('Request converted to quote — add line items and pricing below.')
    return redirect(url_for('main.quote_detail', quote_id=quote.id))


@main_bp.route('/requests/<int:request_id>/mark-reviewed', methods=['POST'])
@login_required
def mark_request_reviewed(request_id):
    req = Request.query.get_or_404(request_id)
    req.status = 'Reviewed'
    db.session.commit()
    flash('Request marked as reviewed')
    return redirect(url_for('main.request_detail', request_id=req.id))


@main_bp.route('/requests/<int:request_id>/notes', methods=['POST'])
@login_required
def update_request_notes(request_id):
    req = Request.query.get_or_404(request_id)
    req.internal_notes = request.form.get('internal_notes', '')
    db.session.commit()
    flash('Internal notes saved')
    return redirect(url_for('main.request_detail', request_id=req.id))


@main_bp.route('/requests/<int:request_id>/archive', methods=['POST'])
@login_required
def archive_request(request_id):
    req = Request.query.get_or_404(request_id)
    _archive_pipeline(True, req=req)
    flash('Request and its linked quote, jobs, and invoices were archived')
    return redirect(url_for('main.requests_list'))


@main_bp.route('/requests/<int:request_id>/unarchive', methods=['POST'])
@login_required
def unarchive_request(request_id):
    req = Request.query.get_or_404(request_id)
    _archive_pipeline(False, req=req)
    flash('Request and its linked quote, jobs, and invoices were restored')
    return redirect(url_for('main.requests_list', archived='1'))


@main_bp.route('/requests/<int:request_id>/files/<path:filename>')
@login_required
def download_request_file(request_id, filename):
    req = Request.query.get_or_404(request_id)
    directory = os.path.join(order_uploads_dir(), req.request_number or f'REQ-{req.id:04d}')
    file_path = _safe_join(directory, filename)
    if file_path is None or not os.path.isfile(file_path):
        abort(404)
    return send_file(file_path, as_attachment=True)


@main_bp.route('/quotes/<int:quote_id>/signed-copy')
@login_required
def download_signed_copy(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    if not quote.signed_copy_filename:
        abort(404)
    ext = os.path.splitext(quote.signed_copy_filename)[1]
    return send_file(
        os.path.join(signed_uploads_dir(), quote.signed_copy_filename),
        as_attachment=True, download_name=f'{quote.display_number}-signed{ext}',
    )
