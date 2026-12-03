"""Accounting export: invoice and payment CSVs for a date range (generic layout and
Xero-compatible layouts), plus a GST summary by Australian BAS quarter.

GST rules used here:
- Prices are treated as GST-inclusive (standard for Australian retail pricing), so when
  the business is registered for GST, ``GST = total / 11`` per invoice or payment and the
  ex-GST amount is the rest. When it isn't registered, GST is always 0.
- The Australian financial year runs 1 July – 30 June. Quarters: Q1 Jul–Sep, Q2 Oct–Dec,
  Q3 Jan–Mar, Q4 Apr–Jun. ``fy=2026`` means the year ending 30 June 2026 (FY2025–26).
- Invoices are dated by ``created_at`` (when issued). Drafts are never exported;
  cancelled invoices appear in the generic CSV with their status but never in the Xero
  import or the GST totals.
- Payments come from ``Payment`` rows. Invoices marked Paid by hand with no payment
  rows are included as one payment of the full total on ``paid_at``, flagged as such.
"""
import csv
import io
from datetime import date, datetime, timedelta

from flask import Blueprint, Response, request
from flask_login import login_required

from app.helpers import get_business_settings, log_audit, render_template
from app.models import Invoice, Payment

accounting_bp = Blueprint('accounting', __name__, url_prefix='/dash/accounting')

GST_RATE_DIVISOR = 11  # GST-inclusive amount / 11 = the 10% GST component
XERO_SALES_ACCOUNT = '200'  # Xero's default "Sales" account code (AU chart of accounts)

XERO_INVOICE_HEADER = [
    '*ContactName', 'EmailAddress', 'POAddressLine1', 'POAddressLine2', 'POAddressLine3',
    'POAddressLine4', 'POCity', 'PORegion', 'POPostalCode', 'POCountry', '*InvoiceNumber',
    'Reference', '*InvoiceDate', '*DueDate', 'InventoryItemCode', '*Description', '*Quantity',
    '*UnitAmount', 'Discount', '*AccountCode', '*TaxType', 'TrackingName1', 'TrackingOption1',
    'TrackingName2', 'TrackingOption2', 'Currency', 'BrandingTheme',
]
GENERIC_INVOICE_HEADER = ['Invoice Number', 'Reference', 'Date', 'Due Date', 'Client', 'Client Email',
                          'Subtotal (ex GST)', 'GST', 'Total', 'Amount Paid', 'Balance Due', 'Status']
GENERIC_PAYMENT_HEADER = ['Date', 'Invoice Number', 'Client', 'Amount', 'GST', 'Method', 'Reference', 'Source']
# Xero bank statement import layout ("precoded" CSV) — for reconciling received money.
XERO_PAYMENT_HEADER = ['*Date', '*Amount', 'Payee', 'Description', 'Reference']


# --- Helpers ------------------------------------------------------------------------

def gst_component(amount, registered):
    """GST included in a GST-inclusive amount (0 when not registered)."""
    if not registered or not amount:
        return 0.0
    return round(amount / GST_RATE_DIVISOR, 2)


def _csv_text(value):
    """Neutralise spreadsheet formula injection in free-text cells."""
    value = '' if value is None else str(value)
    return "'" + value if value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


def _money(v):
    return f'{(v or 0):.2f}'


def _au_date(d):
    return d.strftime('%d/%m/%Y') if d else ''


def financial_year_of(d):
    """FY label year (the June it ends in) for a date."""
    return d.year + 1 if d.month >= 7 else d.year


def fy_quarters(fy):
    """[(label, start_date, end_date_exclusive)] for financial year ending June ``fy``."""
    y = fy - 1
    return [
        (f'Q1 Jul–Sep {y}', date(y, 7, 1), date(y, 10, 1)),
        (f'Q2 Oct–Dec {y}', date(y, 10, 1), date(fy, 1, 1)),
        (f'Q3 Jan–Mar {fy}', date(fy, 1, 1), date(fy, 4, 1)),
        (f'Q4 Apr–Jun {fy}', date(fy, 4, 1), date(fy, 7, 1)),
    ]


def _parse_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def date_range_from_request(today=None):
    """(start, end) dates, both inclusive. Defaults to the current financial year to date."""
    today = today or date.today()
    start = _parse_date(request.args.get('start'))
    end = _parse_date(request.args.get('end'))
    if not start:
        start = date(financial_year_of(today) - 1, 7, 1)
    if not end:
        end = today
    if end < start:
        start, end = end, start
    return start, end


def _bounds(start, end):
    """Inclusive date range -> [start, end) datetimes."""
    return datetime.combine(start, datetime.min.time()), datetime.combine(end + timedelta(days=1), datetime.min.time())


def invoices_in_range(start, end, include_cancelled=True):
    lo, hi = _bounds(start, end)
    query = Invoice.query.filter(Invoice.created_at >= lo, Invoice.created_at < hi,
                                 Invoice.status != 'Draft')
    if not include_cancelled:
        query = query.filter(Invoice.status != 'Cancelled')
    return query.order_by(Invoice.created_at.asc(), Invoice.id.asc()).all()


def payments_in_range(start, end):
    """Dicts for money received in [start, end]: Payment rows plus hand-marked-paid
    invoices that have no payment rows. Oldest first."""
    lo, hi = _bounds(start, end)
    out = []
    for p in Payment.query.filter(Payment.paid_at >= lo, Payment.paid_at < hi).all():
        inv = p.invoice
        if inv is None or inv.status == 'Cancelled':
            continue
        out.append({
            'date': p.paid_at, 'invoice': inv, 'amount': p.amount or 0, 'method': p.method or '',
            'reference': p.reference or '', 'source': p.source or 'manual',
        })
    marked = Invoice.query.filter(Invoice.status == 'Paid', Invoice.paid_at.isnot(None),
                                  Invoice.paid_at >= lo, Invoice.paid_at < hi).all()
    for inv in marked:
        if inv.payments:
            continue
        out.append({
            'date': inv.paid_at, 'invoice': inv, 'amount': inv.total or 0,
            'method': inv.payment_method or '', 'reference': '', 'source': 'marked paid',
        })
    out.sort(key=lambda r: (r['date'], r['invoice'].id))
    return out


# --- Row builders (also used by tests) ----------------------------------------------

def generic_invoice_rows(start, end, registered):
    rows = []
    for inv in invoices_in_range(start, end):
        total = inv.total or 0
        gst = 0.0 if inv.status == 'Cancelled' else gst_component(total, registered)
        rows.append([
            _csv_text(inv.display_number), _csv_text(inv.reference_number or ''),
            inv.created_at.strftime('%Y-%m-%d'), inv.due_date.isoformat() if inv.due_date else '',
            _csv_text(inv.client.name if inv.client else ''), _csv_text(inv.client.email if inv.client else ''),
            _money(total - gst), _money(gst), _money(total),
            _money(inv.amount_paid if inv.payments else (total if inv.status == 'Paid' else 0)),
            _money(inv.balance_due), inv.status,
        ])
    return rows


def xero_invoice_rows(start, end, registered):
    """Xero "Sales invoice import" rows: one row per line item, the same invoice number
    repeated. Amounts are GST-inclusive — choose "Tax inclusive" when importing. Any
    difference between the line items and the invoice total (payment surcharges) goes on
    its own "Surcharge" line so the imported invoice total matches."""
    tax_type = 'GST on Income' if registered else 'BAS Excluded'
    rows = []
    for inv in invoices_in_range(start, end, include_cancelled=False):
        contact = inv.client.name if inv.client and inv.client.name else 'Unknown customer'
        email = inv.client.email if inv.client else ''
        due = inv.due_date or inv.created_at.date()
        lines = [((item.description or 'Item').strip() or 'Item', item.unit_price or 0) for item in inv.items]
        diff = round((inv.total or 0) - sum(amount for _, amount in lines), 2)
        if not lines:
            lines = [(f'Invoice {inv.display_number}', inv.total or 0)]
        elif abs(diff) >= 0.01:
            lines.append(('Surcharge', diff))
        for description, amount in lines:
            row = dict.fromkeys(XERO_INVOICE_HEADER, '')
            row.update({
                '*ContactName': _csv_text(contact), 'EmailAddress': _csv_text(email or ''),
                '*InvoiceNumber': _csv_text(inv.display_number),
                'Reference': _csv_text(inv.reference_number or ''),
                '*InvoiceDate': _au_date(inv.created_at), '*DueDate': _au_date(due),
                '*Description': _csv_text(description), '*Quantity': '1', '*UnitAmount': _money(amount),
                '*AccountCode': XERO_SALES_ACCOUNT, '*TaxType': tax_type, 'Currency': 'AUD',
            })
            rows.append([row[h] for h in XERO_INVOICE_HEADER])
    return rows


def generic_payment_rows(start, end, registered):
    rows = []
    for p in payments_in_range(start, end):
        inv = p['invoice']
        rows.append([
            p['date'].strftime('%Y-%m-%d'), _csv_text(inv.display_number),
            _csv_text(inv.client.name if inv.client else ''), _money(p['amount']),
            _money(gst_component(p['amount'], registered)), _csv_text(p['method']),
            _csv_text(p['reference']), p['source'],
        ])
    return rows


def xero_payment_rows(start, end, registered):
    rows = []
    for p in payments_in_range(start, end):
        inv = p['invoice']
        rows.append([
            _au_date(p['date']), _money(p['amount']), _csv_text(inv.client.name if inv.client else ''),
            _csv_text(f"Payment for invoice {inv.display_number}" + (f" ({p['method']})" if p['method'] else '')),
            _csv_text(inv.display_number),
        ])
    return rows


def gst_summary(fy):
    """Per-quarter totals for financial year ``fy`` (ending June ``fy``).

    ``invoiced`` / ``invoiced_gst``: GST-inclusive sales on invoices issued in the quarter
    (accruals basis). ``received`` / ``received_gst``: money received in the quarter (cash
    basis). Use whichever matches how you report on your BAS (G1 = total sales, 1A = GST
    on sales)."""
    quarters = []
    for label, start, end_excl in fy_quarters(fy):
        end = end_excl - timedelta(days=1)
        invoices = invoices_in_range(start, end, include_cancelled=False)
        payments = payments_in_range(start, end)
        quarters.append({
            'label': label, 'start': start, 'end': end,
            'invoice_count': len(invoices),
            'invoiced': round(sum(i.total or 0 for i in invoices), 2),
            'invoiced_gst': round(sum(gst_component(i.total or 0, True) for i in invoices), 2),
            'received': round(sum(p['amount'] for p in payments), 2),
            'received_gst': round(sum(gst_component(p['amount'], True) for p in payments), 2),
        })
    totals = {k: round(sum(q[k] for q in quarters), 2)
              for k in ('invoiced', 'invoiced_gst', 'received', 'received_gst')}
    totals['invoice_count'] = sum(q['invoice_count'] for q in quarters)
    return quarters, totals


# --- Routes -------------------------------------------------------------------------

def _csv_response(filename, header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"'})


def _fy_from_request(today=None):
    today = today or date.today()
    current = financial_year_of(today)
    fy = request.args.get('fy', type=int) or current
    return min(max(fy, 2000), current + 1), current


@accounting_bp.route('/')
@login_required
def index():
    business = get_business_settings()
    start, end = date_range_from_request()
    fy, current_fy = _fy_from_request()
    quarters = totals = None
    if business.gst_registered:
        quarters, totals = gst_summary(fy)
    return render_template(
        'accounting.html', business=business, start=start, end=end, fy=fy,
        fy_options=list(range(current_fy, current_fy - 6, -1)), quarters=quarters, totals=totals,
        invoice_count=len(invoices_in_range(start, end)), payment_count=len(payments_in_range(start, end)),
    )


EXPORT_KINDS = {
    ('invoices', 'generic'): (GENERIC_INVOICE_HEADER, generic_invoice_rows, 'invoices'),
    ('invoices', 'xero'): (XERO_INVOICE_HEADER, xero_invoice_rows, 'xero-sales-invoices'),
    ('payments', 'generic'): (GENERIC_PAYMENT_HEADER, generic_payment_rows, 'payments'),
    ('payments', 'xero'): (XERO_PAYMENT_HEADER, xero_payment_rows, 'xero-bank-statement'),
}


@accounting_bp.route('/<kind>.csv')
@login_required
def export(kind):
    fmt = request.args.get('format', 'generic')
    if (kind, fmt) not in EXPORT_KINDS:
        return Response('Unknown export.', status=404)
    header, builder, stem = EXPORT_KINDS[(kind, fmt)]
    business = get_business_settings()
    start, end = date_range_from_request()
    rows = builder(start, end, bool(business.gst_registered))
    log_audit('accounting_exported', target_type=kind, detail=f'{fmt} {start}..{end} {len(rows)} rows')
    return _csv_response(f'{stem}-{start:%Y%m%d}-{end:%Y%m%d}.csv', header, rows)


@accounting_bp.route('/gst.csv')
@login_required
def gst_csv():
    business = get_business_settings()
    if not business.gst_registered:
        return Response('GST is not enabled for this business.', status=404)
    fy, _ = _fy_from_request()
    quarters, totals = gst_summary(fy)
    rows = [[q['label'], q['start'].isoformat(), q['end'].isoformat(), q['invoice_count'],
             _money(q['invoiced']), _money(q['invoiced_gst']), _money(q['received']), _money(q['received_gst'])]
            for q in quarters]
    rows.append([f'FY{fy - 1}–{str(fy)[-2:]} total', '', '', totals['invoice_count'], _money(totals['invoiced']),
                 _money(totals['invoiced_gst']), _money(totals['received']), _money(totals['received_gst'])])
    header = ['Quarter', 'From', 'To', 'Invoices', 'Sales invoiced (inc GST)', 'GST on invoiced sales',
              'Received (inc GST)', 'GST on received']
    log_audit('accounting_exported', target_type='gst', detail=f'FY{fy}')
    return _csv_response(f'gst-summary-fy{fy}.csv', header, rows)
