import io
import os
import secrets as _secrets

import pyotp
import qrcode
import qrcode.image.svg
from flask import Blueprint, request, redirect, url_for, flash, current_app, session, Response, send_file
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename

from app import db, limiter
from app.models import BusinessSettings, User, AuditLog
from app.helpers import get_business_settings, log_audit, render_email_template, render_template, default_email_html

settings_bp = Blueprint('settings', __name__, url_prefix='/dash/settings')

# SVG deliberately excluded: SVG files can embed <script>, which is a stored-XSS
# vector if the file is ever opened directly rather than rendered as an <img>.
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
MAX_LOGO_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS



def _float_field(name, default, lo=0.0, hi=None):
    try:
        value = float(request.form.get(name) or default)
    except (TypeError, ValueError):
        value = default
    value = max(value, lo)
    return min(value, hi) if hi is not None else value


def _save_stripe_checkout_settings(business):
    """Online card payments (Stripe Checkout) part of the Payment tab. Keys are never
    echoed back to the page — the template only shows a masked hint."""
    from app.stripe_checkout import key_mode
    if 'stripe_checkout_form' in request.form:  # hidden marker: an unticked box sends nothing
        business.stripe_checkout_enabled = request.form.get('stripe_checkout_enabled') == 'on'
    if 'stripe_publishable_key' in request.form:
        business.stripe_publishable_key = (request.form.get('stripe_publishable_key') or '').strip()[:200] or None
    if request.form.get('clear_stripe_keys') == 'on':
        business.stripe_secret_key = None
        business.stripe_webhook_secret = None
    business.stripe_card_fee_percent = _float_field('stripe_card_fee_percent', 0.0, hi=20.0)
    business.deposit_percent_default = _float_field('deposit_percent_default', 50.0, hi=100.0)
    business.deposit_new_client_over = _float_field('deposit_new_client_over', 5.0)
    business.deposit_trusted_client_over = _float_field('deposit_trusted_client_over', 50.0)
    secret = business.stripe_secret_key or ''
    if secret and not secret.startswith(('sk_', 'rk_')):
        flash('That Stripe secret key doesn\u2019t look right \u2014 it should start with sk_test_ or sk_live_.')
    pk_mode, sk_mode = key_mode(business.stripe_publishable_key), key_mode(secret)
    if pk_mode and sk_mode and pk_mode != sk_mode:
        flash(f'Heads up: your Stripe publishable key is a {pk_mode} key but the secret key is a {sk_mode} key.')

@settings_bp.route('/')
@login_required
def settings():
    business = get_business_settings()
    tab = request.args.get('tab', 'business')
    users = User.query.order_by(User.username).all() if tab == 'users' else None
    from app.models import Filament
    filaments = Filament.query.order_by(Filament.name).all()
    from app.helpers import OWNER_NOTIFICATIONS
    backups = backup_error = recovery_codes_left = None
    if tab == 'export':
        from app.backup import list_backups
        try:
            backups = list_backups()
        except OSError as e:
            backup_error = str(e)
    if tab == 'users' and current_user.two_factor_enabled:
        from app.two_factor import remaining_recovery_codes
        recovery_codes_left = remaining_recovery_codes(current_user)
    return render_template('settings.html', business=business, active_tab=tab, users=users, filaments=filaments,
                           owner_notifications=OWNER_NOTIFICATIONS, backups=backups, backup_error=backup_error,
                           recovery_codes_left=recovery_codes_left)


@settings_bp.route('/save', methods=['POST'])
@login_required
def save_settings():
    business = get_business_settings()
    tab = request.form.get('tab', 'business')

    if tab == 'business':
        business.name = request.form.get('name', business.name)
        business.address = request.form.get('address', '')
        business.abn = request.form.get('abn', '')
        business.gst_registered = request.form.get('gst_registered') == 'on'
        business.contact_email = request.form.get('contact_email', '')
        business.phone = request.form.get('phone', '')
        business.website = request.form.get('website', '')
        business.hourly_rate = float(request.form.get('hourly_rate', 0) or 0)
        business.about_tagline = request.form.get('about_tagline', '').strip()
        try:
            business.low_stock_threshold_g = max(0.0, float(request.form.get('low_stock_threshold_g', 200) or 0))
        except ValueError:
            pass
        business.about_text = request.form.get('about_text', '')
        business.instant_estimate_enabled = request.form.get('instant_estimate_enabled') == 'on'
        for field, lo, hi in (('estimate_fill_factor', 0.05, 1.0), ('estimate_grams_per_hour', 0.5, 500.0),
                              ('estimate_max_mm', 1.0, 10000.0), ('estimate_mm_waste_pct', 0.1, 500.0),
                              ('estimate_mm_time_pct', 0.1, 500.0), ('estimate_support_pct', 0.1, 100.0)):
            try:
                value = float(request.form.get(field, '') or 0)
            except ValueError:
                continue
            if value > 0:
                setattr(business, field, min(hi, max(lo, value)))
        business.estimate_support_filament_id = request.form.get('estimate_support_filament_id', type=int) or None
        try:
            business.estimate_per_part_fee = min(10000.0, max(0.0, float(request.form.get('estimate_per_part_fee', 0) or 0)))
        except ValueError:
            pass

        logo = request.files.get('logo')
        if logo and logo.filename and allowed_file(logo.filename):
            logo.stream.seek(0, os.SEEK_END)
            size = logo.stream.tell()
            logo.stream.seek(0)
            if size <= MAX_LOGO_SIZE_BYTES:
                upload_dir = os.path.join(current_app.root_path, 'static', 'uploads')
                os.makedirs(upload_dir, exist_ok=True)
                ext = logo.filename.rsplit('.', 1)[1].lower()
                filename = f'{_secrets.token_hex(8)}.{ext}'
                logo.save(os.path.join(upload_dir, filename))
                business.logo_path = filename
            else:
                flash('Logo file is too large (5MB max) — settings saved without updating it.')

    elif tab == 'templates':
        business.quote_header = request.form.get('quote_header', '')
        business.quote_footer = request.form.get('quote_footer', '')
        business.invoice_header = request.form.get('invoice_header', '')
        business.invoice_footer = request.form.get('invoice_footer', '')

    elif tab == 'legal':
        business.payment_terms = request.form.get('payment_terms', '')
        business.terms_of_service = request.form.get('terms_of_service', '')
        business.privacy_policy = request.form.get('privacy_policy', '')
        business.payment_terms_font_size = float(request.form.get('payment_terms_font_size', 9) or 9)
        business.tos_font_size = float(request.form.get('tos_font_size', 8) or 8)

    elif tab == 'payment':
        business.pay_id = request.form.get('pay_id', '')
        business.bank_name = request.form.get('bank_name', '')
        business.bank_account_name = request.form.get('bank_account_name', '')
        business.bank_bsb = request.form.get('bank_bsb', '')
        business.bank_account_number = request.form.get('bank_account_number', '')
        business.paypal_email = request.form.get('paypal_email', '')
        business.stripe_link = request.form.get('stripe_link', '')
        if request.form.get('stripe_secret_key'):
            business.stripe_secret_key = request.form.get('stripe_secret_key').strip()
        if request.form.get('stripe_webhook_secret'):
            business.stripe_webhook_secret = request.form.get('stripe_webhook_secret').strip()
        business.surcharge_bank_transfer = float(request.form.get('surcharge_bank_transfer', 0) or 0)
        business.surcharge_pay_id = float(request.form.get('surcharge_pay_id', 0) or 0)
        business.surcharge_cash = float(request.form.get('surcharge_cash', 0) or 0)
        business.surcharge_eft = float(request.form.get('surcharge_eft', 0) or 0)
        business.surcharge_credit_card = float(request.form.get('surcharge_credit_card', 0) or 0)
        business.surcharge_stripe = float(request.form.get('surcharge_stripe', 0) or 0)
        _save_stripe_checkout_settings(business)

    elif tab == 'email':
        business.smtp_host = request.form.get('smtp_host', '')
        business.smtp_port = int(request.form.get('smtp_port', 587) or 587)
        business.smtp_username = request.form.get('smtp_username', '')
        if request.form.get('smtp_password'):
            business.smtp_password = request.form.get('smtp_password')
        business.smtp_from_email = request.form.get('smtp_from_email', '')
        business.quote_email_subject = request.form.get('quote_email_subject', '')
        business.quote_email_body_html = request.form.get('quote_email_body_html', '')
        business.invoice_email_subject = request.form.get('invoice_email_subject', '')
        business.invoice_email_body_html = request.form.get('invoice_email_body_html', '')
        business.job_complete_email_subject = request.form.get('job_complete_email_subject', '')
        business.job_complete_email_body_html = request.form.get('job_complete_email_body_html', '')
        business.overdue_reminder_email_subject = request.form.get('overdue_reminder_email_subject', '')
        business.overdue_reminder_email_body_html = request.form.get('overdue_reminder_email_body_html', '')
        business.contact_notification_email_subject = request.form.get('contact_notification_email_subject', '')
        business.contact_notification_email_body_html = request.form.get('contact_notification_email_body_html', '')
        business.order_confirmation_email_subject = request.form.get('order_confirmation_email_subject', '')
        business.order_confirmation_email_body_html = request.form.get('order_confirmation_email_body_html', '')
        business.order_notification_email_subject = request.form.get('order_notification_email_subject', '')
        business.order_notification_email_body_html = request.form.get('order_notification_email_body_html', '')
        business.invoice_paid_notification_email_subject = request.form.get('invoice_paid_notification_email_subject', '')
        business.invoice_paid_notification_email_body_html = request.form.get('invoice_paid_notification_email_body_html', '')
        business.signed_quote_notification_email_subject = request.form.get('signed_quote_notification_email_subject', '')
        business.signed_quote_notification_email_body_html = request.form.get('signed_quote_notification_email_body_html', '')
        if request.form.get('owner_notifications_form'):
            from app.helpers import OWNER_NOTIFICATIONS
            for _event, flag, _label in OWNER_NOTIFICATIONS:
                setattr(business, flag, request.form.get(flag) == 'on')
        business.auto_survey_enabled = request.form.get('auto_survey_enabled') == 'on'
        try:
            business.auto_survey_delay_days = max(0, int(request.form.get('auto_survey_delay_days', 3) or 0))
        except ValueError:
            pass
        if 'invoice_reminder_offsets' in request.form:
            from app.invoice_reminders import parse_offsets, format_offsets
            business.invoice_reminders_enabled = request.form.get('invoice_reminders_enabled') == 'on'
            business.invoice_reminder_offsets = format_offsets(
                parse_offsets(request.form.get('invoice_reminder_offsets')))
            business.invoice_reminder_message = request.form.get('invoice_reminder_message', '').strip()
        business.portal_sign_in_email_subject = request.form.get('portal_sign_in_email_subject', '')
        business.portal_sign_in_email_body_html = request.form.get('portal_sign_in_email_body_html', '')

    elif tab == 'export' and request.form.get('backup_form'):
        try:
            business.backup_keep_count = min(365, max(1, int(request.form.get('backup_keep_count', 14) or 14)))
        except ValueError:
            pass

    elif tab == 'security' and request.form.get('portal_form'):
        business.portal_enabled = request.form.get('portal_enabled') == 'on'

    elif tab == 'security':
        business.turnstile_site_key = request.form.get('turnstile_site_key', '').strip()
        business.turnstile_secret_key = request.form.get('turnstile_secret_key', '').strip()
        business.google_oauth_client_id = request.form.get('google_oauth_client_id', '').strip()
        if request.form.get('google_oauth_client_secret'):
            business.google_oauth_client_secret = request.form.get('google_oauth_client_secret').strip()

    db.session.commit()
    log_audit('settings_updated', target_type='business_settings', detail=f'tab={tab}')
    flash('Settings saved')
    return redirect(url_for('settings.settings', tab=tab))


@settings_bp.route('/users/new', methods=['POST'])
@login_required
def add_user():
    username = request.form.get('username', '').strip()
    email = request.form.get('email', '').strip()
    password = request.form.get('password', '')

    if not username or not email or not password:
        flash('Please fill in username, email, and password.')
        return redirect(url_for('settings.settings', tab='users'))
    if len(password) < 8:
        flash('Password must be at least 8 characters.')
        return redirect(url_for('settings.settings', tab='users'))
    if User.query.filter((User.username == username) | (User.email == email)).first():
        flash('A user with that username or email already exists.')
        return redirect(url_for('settings.settings', tab='users'))

    user = User(username=username, email=email)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    log_audit('user_created', target_type='user', target_id=user.id, detail=username)
    flash(f'User "{username}" created.')
    return redirect(url_for('settings.settings', tab='users'))


@settings_bp.route('/users/<int:user_id>/delete', methods=['POST'])
@login_required
def delete_user(user_id):
    if user_id == current_user.id:
        flash("You can't delete the account you're currently logged in as.")
        return redirect(url_for('settings.settings', tab='users'))
    if User.query.count() <= 1:
        flash('At least one user account must remain.')
        return redirect(url_for('settings.settings', tab='users'))

    user = User.query.get_or_404(user_id)
    deleted_username = user.username
    from app.two_factor import delete_recovery_codes
    delete_recovery_codes(user.id)
    db.session.delete(user)
    db.session.commit()
    log_audit('user_deleted', target_type='user', target_id=user_id, detail=deleted_username)
    flash('User removed.')
    return redirect(url_for('settings.settings', tab='users'))


# --- Two-factor authentication (per-user TOTP) -----------------------------------

@settings_bp.route('/2fa/setup', methods=['GET', 'POST'])
@login_required
def setup_2fa():
    if current_user.two_factor_enabled:
        flash('Two-factor authentication is already enabled on your account.')
        return redirect(url_for('settings.settings', tab='users'))

    if request.method == 'POST':
        pending_secret = session.get('pending_totp_secret')
        code = (request.form.get('code') or '').strip().replace(' ', '')
        if not pending_secret:
            flash('Setup session expired — start again.')
            return redirect(url_for('settings.setup_2fa'))
        if pyotp.TOTP(pending_secret).verify(code, valid_window=1):
            from app.two_factor import generate_recovery_codes
            current_user.totp_secret = pending_secret
            current_user.two_factor_enabled = True
            codes = generate_recovery_codes(current_user)
            db.session.commit()
            session.pop('pending_totp_secret', None)
            session['new_recovery_codes'] = codes
            log_audit('2fa_enabled', target_type='user', target_id=current_user.id)
            flash('Two-factor authentication is now enabled on your account.')
            return redirect(url_for('settings.recovery_codes'))
        flash('That code didn\u2019t match — please try again.')

    secret = session.get('pending_totp_secret')
    if not secret:
        secret = pyotp.random_base32()
        session['pending_totp_secret'] = secret

    business = get_business_settings()
    issuer = business.name or '3DPMS'
    uri = pyotp.TOTP(secret).provisioning_uri(name=current_user.email, issuer_name=issuer)
    return render_template('settings_2fa_setup.html', secret=secret, otpauth_uri=uri)


@settings_bp.route('/2fa/qr.svg')
@login_required
def totp_qr_svg():
    secret = session.get('pending_totp_secret')
    if not secret:
        return Response(status=404)
    business = get_business_settings()
    uri = pyotp.TOTP(secret).provisioning_uri(name=current_user.email, issuer_name=business.name or '3DPMS')
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgImage)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype='image/svg+xml')


@settings_bp.route('/2fa/recovery-codes')
@login_required
def recovery_codes():
    """Shows freshly generated recovery codes exactly once (they're only kept hashed)."""
    codes = session.pop('new_recovery_codes', None)
    if not codes:
        return redirect(url_for('settings.settings', tab='users'))
    return render_template('settings_2fa_recovery.html', codes=codes)


@settings_bp.route('/2fa/recovery-codes/regenerate', methods=['POST'])
@login_required
@limiter.limit('10 per minute')
def regenerate_recovery_codes():
    from app.two_factor import generate_recovery_codes, verify_totp
    if not current_user.two_factor_enabled:
        return redirect(url_for('settings.settings', tab='users'))
    if not verify_totp(current_user, request.form.get('code')):
        flash('That code didn\u2019t match \u2014 recovery codes were not changed.')
        return redirect(url_for('settings.settings', tab='users'))
    codes = generate_recovery_codes(current_user)
    db.session.commit()
    session['new_recovery_codes'] = codes
    log_audit('2fa_recovery_codes_regenerated', target_type='user', target_id=current_user.id)
    return redirect(url_for('settings.recovery_codes'))


@settings_bp.route('/2fa/disable', methods=['POST'])
@login_required
@limiter.limit('10 per minute')
def disable_2fa():
    """Turning 2FA off needs a current authenticator code (or an unused recovery code),
    so someone with only a hijacked session or the password can't remove it."""
    from app.two_factor import verify_second_factor, delete_recovery_codes
    if not current_user.two_factor_enabled:
        return redirect(url_for('settings.settings', tab='users'))
    if not verify_second_factor(current_user, request.form.get('code')):
        log_audit('2fa_disable_failed', target_type='user', target_id=current_user.id)
        flash('That code didn\u2019t match \u2014 two-factor authentication was not disabled.')
        return redirect(url_for('settings.settings', tab='users'))
    current_user.two_factor_enabled = False
    current_user.totp_secret = None
    delete_recovery_codes(current_user.id)
    db.session.commit()
    log_audit('2fa_disabled', target_type='user', target_id=current_user.id)
    flash('Two-factor authentication has been disabled on your account.')
    return redirect(url_for('settings.settings', tab='users'))


# --- Backups (see app/backup.py) -----------------------------------------------------

@settings_bp.route('/backups/run', methods=['POST'])
@login_required
@limiter.limit('5 per minute')
def run_backup():
    from app.backup import create_backup, BackupError
    try:
        name = create_backup()
    except (BackupError, OSError) as e:
        flash(f'Backup failed: {e}')
        return redirect(url_for('settings.settings', tab='export'))
    log_audit('backup_created', target_type='backup', detail=name)
    flash(f'Backup created: {name}')
    return redirect(url_for('settings.settings', tab='export'))


@settings_bp.route('/backups/<name>')
@login_required
def download_backup(name):
    from app.backup import backup_path
    path = backup_path(name)
    if not path:
        return Response('Backup not found.', status=404)
    log_audit('backup_downloaded', target_type='backup', detail=name)
    return send_file(path, mimetype='application/zip', as_attachment=True, download_name=name)


# --- Audit log ---------------------------------------------------------------------

@settings_bp.route('/audit-log')
@login_required
def audit_log():
    page = request.args.get('page', 1, type=int)
    pagination = AuditLog.query.order_by(AuditLog.created_at.desc()).paginate(
        page=page, per_page=50, error_out=False
    )
    return render_template('settings_audit_log.html', pagination=pagination)


# --- Email template preview ---------------------------------------------------------

# One sample context per template type, matching exactly what each real send site
# builds (see generate_quote_email, generate_invoice_email, send_job_complete_notification,
# send-overdue-reminders CLI command, and the three notify_admin_new_submission call
# sites in app/public.py). Keeping these in sync with the real contexts means a
# preview always shows genuinely available placeholders — nothing that would render
# blank in production.
EMAIL_PREVIEW_SAMPLES = {
    'quote': {
        'label': 'Quote Email',
        'default_subject': 'Quote {{document_number}} from {{business_name}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'document_number': 'Q-2026-0042', 'total': '184.50',
            'valid_until': '15 August 2026',
            'upload_link': 'https://example.com/q/sample-token/upload',
        },
    },
    'invoice': {
        'label': 'Invoice Email',
        'default_subject': 'Invoice {{document_number}} from {{business_name}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'document_number': 'INV-2026-0091', 'total': '184.50',
            'due_date': '07 August 2026',
            'pay_link': 'https://example.com/pay/sample-token',
        },
    },
    'job_complete': {
        'label': 'Job Complete Notification',
        'default_subject': 'Your order {{document_number}} is ready — {{business_name}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'document_number': 'JOB-2026-0033', 'job_title': 'Articulated dragon miniature',
        },
    },
    'overdue_reminder': {
        'label': 'Overdue Reminder',
        'default_subject': 'Overdue: Invoice {{document_number}} from {{business_name}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'document_number': 'INV-2026-0091', 'total': '184.50',
            'due_date': '07 August 2026', 'days_overdue': '5',
            'pay_link': 'https://example.com/pay/sample-token',
        },
    },
    'contact_notification': {
        'label': 'Contact Form Notification (to you)',
        'default_subject': 'New contact form message from {{contact_name}}',
        'context': {
            'business_name': '{business_name}', 'contact_name': 'Jamie Smith',
            'contact_email': 'jamie@example.com',
            'message': 'Hi, I\u2019m interested in getting a custom miniature printed \u2014 could you give me a quote?',
        },
    },
    'order_confirmation': {
        'label': 'Order Confirmation (to customer)',
        'default_subject': 'We\u2019ve received your order {{document_number}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'document_number': 'REF-2026-0017',
            'summary': 'Files: dragon.3mf \u00b7 Multi-material print',
            'estimate': '$38\u2013$64 (PLA Matte Black \u2248120 g, PETG Clear \u224835 g \u00b7 multi-material, \u22489.4 h)',
            'estimate_lines': [('Body', 'PLA Matte Black', 120), ('Wings', 'PETG Clear', 35)],
            'track_link': 'https://example.com/track',
        },
    },
    'order_notification': {
        'label': 'New Order Request Notification (to you)',
        'default_subject': 'New order request \u2014 {{document_number}}',
        'context': {
            'business_name': '{business_name}', 'contact_name': 'Jamie Smith',
            'contact_email': 'jamie@example.com', 'document_number': 'REQ-2026-0017',
            'summary': 'Type: Has model \u00b7 Materials: PLA, PETG',
            'dashboard_link': 'https://example.com/dash/requests/17',
        },
    },
    'signed_quote_notification': {
        'label': 'Signed Quote Notification (to you)',
        'default_subject': 'Signed quote received \u2014 {{document_number}} from {{client_name}}',
        'context': {
            'business_name': '{business_name}', 'client_name': 'Jamie Smith',
            'document_number': 'REF-2026-0017', 'total': '184.50',
            'uploaded_at': '24 July 2026, 09:14 AM UTC',
            'note': 'They asked to be notified about order updates',
            'dashboard_link': 'https://example.com/dash/quotes/17',
        },
    },
    'feedback_notification': {
        'label': 'New Feedback Notification (to you)',
        'default_subject': 'New feedback: 5/5 from {{client_name}}',
        'context': {
            'business_name': '{business_name}', 'client_name': 'Jamie Smith', 'about': 'order REF-2026-0017',
            'rating': 5, 'recommend': 'Yes', 'testimonial_ok': True,
            'comments': 'Super quick turnaround and the parts fit perfectly first time.',
            'improvements': '', 'dashboard_link': 'https://example.com/dash/feedback/3',
        },
    },
    'part_payment_notification': {
        'label': 'Deposit / Part Payment Notification (to you)',
        'default_subject': 'Payment received on {{document_number}} \u2014 ${{amount}}',
        'context': {
            'business_name': '{business_name}', 'client_name': 'Jamie Smith', 'document_number': 'INV-2026-0091',
            'amount': '92.25', 'paid_to_date': '92.25', 'total': '184.50', 'balance': '92.25',
            'dashboard_link': 'https://example.com/dash/invoices/91',
        },
    },
    'invoice_paid_notification': {
        'label': 'Invoice Paid Notification (to you)',
        'default_subject': 'Invoice {{document_number}} paid \u2014 ${{total}}',
        'context': {
            'business_name': '{business_name}', 'client_name': 'Jamie Smith',
            'document_number': 'INV-2026-0091', 'total': '184.50',
            'paid_at': '24 July 2026, 09:14 AM UTC',
            'dashboard_link': 'https://example.com/dash/invoices/91',
        },
    },
    'portal_sign_in': {
        'label': 'Customer Account Sign-In Link',
        'default_subject': 'Your sign-in link for {{business_name}}',
        'context': {
            'client_name': 'Jamie Smith', 'business_name': '{business_name}',
            'sign_in_link': 'https://example.com/account/verify/sample-token',
            'sign_in_code': '123456',
            'expires_minutes': '30',
        },
    },
}

# Scheduled invoice reminders (app/invoice_reminders.py) — not customisable beyond the
# message set in Settings, so it has no subject/body template fields.
EMAIL_PREVIEW_SAMPLES['invoice_reminder'] = {
    'label': 'Scheduled Invoice Reminder',
    'default_subject': 'Upcoming payment: invoice {{document_number}} is due {{due_date}}',
    'context': {
        'client_name': 'Jamie Smith', 'business_name': '{business_name}',
        'document_number': 'INV-2026-0091', 'total': '184.50', 'amount_paid': '50.00',
        'balance_due': '134.50', 'due_date': '07 August 2026', 'days_until_due': '3',
        'days_overdue': '0', 'invoice_link': 'https://example.com/pay/sample-token',
    },
}


@settings_bp.route('/email-preview/<template_key>', methods=['GET', 'POST'])
@login_required
def email_preview(template_key):
    """Renders a template with realistic sample data so you can see what it looks
    like before saving. POST is used from the settings form so the *unsaved* textarea
    content previews live; GET falls back to whatever's already saved, for opening the
    preview link directly.
    """
    if template_key not in EMAIL_PREVIEW_SAMPLES:
        return Response('Unknown template.', status=404)

    business = get_business_settings()
    sample = EMAIL_PREVIEW_SAMPLES[template_key]
    context = dict(sample['context'])
    context['business_name'] = business.name or 'Your Business'

    if request.method == 'POST':
        subject_raw = request.form.get('subject', '')
        body_raw = request.form.get('body_html', '')
    else:
        subject_raw = getattr(business, f'{template_key}_email_subject', '') or ''
        body_raw = getattr(business, f'{template_key}_email_body_html', '') or ''

    if template_key == 'invoice_reminder':
        context['message'] = business.invoice_reminder_message or ''
    subject = render_email_template(subject_raw, context) or \
        render_email_template(sample['default_subject'], context)
    custom_html = render_email_template(body_raw, context, escape_html=True)
    html_body = custom_html or default_email_html(template_key, context, business)

    return render_template(
        'settings_email_preview.html',
        label=sample['label'], subject=subject, html_body=html_body,
        is_custom=bool(custom_html),
    )
