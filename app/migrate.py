"""Lightweight schema migration for SQLite — adds missing columns without Alembic."""
from sqlalchemy import inspect, text


def run_migrations(db):
    inspector = inspect(db.engine)
    existing_tables = inspector.get_table_names()

    column_migrations = {
        'business_settings': {
            'phone': 'VARCHAR(50)',
            'abn': 'VARCHAR(20)',
            'terms_of_service': 'TEXT',
            'privacy_policy': 'TEXT',
            'hourly_rate': 'FLOAT DEFAULT 0',
            'pay_id': 'VARCHAR(200)',
            'bank_name': 'VARCHAR(200)',
            'bank_account_name': 'VARCHAR(200)',
            'bank_bsb': 'VARCHAR(20)',
            'bank_account_number': 'VARCHAR(50)',
            'paypal_email': 'VARCHAR(200)',
            'stripe_link': 'VARCHAR(500)',
            'stripe_secret_key': 'VARCHAR(500)',
            'stripe_webhook_secret': 'VARCHAR(500)',
            'surcharge_bank_transfer': 'FLOAT DEFAULT 0',
            'surcharge_pay_id': 'FLOAT DEFAULT 0',
            'surcharge_cash': 'FLOAT DEFAULT 0',
            'surcharge_eft': 'FLOAT DEFAULT 0',
            'surcharge_credit_card': 'FLOAT DEFAULT 0',
            'surcharge_stripe': 'FLOAT DEFAULT 0',
            'quote_email_subject': 'VARCHAR(300)',
            'quote_email_body_html': 'TEXT',
            'invoice_email_subject': 'VARCHAR(300)',
            'invoice_email_body_html': 'TEXT',
            'job_complete_email_subject': 'VARCHAR(300)',
            'job_complete_email_body_html': 'TEXT',
            'overdue_reminder_email_subject': 'VARCHAR(300)',
            'overdue_reminder_email_body_html': 'TEXT',
            'contact_notification_email_subject': 'VARCHAR(300)',
            'contact_notification_email_body_html': 'TEXT',
            'order_notification_email_subject': 'VARCHAR(300)',
            'order_notification_email_body_html': 'TEXT',
            'invoice_paid_notification_email_subject': 'VARCHAR(300)',
            'invoice_paid_notification_email_body_html': 'TEXT',
            'signed_quote_notification_email_subject': 'VARCHAR(300)',
            'signed_quote_notification_email_body_html': 'TEXT',
            'notify_new_order': 'BOOLEAN DEFAULT 1',
            'notify_contact': 'BOOLEAN DEFAULT 1',
            'notify_signed_quote': 'BOOLEAN DEFAULT 1',
            'notify_feedback': 'BOOLEAN DEFAULT 1',
            'notify_payments': 'BOOLEAN DEFAULT 1',
            'turnstile_site_key': 'VARCHAR(200)',
            'turnstile_secret_key': 'VARCHAR(200)',
            'payment_terms_font_size': 'FLOAT DEFAULT 9',
            'tos_font_size': 'FLOAT DEFAULT 8',
            'google_oauth_client_id': 'VARCHAR(300)',
            'google_oauth_client_secret': 'VARCHAR(500)',
            'about_tagline': 'VARCHAR(300)',
            'about_text': 'TEXT',
            'low_stock_threshold_g': 'FLOAT DEFAULT 200',
            'instant_estimate_enabled': 'BOOLEAN DEFAULT 0',
            'estimate_fill_factor': 'FLOAT DEFAULT 0.35',
            'estimate_grams_per_hour': 'FLOAT DEFAULT 12',
            'estimate_max_mm': 'FLOAT DEFAULT 256',
            'estimate_mm_waste_pct': 'FLOAT DEFAULT 10',
            'estimate_mm_time_pct': 'FLOAT DEFAULT 15',
            'estimate_support_pct': 'FLOAT DEFAULT 5',
            'estimate_support_filament_id': 'INTEGER',
            'estimate_per_part_fee': 'FLOAT DEFAULT 0',
            'order_confirmation_email_subject': 'VARCHAR(300)',
            'order_confirmation_email_body_html': 'TEXT',
            'auto_survey_enabled': 'BOOLEAN DEFAULT 0',
            'auto_survey_delay_days': 'INTEGER DEFAULT 3',
            'portal_enabled': 'BOOLEAN DEFAULT 0',
            'portal_sign_in_email_subject': 'VARCHAR(300)',
            'portal_sign_in_email_body_html': 'TEXT',
            'postage_bands': 'TEXT',
            'postage_packaging_g': 'FLOAT DEFAULT 150',
            'notify_customer_message': 'BOOLEAN DEFAULT 1',
        },
        'filament': {
            'brand': 'VARCHAR(100)',
            'price_per_kg': 'FLOAT DEFAULT 0',
            'notes': 'TEXT',
            'created_at': 'DATETIME',
        },
        'invoice': {
            'notes': 'TEXT',
            'internal_notes': 'TEXT',
            'pay_token': 'VARCHAR(64)',
            'due_date': 'DATE',
            'paid_at': 'DATETIME',
            'last_reminder_sent_at': 'DATETIME',
            'surcharge_overrides': "TEXT DEFAULT '{}'",
            'markup_percent': 'FLOAT DEFAULT 0',
            'show_markup_to_client': 'BOOLEAN DEFAULT 0',
            'notify_me': 'BOOLEAN DEFAULT 0',
            'archived': 'BOOLEAN DEFAULT 0',
            'stripe_enabled': 'BOOLEAN DEFAULT 1',
            'reference_number': 'VARCHAR(50)',
            'version': "VARCHAR(20) DEFAULT '1'",
            'version_history': 'TEXT',
        },
        'quote': {
            'valid_until': 'DATE',
            'internal_notes': 'TEXT',
            'surcharge_overrides': "TEXT DEFAULT '{}'",
            'markup_percent': 'FLOAT DEFAULT 0',
            'show_markup_to_client': 'BOOLEAN DEFAULT 0',
            'version': "VARCHAR(20) DEFAULT '1'",
            'version_history': 'TEXT',
            'upload_token': 'VARCHAR(64)',
            'signed_copy_filename': 'VARCHAR(300)',
            'signed_copy_uploaded_at': 'DATETIME',
            'notify_me': 'BOOLEAN DEFAULT 0',
            'archived': 'BOOLEAN DEFAULT 0',
            'reference_number': 'VARCHAR(50)',
        },
        'job': {
            'notify_me': 'BOOLEAN DEFAULT 0',
            'internal_notes': 'TEXT',
            'notify_sent_at': 'DATETIME',
            'model_source': 'VARCHAR(20)',
            'order_details': 'TEXT',
            'archived': 'BOOLEAN DEFAULT 0',
            'reference_number': 'VARCHAR(50)',
            'invoice_id': 'INTEGER',
            'package_status': "VARCHAR(50) DEFAULT 'Not Packaged'",
            'filament_deducted_at': 'DATETIME',
            'filament_usage': 'TEXT',
            'due_date': 'DATE',
            'printer_id': 'INTEGER',
            'queue_position': 'INTEGER',
            'completed_at': 'DATETIME',
            'shipping_carrier': 'VARCHAR(30)',
            'tracking_number': 'VARCHAR(100)',
            'shipped_at': 'DATE',
            'shipped_notified_at': 'DATETIME',
        },
        'quote_item': {
            'item_type': "VARCHAR(20) DEFAULT 'print'",
            'quantity': 'FLOAT DEFAULT 1',
            'rate': 'FLOAT DEFAULT 0',
        },
        'invoice_item': {
            'item_type': "VARCHAR(20) DEFAULT 'print'",
            'quantity': 'FLOAT DEFAULT 1',
            'rate': 'FLOAT DEFAULT 0',
        },
        'user': {
            'totp_secret': 'TEXT',
            'google_sub': 'VARCHAR(255)',
        },
        'request': {
            'reference_number': 'VARCHAR(50)',
            'internal_notes': 'TEXT',
        },
        'feedback_survey': {
            'respondent_name': 'VARCHAR(200)',
            'respondent_email': 'VARCHAR(200)',
            'would_order_again': 'BOOLEAN',
            'print_quality_rating': 'INTEGER',
            'communication_rating': 'INTEGER',
            'turnaround_rating': 'INTEGER',
            'value_rating': 'INTEGER',
            'customer_service_rating': 'INTEGER',
            'referral_source': 'VARCHAR(100)',
            'improvements': 'TEXT',
            'testimonial_ok': 'BOOLEAN',
            'featured': 'BOOLEAN DEFAULT 0',
        },
    }
    # Accounting export / GST summary and automatic backups (admin tools).
    column_migrations['business_settings'].update({
        'gst_registered': 'BOOLEAN DEFAULT 0',
        'backup_keep_count': 'INTEGER DEFAULT 14',
    })
    # Deposits & part payments (the payment table itself comes from db.create_all()).
    column_migrations['invoice']['deposit_percent'] = 'FLOAT DEFAULT 0'
    # Automatic invoice reminders (the invoice_reminder table comes from db.create_all()).
    column_migrations['invoice']['send_reminders'] = 'BOOLEAN DEFAULT 1'
    column_migrations['business_settings'].update({
        'invoice_reminders_enabled': 'BOOLEAN DEFAULT 0',
        'invoice_reminder_offsets': "VARCHAR(200) DEFAULT '-3,0,7'",
        'invoice_reminder_message': 'TEXT',
    })
    # Accepting a quote online (public quote page).
    column_migrations['quote'].update({
        'accepted_at': 'DATETIME',
        'accepted_name': 'VARCHAR(200)',
        'accepted_ip': 'VARCHAR(64)',
        'accepted_user_agent': 'VARCHAR(300)',
        'accepted_version': 'VARCHAR(20)',
    })
    # Stripe Checkout settings + quote deposit rules (app/stripe_checkout.py).
    column_migrations['business_settings'].update({
        'stripe_publishable_key': 'VARCHAR(200)',
        'stripe_checkout_enabled': 'BOOLEAN DEFAULT 1',
        'stripe_card_fee_percent': 'FLOAT DEFAULT 0',
        'deposit_percent_default': 'FLOAT DEFAULT 50',
        'deposit_new_client_over': 'FLOAT DEFAULT 5',
        'deposit_trusted_client_over': 'FLOAT DEFAULT 50',
    })
    # Discount codes (discount_code / discount_redemption tables come from db.create_all()).
    for _t in ('quote', 'invoice'):
        column_migrations[_t].update({
            'discount_code': 'VARCHAR(40)',
            'discount_kind': 'VARCHAR(10)',
            'discount_value': 'FLOAT DEFAULT 0',
        })
    column_migrations['request']['discount_code'] = 'VARCHAR(40)'

    # Spool QR labels / quick log (app/spool_log.py). spool_usage and failed_print
    # tables come from db.create_all().
    column_migrations['business_settings']['empty_spool_weight_g'] = 'FLOAT DEFAULT 250'
    column_migrations.setdefault('filament_spool', {})['tare_weight_g'] = 'FLOAT'

    # Bambu Lab LAN live status (the printer_status table comes from db.create_all()).
    column_migrations.setdefault('printer', {}).update({
        'bambu_enabled': 'BOOLEAN DEFAULT 0',
        'bambu_ip': 'VARCHAR(64)',
        'bambu_serial': 'VARCHAR(64)',
        'bambu_access_code': 'TEXT',
        'bambu_auto_status': 'BOOLEAN DEFAULT 1',
    })

    # Customer sign-in codes, sent alongside the link (app/portal.py).
    column_migrations.setdefault('portal_login_token', {}).update({
        'code_hash': 'VARCHAR(64)',
        'code_attempts': 'INTEGER DEFAULT 0 NOT NULL',
    })

    for table, columns in column_migrations.items():
        if table not in existing_tables:
            continue
        existing_cols = {c['name'] for c in inspector.get_columns(table)}
        for col_name, col_type in columns.items():
            if col_name not in existing_cols:
                db.session.execute(text(f'ALTER TABLE {table} ADD COLUMN {col_name} {col_type}'))
    db.session.commit()

    if 'filament' in existing_tables:
        existing_cols = {c['name'] for c in inspect(db.engine).get_columns('filament')}
        for col_name, col_type in (('material_id', 'INTEGER'), ('color_hex', 'VARCHAR(7)'),
                                   ('custom_pricing', 'BOOLEAN DEFAULT 0')):
            if col_name not in existing_cols:
                db.session.execute(text(f'ALTER TABLE filament ADD COLUMN {col_name} {col_type}'))
        db.session.commit()

    # Backfill price_per_kg from charge_per_gram where missing
    if 'filament' in existing_tables:
        db.session.execute(text(
            'UPDATE filament SET price_per_kg = charge_per_gram * 1000 '
            'WHERE (price_per_kg IS NULL OR price_per_kg = 0) AND charge_per_gram > 0'
        ))
        db.session.commit()

    # Backfill upload tokens for existing quotes so the signed-copy link works retroactively
    if 'quote' in existing_tables:
        import secrets
        from app.models import Quote
        for quote in Quote.query.filter(
            (Quote.upload_token.is_(None)) | (Quote.upload_token == '')
        ).all():
            quote.upload_token = secrets.token_hex(32)
        db.session.commit()

    # Backfill pay tokens for existing invoices so the Stripe payment link works retroactively
    if 'invoice' in existing_tables:
        import secrets
        from app.models import Invoice
        for invoice in Invoice.query.filter(
            (Invoice.pay_token.is_(None)) | (Invoice.pay_token == '')
        ).all():
            invoice.pay_token = secrets.token_hex(32)
        db.session.commit()

    # Backfill reference numbers for existing pipeline rows created before this
    # feature existed, so REF-xxxx ties old requests/quotes/jobs/invoices together
    # retroactively instead of leaving them blank. Requests go first (they're the
    # earliest possible origin point), then quotes inherit from their originating
    # request if any, then jobs/invoices inherit from their quote.
    if 'request' in existing_tables and 'quote' in existing_tables:
        from app.models import Request as OrderRequest, Quote, Job, Invoice
        from app.helpers import generate_reference_number

        for req in OrderRequest.query.filter(
            (OrderRequest.reference_number.is_(None)) | (OrderRequest.reference_number == '')
        ).order_by(OrderRequest.created_at).all():
            req.reference_number = generate_reference_number()
            db.session.commit()

        for quote in Quote.query.filter(
            (Quote.reference_number.is_(None)) | (Quote.reference_number == '')
        ).order_by(Quote.created_at).all():
            origin = OrderRequest.query.filter_by(quote_id=quote.id).first()
            quote.reference_number = (
                origin.reference_number if origin and origin.reference_number
                else generate_reference_number()
            )
            db.session.commit()

        for job in Job.query.filter(
            (Job.reference_number.is_(None)) | (Job.reference_number == '')
        ).order_by(Job.created_at).all():
            job.reference_number = (
                job.quote.reference_number if job.quote and job.quote.reference_number
                else generate_reference_number()
            )
            db.session.commit()

        for invoice in Invoice.query.filter(
            (Invoice.reference_number.is_(None)) | (Invoice.reference_number == '')
        ).order_by(Invoice.created_at).all():
            invoice.reference_number = (
                invoice.quote.reference_number if invoice.quote and invoice.quote.reference_number
                else generate_reference_number()
            )
            db.session.commit()

    _encrypt_legacy_secrets(db, existing_tables)
    if 'filament' in existing_tables:
        from app.materials import group_legacy_filaments
        group_legacy_filaments()


def _encrypt_legacy_secrets(db, existing_tables):
    """One-time pass that encrypts any plaintext smtp_password / turnstile_secret_key
    values left over from before field-level encryption was introduced. Done here via
    raw SQL rather than relying on the ORM to notice the field needs re-saving — if a
    legacy value is later assigned back to itself unchanged (e.g. saving the Settings
    form without touching that field), SQLAlchemy's dirty-tracking sees no diff and
    silently skips the UPDATE, so it would otherwise never get encrypted.
    """
    if 'business_settings' not in existing_tables:
        return
    from cryptography.fernet import InvalidToken
    from app.crypto import _get_fernet

    fernet = _get_fernet()
    rows = db.session.execute(
        text('SELECT id, smtp_password, turnstile_secret_key FROM business_settings')
    ).fetchall()
    for row_id, smtp_password, turnstile_secret_key in rows:
        updates = {}
        for column, value in (('smtp_password', smtp_password), ('turnstile_secret_key', turnstile_secret_key)):
            if not value:
                continue
            try:
                fernet.decrypt(value.encode('utf-8'))
            except (InvalidToken, ValueError):
                # Doesn't decrypt -> legacy plaintext -> encrypt it now.
                updates[column] = fernet.encrypt(value.encode('utf-8')).decode('utf-8')
        if updates:
            set_clause = ', '.join(f'{col} = :{col}' for col in updates)
            updates['row_id'] = row_id
            db.session.execute(text(f'UPDATE business_settings SET {set_clause} WHERE id = :row_id'), updates)
    db.session.commit()
