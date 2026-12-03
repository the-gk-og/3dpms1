"""Online card payments via Stripe Checkout — the shared rules.

The invoice Checkout flow itself lives in app/public.py (`pay_invoice`, its success page
and the `/webhooks/stripe` endpoint) and records payments through app/payments.py. This
module holds the pieces several places need:

* `stripe_ready(business)` — the single "show Pay buttons?" switch: Stripe is turned on in
  Settings and a secret key is saved. Everything that links to Checkout asks this, so with
  Stripe unconfigured (or switched off) no Pay button appears anywhere.
* `card_fee_percent(invoice, business)` — the optional "pass the card fee on" percentage,
  applied only when the invoice doesn't already carry its own Stripe surcharge.
* Deposit rules for quotes accepted online: first-time customers pay a deposit on jobs
  over a small threshold ($5 by default), customers who've paid us before only on bigger
  jobs ($50). `quote_deposit_due` decides; `deposit_invoice_for_quote` turns the accepted
  quote into a Sent invoice with that deposit so the normal invoice Checkout (and webhook,
  and part-payment bookkeeping) handles the rest.
"""
from app import db
from app.models import Invoice

DEFAULT_DEPOSIT_PERCENT = 50.0
DEFAULT_NEW_CLIENT_OVER = 5.0
DEFAULT_TRUSTED_CLIENT_OVER = 50.0


def _num(value, default):
    return default if value is None else float(value)


def stripe_ready(business):
    """True when online card payments should be offered. NULL switch counts as on so
    installs that already had a secret key saved keep their Pay links."""
    return bool(business and business.stripe_secret_key
                and getattr(business, 'stripe_checkout_enabled', True) is not False)


def mask_secret(value):
    """'sk_test_…a1b2' — enough to recognise which key is saved, never the key itself."""
    if not value:
        return ''
    value = str(value)
    prefix = ''
    for p in ('sk_test_', 'sk_live_', 'rk_test_', 'rk_live_', 'whsec_'):
        if value.startswith(p):
            prefix = p
            break
    return f'{prefix}…{value[-4:]}' if len(value) > len(prefix) + 4 else f'{prefix}…'


def key_mode(key):
    """'test' / 'live' / None from a Stripe key's prefix."""
    if not key:
        return None
    if '_test_' in key:
        return 'test'
    if '_live_' in key:
        return 'live'
    return None


def card_fee_percent(invoice, business):
    """Extra % to add at Checkout for the business-wide "pass card fee to customer"
    setting. Invoices that list Stripe as a payment method already handle their own
    Stripe surcharge (baked into the total, or added on top in pay_invoice), so they
    get nothing extra here — never charge the fee twice."""
    pct = getattr(business, 'stripe_card_fee_percent', None) or 0
    if pct <= 0:
        return 0.0
    methods = [m.strip() for m in (invoice.payment_method or '').split(',') if m.strip()]
    if 'Stripe' in methods:
        return 0.0
    return float(pct)


# --------------------------------------------------------------- quote deposits

def is_returning_client(client):
    """'Trusted' = has at least one invoice that's been paid in full."""
    if not client:
        return False
    return Invoice.query.filter_by(client_id=client.id, status='Paid').first() is not None


def quote_deposit_percent(quote, business):
    """Deposit % this quote needs (0 = none) under the business's deposit rules."""
    total = quote.total or 0
    pct = _num(getattr(business, 'deposit_percent_default', None), DEFAULT_DEPOSIT_PERCENT)
    if pct <= 0 or total <= 0:
        return 0.0
    if is_returning_client(quote.client):
        threshold = _num(getattr(business, 'deposit_trusted_client_over', None), DEFAULT_TRUSTED_CLIENT_OVER)
    else:
        threshold = _num(getattr(business, 'deposit_new_client_over', None), DEFAULT_NEW_CLIENT_OVER)
    return min(pct, 100.0) if total > threshold else 0.0


def quote_deposit_amount(quote, business):
    return round((quote.total or 0) * quote_deposit_percent(quote, business) / 100, 2)


def quote_invoice(quote):
    return Invoice.query.filter_by(quote_id=quote.id).first()


def quote_deposit_state(quote, business):
    """What the accepted-quote page should show: None (nothing), 'due' (Pay deposit
    button), or 'paid' (deposit / payment already received)."""
    if not quote.accepted_at or not stripe_ready(business):
        return None
    invoice = quote_invoice(quote)
    if invoice is not None:
        if invoice.status == 'Paid' or invoice.amount_paid > 0:
            return 'paid'
        if invoice.status == 'Cancelled' or not invoice.stripe_enabled:
            return None
    if quote_deposit_percent(quote, business) <= 0:
        return None
    return 'due'


def deposit_invoice_for_quote(quote, business):
    """The invoice the quote deposit is paid against: the quote's existing invoice if
    staff already made one, otherwise a new Sent invoice copied from the quote (same as
    the dashboard's Convert to Invoice). Sets the deposit % if it has none. Commits."""
    from app.helpers import (generate_invoice_number, generate_reference_number,
                             copy_quote_items_to_invoice)
    pct = quote_deposit_percent(quote, business)
    invoice = quote_invoice(quote)
    if invoice is None:
        invoice = Invoice(
            invoice_number=generate_invoice_number(),
            reference_number=quote.reference_number or generate_reference_number(),
            client=quote.client, quote_id=quote.id, status='Sent',
        )
        copy_quote_items_to_invoice(quote, invoice)
        db.session.add(invoice)
        if not quote.reference_number:
            quote.reference_number = invoice.reference_number
    elif invoice.status == 'Draft':
        invoice.status = 'Sent'
    if not invoice.deposit_percent and pct > 0:
        invoice.deposit_percent = pct
    db.session.commit()
    return invoice
