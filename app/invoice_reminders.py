"""Automatic invoice reminder emails.

The business sets a schedule of day offsets relative to an invoice's due date
under Settings > Email (default: 3 days before, on the day, 7 days after). The
`flask send-reminders` CLI command — run daily from an external cron job, the
same way as `send-feedback-surveys` and `send-overdue-reminders` (this app has
no built-in scheduler) — emails each eligible client once per offset and logs
the send in the InvoiceReminder table so it never repeats.

Eligible invoices: not archived, not Draft/Paid/Cancelled, a due date set, a
balance still owing, a client email on file, and "Send reminders" left on.

Only the latest offset that has been reached is ever sent, and only within
GRACE_DAYS of the day it fell on. So switching the feature on (or missing a
few cron runs) never sends a burst of stale "due in 3 days" emails for
invoices that are already weeks overdue.
"""
from datetime import date, datetime, timedelta

from flask import url_for

from app import db
from app.models import Invoice, InvoiceReminder

DEFAULT_OFFSETS = (-3, 0, 7)
GRACE_DAYS = 3
MAX_OFFSET = 365


def parse_offsets(raw):
    """'-3, 0, 7' -> [-3, 0, 7]. Accepts commas/spaces/semicolons and a leading
    '+'; ignores junk and out-of-range values; sorted and de-duplicated. None or
    blank means the defaults; text with no valid numbers means no reminders."""
    if raw is None or not str(raw).strip():
        return list(DEFAULT_OFFSETS)
    offsets = set()
    for part in str(raw).replace(';', ',').replace(' ', ',').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError:
            continue
        if -MAX_OFFSET <= value <= MAX_OFFSET:
            offsets.add(value)
    return sorted(offsets)


def format_offsets(offsets):
    return ', '.join(f'{o:+d}' if o else '0' for o in offsets)


def describe_offset(offset):
    if offset == 0:
        return 'On the due date'
    n = abs(offset)
    unit = 'day' if n == 1 else 'days'
    return f'{n} {unit} {"before" if offset < 0 else "after"} due'


def is_eligible(invoice):
    return bool(
        not invoice.archived
        and invoice.status not in ('Draft', 'Paid', 'Cancelled')
        and invoice.send_reminders is not False
        and invoice.due_date
        and invoice.client and invoice.client.email
        and invoice.balance_due > 0
    )


def offset_due(invoice, offsets, today=None):
    """The schedule offset that should be sent for this invoice today, or None.
    Ignores eligibility (see is_eligible) — just the date arithmetic and the
    once-only log."""
    today = today or date.today()
    if not invoice.due_date or not offsets:
        return None
    reached = [o for o in offsets if invoice.due_date + timedelta(days=o) <= today]
    if not reached:
        return None
    offset = max(reached)
    fell_on = invoice.due_date + timedelta(days=offset)
    if (today - fell_on).days > GRACE_DAYS:
        return None
    # Don't remind about an invoice before (or on the day) it was issued.
    if invoice.created_at and fell_on <= invoice.created_at.date() and offset < 0:
        return None
    if any(r.offset_days == offset for r in invoice.reminders):
        return None
    return offset


def reminders_due(business, today=None):
    """[(invoice, offset)] for every reminder to send now, plus the list of
    invoices that would have had one but have no client email."""
    offsets = parse_offsets(business.invoice_reminder_offsets)
    candidates = Invoice.query.filter(
        Invoice.archived.isnot(True),
        Invoice.status.notin_(['Draft', 'Paid', 'Cancelled']),
        Invoice.due_date.isnot(None),
        Invoice.send_reminders.isnot(False),
    ).order_by(Invoice.due_date).all()
    due, no_email = [], []
    for invoice in candidates:
        if invoice.balance_due <= 0:
            continue
        offset = offset_due(invoice, offsets, today)
        if offset is None:
            continue
        if not invoice.client or not invoice.client.email:
            no_email.append(invoice)
            continue
        due.append((invoice, offset))
    return due, no_email


def reminder_context(invoice, business, offset, today=None):
    today = today or date.today()
    days = (invoice.due_date - today).days if invoice.due_date else 0
    context = {
        'client_name': invoice.client.name if invoice.client else '',
        'business_name': business.name or '',
        'document_number': invoice.client_number,
        'total': f'{(invoice.total or 0):,.2f}',
        'balance_due': f'{invoice.balance_due:,.2f}',
        'amount_paid': f'{invoice.amount_paid:,.2f}' if invoice.amount_paid > 0 else '',
        'due_date': invoice.due_date.strftime('%d %B %Y') if invoice.due_date else '',
        'days_until_due': str(max(days, 0)),
        'days_overdue': str(max(-days, 0)),
        'message': (business.invoice_reminder_message or '').strip(),
    }
    if invoice.pay_token:
        context['invoice_link'] = url_for('public.pay_invoice', token=invoice.pay_token, _external=True)
    return context


def send_scheduled_reminder(invoice, business, offset, today=None):
    """Email one scheduled reminder (invoice PDF attached) and log it. Raises
    EmailNotConfiguredError if SMTP isn't set up; nothing is logged on failure."""
    from app.helpers import default_email_html, html_to_text, send_document_email
    from app.main import _invoice_pdf_bytes

    context = reminder_context(invoice, business, offset, today)
    if offset < 0:
        subject = f'Upcoming payment: invoice {invoice.client_number} is due {context["due_date"]}'
    elif offset == 0:
        subject = f'Invoice {invoice.client_number} is due today'
    else:
        subject = f'Overdue: invoice {invoice.client_number} from {business.name or "us"}'
    html_body = default_email_html('invoice_reminder', context, business)
    send_document_email(
        business, invoice.client.email,
        subject=subject, body_text=html_to_text(html_body), html_body=html_body,
        pdf_bytes=_invoice_pdf_bytes(invoice), filename=f'{invoice.client_number}.pdf',
    )
    now = datetime.utcnow()
    db.session.add(InvoiceReminder(
        invoice_id=invoice.id, offset_days=offset, sent_at=now,
        amount_due=invoice.balance_due, email=invoice.client.email,
    ))
    # Keeps `send-overdue-reminders` from doubling up on the same invoice this week.
    invoice.last_reminder_sent_at = now
    db.session.commit()


def run_reminders(business, today=None, dry_run=False):
    """Send everything that's due. Returns (sent, skipped_no_email, failed) as lists
    of display strings. Raises EmailNotConfiguredError straight away if SMTP is missing."""
    from app.helpers import EmailNotConfiguredError

    due, no_email = reminders_due(business, today)
    sent, failed = [], []
    for invoice, offset in due:
        label = f'{invoice.display_number} ({describe_offset(offset).lower()})'
        if dry_run:
            sent.append(label)
            continue
        try:
            send_scheduled_reminder(invoice, business, offset, today)
            sent.append(label)
        except EmailNotConfiguredError:
            db.session.rollback()
            raise
        except Exception as e:  # one bad invoice shouldn't stop the run
            db.session.rollback()
            failed.append(f'{invoice.display_number} ({e})')
    return sent, [inv.display_number for inv in no_email], failed


def schedule_for(invoice, business):
    """Rows for the invoice page: each scheduled step with its date and the
    reminder that went out for it (if any), plus any logged sends for steps that
    have since been removed from the schedule."""
    offsets = parse_offsets(business.invoice_reminder_offsets)
    sent = {r.offset_days: r for r in invoice.reminders}
    rows = []
    for offset in sorted(set(offsets) | set(sent)):
        rows.append({
            'offset': offset,
            'label': describe_offset(offset),
            'date': invoice.due_date + timedelta(days=offset) if invoice.due_date else None,
            'reminder': sent.get(offset),
            'scheduled': offset in offsets,
        })
    return rows
