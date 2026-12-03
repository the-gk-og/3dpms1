"""Stripe Checkout: settings, Pay buttons, session creation, the signed webhook,
idempotency and quote deposits. Stripe's API is mocked; webhook signatures are real
HMACs so the actual stripe.Webhook.construct_event verification runs."""
import hashlib
import hmac
import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import app.public as public
from app import create_app, db
from app.models import BusinessSettings, User, Client, Invoice, Payment, Quote
from app.stripe_checkout import (
    stripe_ready, mask_secret, card_fee_percent, quote_deposit_percent,
)

SECRET = 'sk_test_51abcdefghijklmnopqrstuvwxyz1234'
WHSEC = 'whsec_testsecret123456'


def _make_app(csrf=False):
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': csrf,
                      'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', stripe_secret_key=SECRET,
                                        stripe_webhook_secret=WHSEC,
                                        contact_email='owner@example.com'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        db.session.commit()
    return app, db_path


@pytest.fixture()
def client():
    app, db_path = _make_app()
    with app.test_client() as c:
        yield c
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def fake_stripe(monkeypatch):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=f'cs_test_{len(calls)}', url=f'https://checkout.stripe.test/{len(calls)}')

    monkeypatch.setattr(public.stripe.checkout.Session, 'create', staticmethod(create))
    return calls


@pytest.fixture()
def notifications(monkeypatch):
    sent = []
    monkeypatch.setattr(public, 'notify_admin_new_submission',
                        lambda business, subject, body_text, html_body=None, event=None, attachment=None:
                        sent.append((subject, event)))
    import app.helpers as helpers
    monkeypatch.setattr(helpers, 'notify_admin_new_submission',
                        lambda business, subject, body_text, html_body=None, event=None, attachment=None:
                        sent.append((subject, event)))
    return sent


def _invoice(total=200.0, status='Sent', deposit_percent=0.0, number='INV-1', client_name='Ava',
             payment_method='Bank Transfer'):
    c = Client(name=client_name, email=f'{client_name.lower()}@example.com')
    db.session.add(c)
    db.session.flush()
    inv = Invoice(invoice_number=number, client_id=c.id, total=total, status=status,
                  deposit_percent=deposit_percent, payment_method=payment_method)
    db.session.add(inv)
    db.session.commit()
    return inv


def _signed(payload, secret=WHSEC):
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f'{ts}.{payload}'.encode(), hashlib.sha256).hexdigest()
    return {'Stripe-Signature': f't={ts},v1={sig}', 'Content-Type': 'application/json'}


def _completed_event(token, amount, session_id='cs_test_abc', kind='balance'):
    return json.dumps({
        'id': 'evt_1', 'object': 'event', 'type': 'checkout.session.completed',
        'data': {'object': {
            'id': session_id, 'object': 'checkout.session', 'client_reference_id': token,
            'payment_status': 'paid',
            'metadata': {'invoice_amount': f'{amount:.2f}', 'payment_kind': kind},
        }},
    })


# ------------------------------------------------------------------ settings & gating

def test_stripe_ready_and_switch(client):
    with client.application.app_context():
        b = BusinessSettings.query.first()
        assert stripe_ready(b)
        b.stripe_checkout_enabled = False
        assert not stripe_ready(b)
        b.stripe_checkout_enabled = None  # legacy rows: NULL counts as on
        assert stripe_ready(b)
        b.stripe_secret_key = None
        assert not stripe_ready(b)


def test_mask_secret_never_shows_key():
    masked = mask_secret(SECRET)
    assert masked.startswith('sk_test_') and masked.endswith('1234')
    assert SECRET not in masked and len(masked) < 16
    assert mask_secret('') == ''


def test_settings_save_and_page_never_renders_secret(client):
    client.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    r = client.post('/dash/settings/save', data={
        'tab': 'payment', 'stripe_checkout_form': '1', 'stripe_checkout_enabled': 'on',
        'stripe_publishable_key': 'pk_test_abc', 'stripe_secret_key': '',
        'stripe_webhook_secret': '', 'stripe_card_fee_percent': '1.75',
        'deposit_percent_default': '40', 'deposit_new_client_over': '5',
        'deposit_trusted_client_over': '50',
    })
    assert r.status_code in (200, 302)
    with client.application.app_context():
        b = BusinessSettings.query.first()
        assert b.stripe_secret_key == SECRET  # blank keeps the saved key
        assert b.stripe_publishable_key == 'pk_test_abc'
        assert b.stripe_card_fee_percent == 1.75
        assert b.deposit_percent_default == 40
    page = client.get('/dash/settings/?tab=payment').get_data(as_text=True)
    assert SECRET not in page and WHSEC not in page
    assert 'pk_test_abc' in page

    client.post('/dash/settings/save', data={'tab': 'payment', 'stripe_checkout_form': '1'})
    with client.application.app_context():
        assert BusinessSettings.query.first().stripe_checkout_enabled is False


def test_no_pay_button_when_stripe_off(client):
    with client.application.app_context():
        inv = _invoice()
        token = inv.pay_token
        BusinessSettings.query.first().stripe_checkout_enabled = False
        db.session.commit()
    page = client.get(f'/pay/{token}').get_data(as_text=True)
    assert 'isn’t set up' in page


# ------------------------------------------------------------------ session creation

def test_pay_creates_checkout_session_for_balance(client, fake_stripe):
    with client.application.app_context():
        inv = _invoice(200)
        token = inv.pay_token
    r = client.get(f'/pay/{token}')
    assert r.status_code == 303
    assert r.headers['Location'] == 'https://checkout.stripe.test/1'
    call = fake_stripe[0]
    assert call['line_items'][0]['price_data']['unit_amount'] == 20000
    assert call['line_items'][0]['price_data']['currency'] == 'aud'
    assert call['client_reference_id'] == token
    assert call['metadata']['invoice_amount'] == '200.00'
    assert 'cancelled=1' in call['cancel_url']
    assert len(call['line_items']) == 1


def test_card_fee_added_only_when_invoice_has_no_stripe_surcharge(client, fake_stripe):
    with client.application.app_context():
        BusinessSettings.query.first().stripe_card_fee_percent = 2.0
        db.session.commit()
        inv = _invoice(100)
        token = inv.pay_token
        b = BusinessSettings.query.first()
        assert card_fee_percent(inv, b) == 2.0
        inv.payment_method = 'Stripe'
        assert card_fee_percent(inv, b) == 0.0  # Stripe surcharge already in the total
        inv.payment_method = 'Bank Transfer'
    client.get(f'/pay/{token}')
    items = fake_stripe[0]['line_items']
    assert len(items) == 2 and items[1]['price_data']['unit_amount'] == 200
    assert fake_stripe[0]['metadata']['invoice_amount'] == '100.00'  # fee isn't invoice money


def test_cancel_shows_options_instead_of_new_session(client, fake_stripe):
    with client.application.app_context():
        token = _invoice(80).pay_token
    r = client.get(f'/pay/{token}?cancelled=1')
    assert r.status_code == 200
    assert 'Payment cancelled' in r.get_data(as_text=True)
    assert fake_stripe == []


# ------------------------------------------------------------------ webhook

def test_webhook_rejects_bad_signature(client, notifications):
    with client.application.app_context():
        token = _invoice(50).pay_token
    payload = _completed_event(token, 50)
    r = client.post('/webhooks/stripe', data=payload, headers=_signed(payload, secret='whsec_wrong'))
    assert r.status_code == 400
    r = client.post('/webhooks/stripe', data=payload, headers={'Content-Type': 'application/json'})
    assert r.status_code == 400
    with client.application.app_context():
        assert Payment.query.count() == 0
        assert Invoice.query.first().status == 'Sent'


def test_webhook_marks_paid_once_and_is_idempotent(client, notifications):
    with client.application.app_context():
        token = _invoice(120).pay_token
    payload = _completed_event(token, 120, session_id='cs_test_paid')
    for _ in range(2):  # Stripe retries deliveries
        r = client.post('/webhooks/stripe', data=payload, headers=_signed(payload))
        assert r.status_code == 200
    with client.application.app_context():
        inv = Invoice.query.first()
        assert inv.status == 'Paid' and inv.paid_at is not None
        assert inv.balance_due == 0
        assert Payment.query.count() == 1
        assert Payment.query.first().stripe_session_id == 'cs_test_paid'
    assert len(notifications) == 1 and notifications[0][1] == 'payments'


def test_webhook_part_payment_then_balance(client, notifications):
    with client.application.app_context():
        token = _invoice(100, deposit_percent=50).pay_token
    p1 = _completed_event(token, 50, session_id='cs_dep', kind='deposit')
    client.post('/webhooks/stripe', data=p1, headers=_signed(p1))
    with client.application.app_context():
        inv = Invoice.query.first()
        assert inv.status == 'Sent' and inv.balance_due == 50
    p2 = _completed_event(token, 50, session_id='cs_bal')
    client.post('/webhooks/stripe', data=p2, headers=_signed(p2))
    with client.application.app_context():
        assert Invoice.query.first().status == 'Paid'
        assert Payment.query.count() == 2
    assert [e for _s, e in notifications] == ['payments', 'payments']


def test_webhook_ignores_unpaid_session(client, notifications):
    with client.application.app_context():
        token = _invoice(30).pay_token
    event = json.loads(_completed_event(token, 30))
    event['data']['object']['payment_status'] = 'unpaid'
    payload = json.dumps(event)
    assert client.post('/webhooks/stripe', data=payload, headers=_signed(payload)).status_code == 200
    with client.application.app_context():
        assert Payment.query.count() == 0


def test_webhook_is_csrf_exempt_in_production_mode():
    app, db_path = _make_app(csrf=True)
    try:
        with app.app_context():
            token = _invoice(40).pay_token
        with app.test_client() as c:
            payload = _completed_event(token, 40)
            r = c.post('/webhooks/stripe', data=payload, headers=_signed(payload))
            assert r.status_code == 200
        with app.app_context():
            assert Invoice.query.first().status == 'Paid'
    finally:
        with app.app_context():
            db.drop_all()
        os.remove(db_path)


# ------------------------------------------------------------------ quote deposits

def _accepted_quote(total, client_obj=None, token='qtok'):
    c = client_obj or Client(name='Nina', email='nina@example.com')
    db.session.add(c)
    db.session.flush()
    q = Quote(quote_number=f'Q-{token}', client_id=c.id, total=total, status='Accepted',
              upload_token=token, accepted_at=datetime.utcnow(), accepted_name='Nina',
              accepted_version='1', valid_until=(datetime.utcnow() + timedelta(days=7)).date())
    db.session.add(q)
    db.session.commit()
    return q


def test_deposit_rules_new_vs_returning(client):
    with client.application.app_context():
        b = BusinessSettings.query.first()
        new_small = _accepted_quote(4, token='a')
        new_job = _accepted_quote(10, token='b')
        assert quote_deposit_percent(new_small, b) == 0
        assert quote_deposit_percent(new_job, b) == 50
        regular = Client(name='Rex', email='rex@example.com')
        db.session.add(regular)
        db.session.flush()
        db.session.add(Invoice(invoice_number='INV-OLD', client_id=regular.id, total=20, status='Paid'))
        db.session.commit()
        assert quote_deposit_percent(_accepted_quote(30, regular, token='c'), b) == 0
        assert quote_deposit_percent(_accepted_quote(60, regular, token='d'), b) == 50


def test_accepted_quote_offers_deposit_and_pays_via_invoice(client, fake_stripe):
    with client.application.app_context():
        _accepted_quote(80)
    page = client.get('/q/qtok/upload').get_data(as_text=True)
    assert 'Pay deposit now' in page and '$40.00' in page

    r = client.post('/q/qtok/deposit')
    assert r.status_code == 302 and 'option=deposit' in r.headers['Location']
    r = client.get(r.headers['Location'])
    assert r.status_code == 303
    assert fake_stripe[0]['line_items'][0]['price_data']['unit_amount'] == 4000
    assert fake_stripe[0]['metadata']['payment_kind'] == 'deposit'
    with client.application.app_context():
        inv = Invoice.query.filter_by(quote_id=Quote.query.first().id).one()
        assert inv.status == 'Sent' and inv.deposit_percent == 50 and inv.total == 80
    client.post('/q/qtok/deposit')  # a second click reuses the same invoice
    with client.application.app_context():
        assert Invoice.query.count() == 1


def test_no_deposit_button_when_stripe_not_configured(client):
    with client.application.app_context():
        BusinessSettings.query.first().stripe_secret_key = None
        db.session.commit()
        _accepted_quote(80)
    page = client.get('/q/qtok/upload').get_data(as_text=True)
    assert 'Pay deposit now' not in page
    client.post('/q/qtok/deposit')
    with client.application.app_context():
        assert Invoice.query.count() == 0
