from datetime import datetime
import secrets
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

from app import db
from app.crypto import EncryptedString


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    two_factor_enabled = db.Column(db.Boolean, default=False)
    totp_secret = db.Column(EncryptedString(200))
    google_sub = db.Column(db.String(255), unique=True, index=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class BusinessSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, default='Your Business')
    address = db.Column(db.String(500))
    abn = db.Column(db.String(20))
    contact_email = db.Column(db.String(200))
    email = db.Column(db.String(200))
    phone = db.Column(db.String(50))
    website = db.Column(db.String(200))
    logo_path = db.Column(db.String(200))
    quote_header = db.Column(db.Text)
    quote_footer = db.Column(db.Text)
    invoice_header = db.Column(db.Text)
    invoice_footer = db.Column(db.Text)
    payment_terms = db.Column(db.Text)
    terms_of_service = db.Column(db.Text)
    privacy_policy = db.Column(db.Text)
    # Public About page — tagline is a one-liner under the heading, about_text is Markdown
    about_tagline = db.Column(db.String(300))
    about_text = db.Column(db.Text)
    # Filament at or below this many grams (summed across spools) is flagged as low stock
    low_stock_threshold_g = db.Column(db.Float, default=200.0)
    # Automatic feedback surveys — sent by the `flask send-feedback-surveys` CLI
    # command (run daily from an external cron) this many days after a job is completed.
    auto_survey_enabled = db.Column(db.Boolean, default=False)
    auto_survey_delay_days = db.Column(db.Integer, default=3)
    # Automatic invoice reminders — sent by the `flask send-reminders` CLI command
    # (run daily from an external cron). Offsets are days relative to the due date,
    # comma-separated: negative = before, 0 = on the day, positive = after.
    invoice_reminders_enabled = db.Column(db.Boolean, default=False)
    invoice_reminder_offsets = db.Column(db.String(200), default='-3,0,7')
    invoice_reminder_message = db.Column(db.Text)
    hourly_rate = db.Column(db.Float, default=0.0)
    # Payment details
    pay_id = db.Column(db.String(200))
    bank_name = db.Column(db.String(200))
    bank_account_name = db.Column(db.String(200))
    bank_bsb = db.Column(db.String(20))
    bank_account_number = db.Column(db.String(50))
    paypal_email = db.Column(db.String(200))
    stripe_link = db.Column(db.String(500))
    stripe_secret_key = db.Column(EncryptedString(500))
    stripe_webhook_secret = db.Column(EncryptedString(500))
    smtp_host = db.Column(db.String(200))
    smtp_port = db.Column(db.Integer, default=587)
    smtp_username = db.Column(db.String(200))
    smtp_password = db.Column(EncryptedString(500))
    smtp_from_email = db.Column(db.String(200))
    # Default surcharge % applied per payment method (used to prefill new quotes/invoices)
    surcharge_bank_transfer = db.Column(db.Float, default=0.0)
    surcharge_pay_id = db.Column(db.Float, default=0.0)
    surcharge_cash = db.Column(db.Float, default=0.0)
    surcharge_eft = db.Column(db.Float, default=0.0)
    surcharge_credit_card = db.Column(db.Float, default=0.0)
    surcharge_stripe = db.Column(db.Float, default=0.0)
    # Custom email templates (optional — falls back to a plain-text default when blank)
    quote_email_subject = db.Column(db.String(300))
    quote_email_body_html = db.Column(db.Text)
    invoice_email_subject = db.Column(db.String(300))
    invoice_email_body_html = db.Column(db.Text)
    job_complete_email_subject = db.Column(db.String(300))
    job_complete_email_body_html = db.Column(db.Text)
    overdue_reminder_email_subject = db.Column(db.String(300))
    overdue_reminder_email_body_html = db.Column(db.Text)
    # Admin notifications (sent to you, not the client) — same optional-HTML pattern
    contact_notification_email_subject = db.Column(db.String(300))
    contact_notification_email_body_html = db.Column(db.Text)
    order_notification_email_subject = db.Column(db.String(300))
    order_notification_email_body_html = db.Column(db.Text)
    invoice_paid_notification_email_subject = db.Column(db.String(300))
    invoice_paid_notification_email_body_html = db.Column(db.Text)
    signed_quote_notification_email_subject = db.Column(db.String(300))
    signed_quote_notification_email_body_html = db.Column(db.Text)
    # Which owner notifications to send (see OWNER_NOTIFICATIONS in app/helpers.py).
    # NULL is treated as on, so existing installs keep getting everything.
    notify_new_order = db.Column(db.Boolean, default=True)
    notify_contact = db.Column(db.Boolean, default=True)
    notify_signed_quote = db.Column(db.Boolean, default=True)
    notify_feedback = db.Column(db.Boolean, default=True)
    notify_payments = db.Column(db.Boolean, default=True)
    # Cloudflare Turnstile (bot protection) — optional, forms skip verification if unset
    turnstile_site_key = db.Column(db.String(200))
    turnstile_secret_key = db.Column(EncryptedString(500))
    payment_terms_font_size = db.Column(db.Float, default=9.0)
    tos_font_size = db.Column(db.Float, default=8.0)
    # Google OAuth (optional) — dashboard login as an alternative to password auth.
    # Only ever links to an existing User matched by email; never creates one, so
    # the app's "no public sign-up" invariant holds regardless of who has a Google account.
    google_oauth_client_id = db.Column(db.String(300))
    google_oauth_client_secret = db.Column(EncryptedString(500))
    # Instant estimate on the public order form (see app/estimate.py for the model)
    instant_estimate_enabled = db.Column(db.Boolean, default=False)
    estimate_fill_factor = db.Column(db.Float, default=0.35)  # shell + infill share of a solid part
    estimate_grams_per_hour = db.Column(db.Float, default=12.0)
    estimate_max_mm = db.Column(db.Float, default=256.0)  # largest build dimension; bigger warns
    # Multi-material / clean-support allowances (see combined_estimate in app/estimate.py)
    estimate_mm_waste_pct = db.Column(db.Float, default=10.0)
    estimate_mm_time_pct = db.Column(db.Float, default=15.0)
    estimate_support_pct = db.Column(db.Float, default=5.0)
    estimate_support_filament_id = db.Column(db.Integer, db.ForeignKey('filament.id'))
    estimate_per_part_fee = db.Column(db.Float, default=0.0)  # $ added per object in an estimate
    # Accounting (see app/accounting.py). When registered, invoice totals are treated as
    # GST-inclusive at 10% (GST = total / 11) in exports and the quarterly GST summary.
    gst_registered = db.Column(db.Boolean, default=False)
    # Automatic backups (see app/backup.py) — how many backup zips to keep.
    backup_keep_count = db.Column(db.Integer, default=14)
    # Customer-facing "we've got your order" email
    order_confirmation_email_subject = db.Column(db.String(300))
    order_confirmation_email_body_html = db.Column(db.Text)
    # Customer portal (/account) — off by default; when off every /account route 404s.
    portal_enabled = db.Column(db.Boolean, default=False)
    portal_sign_in_email_subject = db.Column(db.String(300))
    portal_sign_in_email_body_html = db.Column(db.Text)
    # Online card payments via Stripe Checkout (see app/stripe_checkout.py). The switch's
    # NULL counts as on, so installs that already saved a secret key keep their Pay links.
    stripe_publishable_key = db.Column(db.String(200))
    stripe_checkout_enabled = db.Column(db.Boolean, default=True)
    stripe_card_fee_percent = db.Column(db.Float, default=0.0)  # optional fee passed to the customer
    # Deposit rules for quotes accepted online: new customers over $X, returning over $Y
    deposit_percent_default = db.Column(db.Float, default=50.0)
    deposit_new_client_over = db.Column(db.Float, default=5.0)
    deposit_trusted_client_over = db.Column(db.Float, default=50.0)
    # Shipping & order messages (see app/shipping.py, app/messages.py).
    # postage_bands is a JSON list of {"max_g": float, "price": float}, lightest first.
    postage_bands = db.Column(db.Text)
    postage_packaging_g = db.Column(db.Float, default=150.0)
    notify_customer_message = db.Column(db.Boolean, default=True)
    # Weight of an empty spool (g) — subtracted from a scale reading on the spool
    # quick-log page to get the filament left. A spool's own tare_weight_g wins.
    empty_spool_weight_g = db.Column(db.Float, default=250.0)


class Material(db.Model):
    """A material type (e.g. "PLA Matte" by Bambu) — the template for its colours.

    Holds the defaults its colours inherit (prices, density) and what customers see
    when picking a material on the order form. Each colour is a Filament row with its
    own stock/spools; a colour can override the prices (Filament.custom_pricing).
    See app/materials.py for templates and how values flow down to colours.
    """
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    brand = db.Column(db.String(100))
    density = db.Column(db.Float)                 # g/cm³, used by instant estimates
    cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    price_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    description = db.Column(db.String(300))       # short, customer-facing
    notes = db.Column(db.Text)                    # staff-only
    is_other = db.Column(db.Boolean, default=False)   # the "Other" catch-all category
    active = db.Column(db.Boolean, default=True)      # offered on the order form
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    colors = db.relationship('Filament', backref='material_type', lazy=True,
                             order_by='Filament.color')

    @property
    def display_name(self):
        return f'{self.name} ({self.brand})' if self.brand else self.name

    @property
    def total_remaining_g(self):
        return sum(c.total_remaining_g for c in self.colors)

    @property
    def in_stock_colors(self):
        return [c for c in self.colors if c.in_stock]


class Filament(db.Model):
    """One colour of a material type (see Material) — the thing that has spools and
    stock and is referenced by quote/invoice items. name/material/brand and (unless
    custom_pricing) the prices are kept in sync with its Material by app/materials.py,
    so older code that reads them directly keeps working."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    brand = db.Column(db.String(100))
    material = db.Column(db.String(50))
    color = db.Column(db.String(50))
    cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    price_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    charge_per_gram = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    material_id = db.Column(db.Integer, db.ForeignKey('material.id'))
    color_hex = db.Column(db.String(7))           # swatch colour, '#rrggbb'
    custom_pricing = db.Column(db.Boolean, default=False)  # True = own prices, not the material's
    spools = db.relationship('FilamentSpool', backref='filament', lazy=True, cascade='all, delete-orphan')

    @property
    def density(self):
        m = self.material_type
        return m.density if m and m.density else None

    @property
    def swatch(self):
        from app.materials import guess_hex
        return self.color_hex or guess_hex(self.color or self.name)

    @property
    def sell_price_per_kg(self):
        if self.price_per_kg > 0:
            return self.price_per_kg
        if self.charge_per_gram > 0:
            return self.charge_per_gram * 1000
        return self.cost_per_kg

    @property
    def total_remaining_g(self):
        return sum(s.weight_remaining_g for s in self.spools)

    @property
    def in_stock(self):
        return self.total_remaining_g > 0

    @property
    def total_spools(self):
        return len(self.spools)

    @property
    def total_weight_g(self):
        return sum(s.weight_remaining_g for s in self.spools)

    @property
    def material_emoji(self):
        emojis = {
            'PLA': '🌿', 'ABS': '🔥', 'PETG': '💎', 'TPU': '🧊',
            'Nylon': '⚙️', 'Carbon Fiber': '🏎️', 'Wood': '🪵', 'Resin': '💧',
        }
        return emojis.get(self.material or '', '🎨')


class FilamentSpool(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    filament_id = db.Column(db.Integer, db.ForeignKey('filament.id'), nullable=False)
    initial_weight_g = db.Column(db.Float, nullable=False, default=1000.0)
    weight_remaining_g = db.Column(db.Float, nullable=False, default=1000.0)
    purchase_cost = db.Column(db.Float, default=0.0)
    location = db.Column(db.String(100))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    tare_weight_g = db.Column(db.Float)  # empty-spool weight; None = the business default

    @property
    def used_percent(self):
        if self.initial_weight_g <= 0:
            return 0
        return max(0, min(100, (1 - self.weight_remaining_g / self.initial_weight_g) * 100))


class Client(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    phone = db.Column(db.String(50))
    email = db.Column(db.String(200))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Quote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    quote_number = db.Column(db.String(50), unique=True)
    reference_number = db.Column(db.String(50), index=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client', backref='quotes')
    status = db.Column(db.String(50), default='Draft')
    total = db.Column(db.Float, default=0.0)
    notes = db.Column(db.Text)
    internal_notes = db.Column(db.Text)  # staff-only — Markdown, never shown to the client or printed
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    digital_signature_enabled = db.Column(db.Boolean, default=False)
    payment_method = db.Column(db.String(200), default='Bank Transfer')
    surcharge_percent = db.Column(db.Float, default=0.0)
    surcharge_overrides = db.Column(db.Text, default='{}')
    markup_percent = db.Column(db.Float, default=0.0)
    show_markup_to_client = db.Column(db.Boolean, default=False)
    version = db.Column(db.String(20), default='1')
    version_history = db.Column(db.Text)
    valid_until = db.Column(db.Date)
    upload_token = db.Column(db.String(64), unique=True, index=True)
    signed_copy_filename = db.Column(db.String(300))
    signed_copy_uploaded_at = db.Column(db.DateTime)
    notify_me = db.Column(db.Boolean, default=False)
    archived = db.Column(db.Boolean, default=False)
    # Accepted online from the public quote page (typed name + tick box) — see public.py.
    accepted_at = db.Column(db.DateTime)
    accepted_name = db.Column(db.String(200))
    accepted_ip = db.Column(db.String(64))
    accepted_user_agent = db.Column(db.String(300))
    accepted_version = db.Column(db.String(20))
    # Discount code snapshot (see app/discounts.py) — applied after markup, before surcharge.
    discount_code = db.Column(db.String(40))
    discount_kind = db.Column(db.String(10))  # 'percent' | 'fixed'
    discount_value = db.Column(db.Float, default=0.0)
    items = db.relationship('QuoteItem', backref='quote', lazy=True, cascade='all, delete-orphan')

    @property
    def display_number(self):
        return self.quote_number or f'Q-{self.id:04d}'

    @property
    def client_number(self):
        """Client-facing identifier — the shared reference number if one has been
        assigned, falling back to the internal document number for older records
        that predate the reference-number system."""
        return self.reference_number or self.display_number

    @property
    def subtotal(self):
        return sum(item.unit_price for item in self.items)

    @property
    def is_expired(self):
        from datetime import date
        return bool(self.valid_until) and self.valid_until < date.today() and self.status in ('Draft', 'Sent')

    @property
    def surcharge_map(self):
        import json
        try:
            return json.loads(self.surcharge_overrides or '{}')
        except (ValueError, TypeError):
            return {}

    @property
    def discount_amount(self):
        """Dollar value of the discount code on this document (0 when none)."""
        from app.discounts import document_discount_amount
        return document_discount_amount(self)

    @property
    def originating_request(self):
        """The public order-form Request this quote was converted from, if any."""
        return Request.query.filter_by(quote_id=self.id).first()


def _line_item_detail(item):
    """Human-readable summary of a line item, used in both the UI and the PDF."""
    if item.item_type == 'flat':
        qty = item.quantity if item.quantity is not None else 1
        return f'Qty {qty:g} × ${item.rate or 0:,.2f}'
    if item.item_type == 'hourly':
        hrs = item.quantity if item.quantity is not None else 0
        return f'{hrs:g}h × ${item.rate or 0:,.2f}/hr'
    parts = []
    if item.weight_g:
        label = f'{item.weight_g:.0f}g'
        if item.filament:
            label += f' {item.filament.name}'
        parts.append(label)
    if item.print_time_hours:
        parts.append(f'{item.print_time_hours:.1f}h print')
    if item.hardware_cost:
        parts.append(f'${item.hardware_cost:,.2f} hardware')
    return ' · '.join(parts) if parts else '—'


class QuoteItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    description = db.Column(db.String(200))
    item_type = db.Column(db.String(20), default='print')  # 'print', 'flat', 'hourly'
    weight_g = db.Column(db.Float, default=0.0)
    filament_id = db.Column(db.Integer, db.ForeignKey('filament.id'))
    filament = db.relationship('Filament')
    hardware_cost = db.Column(db.Float, default=0.0)
    print_time_hours = db.Column(db.Float, default=0.0)
    quantity = db.Column(db.Float, default=1.0)
    rate = db.Column(db.Float, default=0.0)
    unit_price = db.Column(db.Float, default=0.0)

    @property
    def detail_line(self):
        return _line_item_detail(self)


class Invoice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    invoice_number = db.Column(db.String(50), unique=True)
    reference_number = db.Column(db.String(50), index=True)
    pay_token = db.Column(db.String(64), unique=True, index=True, default=lambda: secrets.token_hex(32))
    stripe_enabled = db.Column(db.Boolean, default=True, nullable=False)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client', backref='invoices')
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    quote = db.relationship('Quote', backref='invoices')
    status = db.Column(db.String(50), default='Draft')
    total = db.Column(db.Float, default=0.0)
    payment_method = db.Column(db.String(200), default='Bank Transfer')
    surcharge_percent = db.Column(db.Float, default=0.0)
    surcharge_overrides = db.Column(db.Text, default='{}')
    markup_percent = db.Column(db.Float, default=0.0)
    show_markup_to_client = db.Column(db.Boolean, default=False)
    notify_me = db.Column(db.Boolean, default=False)
    notes = db.Column(db.Text)
    internal_notes = db.Column(db.Text)  # staff-only — Markdown, never shown to the client or printed
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    version = db.Column(db.String(20), default='1')
    version_history = db.Column(db.Text)
    due_date = db.Column(db.Date)
    paid_at = db.Column(db.DateTime)
    last_reminder_sent_at = db.Column(db.DateTime)
    archived = db.Column(db.Boolean, default=False)
    deposit_percent = db.Column(db.Float, default=0.0)  # 0 = no deposit requested (see app/payments.py)
    send_reminders = db.Column(db.Boolean, default=True)  # automatic reminders (app/invoice_reminders.py)
    # Discount code snapshot (see app/discounts.py) — applied after markup, before surcharge.
    discount_code = db.Column(db.String(40))
    discount_kind = db.Column(db.String(10))  # 'percent' | 'fixed'
    discount_value = db.Column(db.Float, default=0.0)
    items = db.relationship('InvoiceItem', backref='invoice', lazy=True, cascade='all, delete-orphan')

    @property
    def display_number(self):
        return self.invoice_number or f'INV-{self.id:04d}'

    @property
    def client_number(self):
        """Client-facing identifier — the shared reference number if one has been
        assigned, falling back to the internal document number for older records
        that predate the reference-number system."""
        return self.reference_number or self.display_number

    @property
    def subtotal(self):
        return sum(item.unit_price for item in self.items)

    @property
    def is_overdue(self):
        from datetime import date
        return bool(self.due_date) and self.due_date < date.today() and self.status not in ('Paid', 'Cancelled')

    @property
    def surcharge_map(self):
        import json
        try:
            return json.loads(self.surcharge_overrides or '{}')
        except (ValueError, TypeError):
            return {}

    @property
    def discount_amount(self):
        """Dollar value of the discount code on this document (0 when none)."""
        from app.discounts import document_discount_amount
        return document_discount_amount(self)

    @property
    def originating_request(self):
        """The public order-form Request that led to this invoice, if any (via its quote)."""
        if not self.quote_id:
            return None
        return Request.query.filter_by(quote_id=self.quote_id).first()

    # --- Deposits & part payments (see app/payments.py) ---
    @property
    def amount_paid(self):
        return round(sum(p.amount or 0 for p in self.payments), 2)

    @property
    def balance_due(self):
        """What's still owed. An invoice marked Paid by hand (no payment rows) owes nothing;
        a cancelled one is never owed."""
        if self.status in ('Paid', 'Cancelled'):
            return 0.0
        return max(round((self.total or 0) - self.amount_paid, 2), 0.0)

    @property
    def is_partially_paid(self):
        return self.status not in ('Paid', 'Cancelled') and self.amount_paid > 0 and self.balance_due > 0

    @property
    def deposit_amount(self):
        if not self.deposit_percent or self.deposit_percent <= 0:
            return 0.0
        return round((self.total or 0) * min(self.deposit_percent, 100) / 100, 2)


class InvoiceItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'))
    description = db.Column(db.String(200))
    item_type = db.Column(db.String(20), default='print')  # 'print', 'flat', 'hourly'
    weight_g = db.Column(db.Float, default=0.0)
    filament_id = db.Column(db.Integer, db.ForeignKey('filament.id'))
    filament = db.relationship('Filament')
    hardware_cost = db.Column(db.Float, default=0.0)
    print_time_hours = db.Column(db.Float, default=0.0)
    quantity = db.Column(db.Float, default=1.0)
    rate = db.Column(db.Float, default=0.0)
    unit_price = db.Column(db.Float, default=0.0)

    @property
    def detail_line(self):
        return _line_item_detail(self)


class Job(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    job_number = db.Column(db.String(50), unique=True)
    reference_number = db.Column(db.String(50), index=True)
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    quote = db.relationship('Quote', backref='jobs')
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'))
    invoice = db.relationship('Invoice', backref='jobs')
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client', backref='jobs')
    title = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(50), default='Queued')
    package_status = db.Column(db.String(50), default='Not Packaged')
    notes = db.Column(db.Text)
    internal_notes = db.Column(db.Text)  # staff-only — Markdown, never shown to the client or printed
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notify_me = db.Column(db.Boolean, default=False)
    notify_sent_at = db.Column(db.DateTime)
    model_source = db.Column(db.String(20))  # 'has_model' | 'need_design' | None (internal job)
    order_details = db.Column(db.Text)  # JSON blob: files, links, materials, description, shipping address
    archived = db.Column(db.Boolean, default=False)
    # Set when this job's filament was taken off the spools (see app/inventory.py);
    # filament_usage is a JSON list of {spool_id, filament_id, filament_name, grams}
    # so the deduction can be shown and undone exactly.
    filament_deducted_at = db.Column(db.DateTime)
    filament_usage = db.Column(db.Text)
    # Scheduling (see app/job_schedule.py): when the job should be done, which
    # printer it's queued on, and its place in that printer's queue (lower = sooner).
    due_date = db.Column(db.Date)
    printer_id = db.Column(db.Integer, db.ForeignKey('printer.id'))
    printer = db.relationship('Printer', backref='jobs')
    queue_position = db.Column(db.Integer)
    # When the job last moved into 'Complete' (cleared if moved back out) — drives
    # the delay before the automatic feedback survey goes out.
    completed_at = db.Column(db.DateTime)
    # Shipping (see app/shipping.py): carrier key, tracking number, date it went out,
    # and when the customer was emailed about it (so it only goes once).
    shipping_carrier = db.Column(db.String(30))
    tracking_number = db.Column(db.String(100))
    shipped_at = db.Column(db.Date)
    shipped_notified_at = db.Column(db.DateTime)

    @property
    def carrier_label(self):
        from app.shipping import carrier_label
        return carrier_label(self.shipping_carrier)

    @property
    def tracking_url(self):
        from app.shipping import tracking_url
        return tracking_url(self.shipping_carrier, self.tracking_number)

    @property
    def has_shipping_info(self):
        return bool(self.tracking_number or self.shipped_at
                    or (self.shipping_carrier and self.package_status in ('Shipped', 'Delivered', 'Ready for Pickup')))

    @property
    def display_number(self):
        return self.job_number or f'JOB-{self.id:04d}'

    @property
    def filament_usage_list(self):
        import json
        try:
            return json.loads(self.filament_usage or '[]')
        except (ValueError, TypeError):
            return []

    @property
    def filament_usage_summary(self):
        """[(filament_name, total_grams)] grouped across spools, for display."""
        totals = {}
        for u in self.filament_usage_list:
            totals[u.get('filament_name') or 'Filament'] = totals.get(u.get('filament_name') or 'Filament', 0) + (u.get('grams') or 0)
        return sorted(totals.items())

    @property
    def client_number(self):
        """Client-facing identifier — the shared reference number if one has been
        assigned, falling back to the internal document number for older records
        that predate the reference-number system."""
        return self.reference_number or self.display_number

    @property
    def order_data(self):
        import json
        try:
            return json.loads(self.order_details or '{}')
        except (ValueError, TypeError):
            return {}

    @property
    def originating_request(self):
        """The public order-form Request that led to this job, if any (via its quote)."""
        if not self.quote_id:
            return None
        return Request.query.filter_by(quote_id=self.quote_id).first()


class Printer(db.Model):
    """A 3D printer jobs can be queued on (see app/printers.py). Deactivated
    printers are kept for history but drop off the queue board."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    model = db.Column(db.String(150))
    notes = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Bambu Lab LAN live status (see app/bambu.py). The access code is the printer's
    # LAN MQTT password, so it's encrypted at rest and never echoed back in the UI.
    bambu_enabled = db.Column(db.Boolean, default=False)
    bambu_ip = db.Column(db.String(64))
    bambu_serial = db.Column(db.String(64))
    bambu_access_code = db.Column(EncryptedString)
    # Move the printer's active job Queued -> Printing -> Post-Processing as the
    # printer starts and finishes.
    bambu_auto_status = db.Column(db.Boolean, default=True)

    @property
    def bambu_configured(self):
        return bool(self.bambu_enabled and self.bambu_ip and self.bambu_serial and self.bambu_access_code)


class PrinterStatus(db.Model):
    """Latest live state reported by a printer over Bambu LAN MQTT (one row per
    printer, written by app/bambu.py). updated_at is the last report received;
    last_error is the most recent connection problem (cleared on success)."""
    id = db.Column(db.Integer, primary_key=True)
    printer_id = db.Column(db.Integer, db.ForeignKey('printer.id'), unique=True, nullable=False)
    printer = db.relationship('Printer', backref=db.backref('live_status', uselist=False, cascade='all, delete-orphan'))
    gcode_state = db.Column(db.String(20))
    percent = db.Column(db.Integer)
    remaining_minutes = db.Column(db.Integer)
    layer = db.Column(db.Integer)
    total_layers = db.Column(db.Integer)
    file_name = db.Column(db.String(300))
    nozzle_temp = db.Column(db.Float)
    nozzle_target = db.Column(db.Float)
    bed_temp = db.Column(db.Float)
    bed_target = db.Column(db.Float)
    chamber_temp = db.Column(db.Float)
    last_error = db.Column(db.String(300))
    updated_at = db.Column(db.DateTime)
    last_attempt_at = db.Column(db.DateTime)


class JobFile(db.Model):
    """A working file staff attached to a job for storage/reference — separate from
    the customer's original upload (which lives in order_details/order_uploads_dir).
    Stored on disk under job_uploads_dir()/<job_number>/, this row just tracks the
    metadata and the stored (randomized) filename used on disk.
    """
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'), nullable=False)
    job = db.relationship('Job', backref=db.backref('files', order_by='JobFile.uploaded_at.desc()', cascade='all, delete-orphan'))
    stored_filename = db.Column(db.String(300), nullable=False)
    original_filename = db.Column(db.String(300), nullable=False)
    size_bytes = db.Column(db.Integer, default=0)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    uploaded_by = db.Column(db.String(150))


class DocumentVersion(db.Model):
    """A snapshot of a Quote or Invoice's PDF taken at the moment a new revision is
    started, so earlier versions stay downloadable after the document moves on.
    entity_type is 'quote' or 'invoice'; entity_id points at that table's row.
    """
    id = db.Column(db.Integer, primary_key=True)
    entity_type = db.Column(db.String(20), nullable=False)
    entity_id = db.Column(db.Integer, nullable=False, index=True)
    version_label = db.Column(db.String(20), nullable=False)
    stored_filename = db.Column(db.String(300), nullable=False)
    total = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(150))


class Request(db.Model):
    """A raw submission from the public order form, awaiting triage. The business
    reviews it here and converts it into a Quote (which can then flow into a Job and
    Invoice through the existing pipeline) once they're ready to price it up.
    """
    id = db.Column(db.Integer, primary_key=True)
    request_number = db.Column(db.String(50), unique=True)
    reference_number = db.Column(db.String(50), index=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client', backref='requests')
    status = db.Column(db.String(50), default='New')  # New, Reviewed, Converted, Archived
    model_source = db.Column(db.String(20))  # 'has_model' | 'need_design'
    order_details = db.Column(db.Text)
    internal_notes = db.Column(db.Text)  # staff-only triage notes — Markdown, never shown to the client
    notify_me = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    quote = db.relationship('Quote', foreign_keys=[quote_id])
    discount_code = db.Column(db.String(40))  # entered on the order form; carried to the quote

    @property
    def display_number(self):
        return self.request_number or f'REQ-{self.id:04d}'

    @property
    def client_number(self):
        """Client-facing identifier — the shared reference number if one has been
        assigned, falling back to the internal document number for older records
        that predate the reference-number system."""
        return self.reference_number or self.display_number

    @property
    def title(self):
        name = self.client.name if self.client else 'a customer'
        if self.model_source == 'need_design':
            return f'Design request from {name}'
        return f'Print order from {name}'

    @property
    def order_data(self):
        import json
        try:
            return json.loads(self.order_details or '{}')
        except (ValueError, TypeError):
            return {}

    @property
    def tracking_status(self):
        """Customer-facing status shown on the public tracking page."""
        if self.status == 'Archived':
            return 'Archived'
        if self.status == 'Converted' and self.quote:
            quote = self.quote
            if quote.jobs:
                return quote.jobs[0].status
            if quote.status == 'Draft':
                # Staff have started a quote from this request but haven't
                # actually sent it yet -- don't tell the customer it's out.
                return 'Being Reviewed'
            if quote.status == 'Invoiced':
                # An invoice was generated, but if every invoice on it is still
                # an unsent Draft, don't leak that internal stage early. (Mirrors
                # helpers._tracking_status_for_quote -- kept in sync by hand
                # since models.py can't import helpers.py without a circular
                # import.)
                if quote.invoices and all(inv.status == 'Draft' for inv in quote.invoices):
                    return 'Accepted'
            return 'Quote Sent' if quote.status == 'Sent' else quote.status
        if self.status == 'Reviewed':
            return 'Being Reviewed'
        return 'Received'


class FeedbackSurvey(db.Model):
    """A feedback request emailed to a client about a finished job. Found via an
    unguessable token (same pattern as the Stripe pay link and signed-quote upload
    link) so responses can't be enumerated or spoofed. One row per survey sent;
    responses are recorded in place once the client submits the public form.
    """
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, index=True, default=lambda: secrets.token_hex(32))
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client', backref='feedback_surveys')
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'))
    job = db.relationship('Job', backref='feedback_surveys')
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    quote = db.relationship('Quote', backref='feedback_surveys')
    sent_at = db.Column(db.DateTime, default=datetime.utcnow)
    responded_at = db.Column(db.DateTime)

    # Respondent info (prefilled from the client on the form, but editable —
    # useful when the person replying isn't the account holder, e.g. an
    # office manager filling it in on behalf of the company).
    respondent_name = db.Column(db.String(200))
    respondent_email = db.Column(db.String(200))

    # Overall
    rating = db.Column(db.Integer)  # 1-5 overall satisfaction
    would_recommend = db.Column(db.Boolean)
    would_order_again = db.Column(db.Boolean)

    # Category breakdown
    print_quality_rating = db.Column(db.Integer)  # 1-5
    communication_rating = db.Column(db.Integer)  # 1-5
    turnaround_rating = db.Column(db.Integer)      # 1-5 — speed / met deadline
    value_rating = db.Column(db.Integer)           # 1-5 — value for money
    customer_service_rating = db.Column(db.Integer)  # 1-5

    referral_source = db.Column(db.String(100))  # how they heard about the business
    comments = db.Column(db.Text)         # what went well
    improvements = db.Column(db.Text)     # what could be better
    testimonial_ok = db.Column(db.Boolean)  # OK to quote publicly as a testimonial
    # Staff opt-in: show this response on the public site. Only honoured while
    # testimonial_ok is also true (see app/testimonials.py).
    featured = db.Column(db.Boolean, default=False)

    @property
    def responded(self):
        return self.responded_at is not None

    @property
    def can_feature(self):
        return bool(self.responded and self.testimonial_ok and (self.comments or '').strip())

    @property
    def public_name(self):
        """First name + last initial ("Ava T.") so testimonials never publish a full name."""
        full = (self.respondent_name or (self.client.name if self.client else '') or '').strip()
        parts = full.split()
        if not parts:
            return 'Verified customer'
        if len(parts) == 1:
            return parts[0]
        return f'{parts[0]} {parts[-1][0]}.'

    @property
    def category_ratings(self):
        """(label, value) pairs for whichever category scores were actually answered —
        used to render the breakdown consistently on the dashboard and detail page.
        """
        pairs = [
            ('Print Quality', self.print_quality_rating),
            ('Customer Service', self.customer_service_rating),
            ('Communication', self.communication_rating),
            ('Turnaround Time', self.turnaround_rating),
            ('Value for Money', self.value_rating),
        ]
        return [(label, value) for label, value in pairs if value]

    @property
    def originating_request(self):
        if not self.quote_id:
            return None
        return Request.query.filter_by(quote_id=self.quote_id).first()


class AuditLog(db.Model):
    """Records who did what, for accountability once the app is reachable from the
    public internet. Deliberately denormalized (username/ip stored as plain strings)
    so the trail survives the referenced user or record being deleted later.
    """
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    username = db.Column(db.String(80))
    action = db.Column(db.String(100), nullable=False)
    target_type = db.Column(db.String(50))
    target_id = db.Column(db.String(50))
    detail = db.Column(db.String(500))
    ip_address = db.Column(db.String(64))


class Payment(db.Model):
    """A single payment against an invoice — a deposit, a part payment or the final
    balance. Recorded by staff ('manual') or by the Stripe webhook ('stripe', keyed on
    the Checkout Session id so a retried webhook can't record it twice). The invoice's
    Paid status is derived from these in app/payments.py.
    """
    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'), nullable=False, index=True)
    invoice = db.relationship('Invoice', backref=db.backref(
        'payments', order_by='Payment.paid_at', cascade='all, delete-orphan'))
    amount = db.Column(db.Float, nullable=False, default=0.0)
    method = db.Column(db.String(50))
    paid_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    reference = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(150))
    source = db.Column(db.String(20), nullable=False, default='manual')  # 'manual' | 'stripe'
    stripe_session_id = db.Column(db.String(255), unique=True)


class GalleryPhoto(db.Model):
    """A photo of finished work for the public gallery. Nothing is shown publicly
    until staff publish it; `featured` photos also appear on the home page. The
    file lives on disk under gallery_uploads_dir() with a random stored name."""
    id = db.Column(db.Integer, primary_key=True)
    stored_filename = db.Column(db.String(100), nullable=False, unique=True)
    original_filename = db.Column(db.String(300))
    title = db.Column(db.String(200))
    caption = db.Column(db.Text)
    material = db.Column(db.String(100))
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'), nullable=True)
    job = db.relationship('Job', backref=db.backref('gallery_photos', order_by='GalleryPhoto.id'))
    published = db.Column(db.Boolean, default=False, nullable=False)
    featured = db.Column(db.Boolean, default=False, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    uploaded_by = db.Column(db.String(150))


class PortalLoginToken(db.Model):
    """A single-use, short-lived magic sign-in link for the customer portal. Only the
    SHA-256 of the random token is stored, so a database leak can't be replayed into
    working links. See app/portal.py.
    """
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)
    requested_ip = db.Column(db.String(64))
    # The 6-digit code sent in the same email, as an HMAC keyed with SECRET_KEY (a bare
    # hash of 6 digits would be trivial to reverse). Wrong guesses are counted so a
    # code stops working after MAX_CODE_ATTEMPTS — see app/portal.py.
    code_hash = db.Column(db.String(64))
    code_attempts = db.Column(db.Integer, default=0, nullable=False)


class PortalSession(db.Model):
    """Server-side record of a signed-in customer portal session. The browser's Flask
    session carries the client id plus a random nonce; only the nonce's SHA-256 is
    kept here, so sign-out (or staff revoking) really ends the session even if the
    signed cookie was copied somewhere.
    """
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False, index=True)
    nonce_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    revoked_at = db.Column(db.DateTime)
    remember = db.Column(db.Boolean, default=False)


# --- Website content (manual reviews, FAQ, home page wording) ----------------------
# See app/website.py. All three are new tables, so db.create_all() adds them.

class Review(db.Model):
    """A review typed in by staff (e.g. copied from Google, Facebook or said in
    person). Shown publicly alongside survey testimonials once published. Unlike
    survey responses the author name is shown exactly as entered."""
    id = db.Column(db.Integer, primary_key=True)
    author_name = db.Column(db.String(120), nullable=False)
    rating = db.Column(db.Integer)  # 1-5, optional
    text = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(60))  # Google, Facebook, Etsy, In person, ... (free text)
    review_date = db.Column(db.Date)
    published = db.Column(db.Boolean, default=False, nullable=False)
    featured = db.Column(db.Boolean, default=False, nullable=False)  # on the home page
    sort_order = db.Column(db.Integer)  # None = automatic (newest first)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class FaqItem(db.Model):
    """A question and Markdown answer for the public /faq page."""
    id = db.Column(db.Integer, primary_key=True)
    question = db.Column(db.String(300), nullable=False)
    answer = db.Column(db.Text, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    published = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class HomePageContent(db.Model):
    """Single row of editable home-page wording. Blank fields fall back to the
    built-in text in app/website.py (HOME_DEFAULTS)."""
    id = db.Column(db.Integer, primary_key=True)
    hero_eyebrow = db.Column(db.String(120))
    hero_headline = db.Column(db.String(200))
    hero_highlight = db.Column(db.String(120))
    hero_intro = db.Column(db.Text)
    trust_1 = db.Column(db.String(120))
    trust_2 = db.Column(db.String(120))
    trust_3 = db.Column(db.String(120))
    step_1_title = db.Column(db.String(120))
    step_1_text = db.Column(db.Text)
    step_2_title = db.Column(db.String(120))
    step_2_text = db.Column(db.Text)
    step_3_title = db.Column(db.String(120))
    step_3_text = db.Column(db.Text)
    show_reviews = db.Column(db.Boolean, default=True, nullable=False)
    show_faq = db.Column(db.Boolean, default=True, nullable=False)


class InvoiceReminder(db.Model):
    """One automatic reminder email sent for an invoice at a given schedule offset
    (days relative to its due date). The unique constraint makes each offset send
    at most once per invoice — see app/invoice_reminders.py."""
    __table_args__ = (db.UniqueConstraint('invoice_id', 'offset_days', name='uq_invoice_reminder_offset'),)

    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'), nullable=False, index=True)
    invoice = db.relationship('Invoice', backref=db.backref(
        'reminders', lazy=True, cascade='all, delete-orphan', order_by='InvoiceReminder.sent_at'))
    offset_days = db.Column(db.Integer, nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    amount_due = db.Column(db.Float)  # balance due quoted in the email
    email = db.Column(db.String(200))


class DiscountCode(db.Model):
    """A promo code customers can enter on the order form, or the owner can apply to a
    quote/invoice. `code` is stored upper-case so matching is case-insensitive."""
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    kind = db.Column(db.String(10), default='percent')  # 'percent' | 'fixed' (AUD)
    value = db.Column(db.Float, default=0.0)
    min_order = db.Column(db.Float, default=0.0)  # 0 = no minimum
    starts_on = db.Column(db.Date)
    ends_on = db.Column(db.Date)
    max_uses = db.Column(db.Integer)  # None/0 = unlimited
    once_per_customer = db.Column(db.Boolean, default=False)
    active = db.Column(db.Boolean, default=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    redemptions = db.relationship('DiscountRedemption', backref='discount', lazy=True,
                                  cascade='all, delete-orphan')

    @property
    def use_count(self):
        return len(self.redemptions)

    @property
    def describe(self):
        if self.kind == 'fixed':
            return f'${self.value or 0:,.2f} off'
        return f'{self.value or 0:g}% off'


class DiscountRedemption(db.Model):
    """One use of a code — recorded when a quote carrying it is accepted, or an
    invoice carrying it is created. A quote and the invoice made from it share one row."""
    id = db.Column(db.Integer, primary_key=True)
    discount_id = db.Column(db.Integer, db.ForeignKey('discount_code.id'), nullable=False)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'))
    client = db.relationship('Client')
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'))
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'))
    amount = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# --- Order message threads (see app/messages.py) -----------------------------------
# New table, so db.create_all() adds it.

class OrderMessage(db.Model):
    """One message in the conversation between the shop and a customer about an
    order. A thread is every message tied to any record in one pipeline (request,
    quote, job, invoice) — each message stores whichever of those existed when it
    was written, and app/messages.py ORs them together when reading."""
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey('request.id'), index=True)
    quote_id = db.Column(db.Integer, db.ForeignKey('quote.id'), index=True)
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'), index=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey('invoice.id'), index=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id'), index=True)
    author = db.Column(db.String(20), nullable=False)  # 'owner' | 'customer'
    author_name = db.Column(db.String(200))
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    read_by_owner_at = db.Column(db.DateTime)
    read_by_customer_at = db.Column(db.DateTime)
    via = db.Column(db.String(20))  # 'portal' | 'track' | 'dashboard'

    @property
    def from_customer(self):
        return self.author == 'customer'


class SpoolUsage(db.Model):
    """One manual change to a spool's remaining filament, logged from the spool's
    quick-log page (the QR label) or by a failed print — see app/spool_log.py.
    kind: 'usage' (grams used), 'weigh' (set from a scale reading), 'empty'
    (marked empty) or 'failure' (wasted by a FailedPrint). grams is how much came
    off the spool (negative if a weigh-in found more than expected)."""
    id = db.Column(db.Integer, primary_key=True)
    spool_id = db.Column(db.Integer, db.ForeignKey('filament_spool.id', ondelete='CASCADE'), index=True)
    spool = db.relationship('FilamentSpool', backref=db.backref('usage_log', lazy=True, cascade='all, delete-orphan',
                                                                order_by='SpoolUsage.created_at.desc()'))
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'))
    job = db.relationship('Job', backref=db.backref('spool_usage', lazy=True))  # backref so deleting a job unlinks it
    kind = db.Column(db.String(20), nullable=False, default='usage')
    grams = db.Column(db.Float, nullable=False, default=0.0)
    remaining_after_g = db.Column(db.Float)
    note = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class FailedPrint(db.Model):
    """A print that failed — logged against a job and/or printer. The wasted
    filament is taken off the spools (usage holds the JSON list of
    {spool_id, filament_id, filament_name, grams} so deleting the entry can put it
    back) and its cost is snapshotted at the colour's cost per kg at the time."""
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey('job.id'), index=True)
    job = db.relationship('Job', backref=db.backref('failed_prints', lazy=True,
                                                    order_by='FailedPrint.failed_at.desc()'))
    printer_id = db.Column(db.Integer, db.ForeignKey('printer.id'), index=True)
    printer = db.relationship('Printer', backref='failed_prints')
    filament_id = db.Column(db.Integer, db.ForeignKey('filament.id', ondelete='SET NULL'))
    filament = db.relationship('Filament', backref=db.backref('failed_prints', lazy=True))
    filament_name = db.Column(db.String(150))  # kept if the colour is deleted later
    reason = db.Column(db.String(30), nullable=False, default='other')
    notes = db.Column(db.Text)
    grams_wasted = db.Column(db.Float, nullable=False, default=0.0)
    cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    waste_cost = db.Column(db.Float, nullable=False, default=0.0)
    minutes_lost = db.Column(db.Integer, nullable=False, default=0)
    usage = db.Column(db.Text)
    failed_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def usage_list(self):
        import json
        try:
            return json.loads(self.usage or '[]')
        except (ValueError, TypeError):
            return []

    @property
    def reason_label(self):
        from app.failures import REASON_LABELS
        return REASON_LABELS.get(self.reason, self.reason.title())


class TwoFactorRecoveryCode(db.Model):
    """One-time 2FA recovery code for a dashboard user. Only a hash is stored; the
    plain code is shown once, right after 2FA is set up (see app/settings.py)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    code_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    used_at = db.Column(db.DateTime)


class WarrantyReplacement(db.Model):
    """A part re-made and sent free of charge under warranty for an existing job.
    Each one gets its own slip (app/pdf_utils.build_warranty_slip_pdf), numbered
    per job: JOB-0100-W1, JOB-0100-W2, …"""
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey('job.id', ondelete='CASCADE'), nullable=False, index=True)
    job = db.relationship('Job', backref=db.backref('warranty_replacements', lazy=True,
                                                    cascade='all, delete-orphan',
                                                    order_by='WarrantyReplacement.number'))
    number = db.Column(db.Integer, nullable=False, default=1)
    items = db.Column(db.Text)  # JSON list of {"description": str, "qty": int}
    reason = db.Column(db.String(20), nullable=False, default='defect')
    details = db.Column(db.Text)
    original_part = db.Column(db.String(20))  # 'keep' | 'return' | 'collected' | None
    original_date = db.Column(db.Date)  # when the original was supplied, if known
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def reference(self):
        return f'{self.job.client_number}-W{self.number}'

    @property
    def item_list(self):
        import json
        try:
            items = json.loads(self.items or '[]')
        except (ValueError, TypeError):
            return []
        return items if isinstance(items, list) else []

    @property
    def reason_label(self):
        from app.pdf_utils import WARRANTY_REASONS
        return dict(WARRANTY_REASONS).get(self.reason, 'Other')
