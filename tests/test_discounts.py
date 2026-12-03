"""Discount codes: validation rules, totals math, order form → quote → invoice flow."""
import os
import secrets
import tempfile
from datetime import date, timedelta

import pytest

import app.helpers as helpers
from app import create_app, db
from app.discounts import (
    check_code, discount_for, document_totals, normalize_code, redeem,
)
from app.helpers import recalculate_quote_total
from app.models import (
    BusinessSettings, Client, DiscountCode, DiscountRedemption, Invoice, Quote, QuoteItem,
    Request, User,
)

TOKEN = 'd' * 64


@pytest.fixture()
def app(monkeypatch):
    monkeypatch.setattr(helpers, '_smtp_send', lambda business, msg: None)
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', contact_email='owner@example.test'))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        db.session.add(Client(name='Ava', email='ava@example.test'))
        db.session.add(Client(name='Ben', email='ben@example.test'))
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


def _login(client):
    client.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    return client


def _code(**kw):
    fields = dict(code='SAVE10', kind='percent', value=10, active=True)
    fields.update(kw)
    dc = DiscountCode(**fields)
    db.session.add(dc)
    db.session.commit()
    return dc


def _client_id(name):
    return Client.query.filter_by(name=name).first().id


def _quote(client_name='Ava', price=200.0, **kw):
    q = Quote(quote_number=f'Q-{Quote.query.count() + 1}', client_id=_client_id(client_name),
              status='Sent', upload_token=kw.pop('upload_token', None) or secrets.token_hex(32), **kw)
    db.session.add(q)
    db.session.flush()
    db.session.add(QuoteItem(quote_id=q.id, description='Part', item_type='flat',
                             quantity=1, rate=price, unit_price=price))
    db.session.flush()
    recalculate_quote_total(q)
    db.session.commit()
    return q


# --- Pure maths ------------------------------------------------------------------------

def test_normalize_code():
    assert normalize_code('  save 10 ') == 'SAVE10'
    assert normalize_code(None) == ''


def test_discount_for_percent_and_fixed():
    assert discount_for('percent', 10, 200) == 20.0
    assert discount_for('percent', 150, 80) == 80.0  # capped at 100%
    assert discount_for('fixed', 15, 200) == 15.0
    assert discount_for('fixed', 50, 30) == 30.0  # never more than the order
    assert discount_for('fixed', 5, 0) == 0.0
    assert discount_for('percent', 12.5, 99.99) == 12.5  # 12.49875 -> 12.50


def test_totals_discount_after_markup_before_surcharge(app):
    with app.app_context():
        q = _quote(price=100, markup_percent=20, surcharge_percent=10)
        assert q.total == 132.0
        q.discount_code, q.discount_kind, q.discount_value = 'SAVE10', 'percent', 10
        t = document_totals(q)
        # 100 +20% markup = 120; -10% = 108; +10% surcharge = 118.80
        assert t['marked_subtotal'] == 120.0
        assert t['discount'] == 12.0
        assert t['surcharge'] == 10.8
        assert recalculate_quote_total(q) == 118.8
        assert q.discount_amount == 12.0

        q.discount_kind, q.discount_value = 'fixed', 500
        assert recalculate_quote_total(q) == 0.0  # fixed discount can't go below zero


# --- Validation rules ------------------------------------------------------------------

def test_check_code_rules(app):
    with app.app_context():
        today = date(2026, 6, 15)
        _code(code='SAVE10')
        dc, err = check_code(' save10 ', today=today)
        assert dc and err is None  # case-insensitive, spaces ignored

        assert check_code('NOPE')[1] == "That code isn't valid."
        assert check_code('')[1] == 'Enter a code.'

        _code(code='OFF', active=False)
        assert check_code('off')[1] == "That code isn't valid."

        _code(code='LATER', starts_on=date(2026, 7, 1))
        assert check_code('LATER', today=today)[1] == "That code isn't active yet."
        assert check_code('LATER', today=date(2026, 7, 1))[1] is None

        _code(code='OLD', ends_on=date(2026, 6, 14))
        assert check_code('OLD', today=today)[1] == 'That code has expired.'
        assert check_code('OLD', today=date(2026, 6, 14))[1] is None  # end date inclusive
        assert check_code('OLD', today=today, check_dates=False)[1] is None

        _code(code='BIG', kind='fixed', value=20, min_order=100)
        assert 'minimum order of $100.00' in check_code('BIG', subtotal=99.99)[1]
        assert check_code('BIG', subtotal=100)[1] is None
        assert check_code('BIG')[1] is None  # no subtotal yet (order form)


def test_max_uses_and_once_per_customer(app):
    with app.app_context():
        dc = _code(code='ONCE', max_uses=2, once_per_customer=True)
        ava, ben = _client_id('Ava'), _client_id('Ben')
        q1 = _quote('Ava')
        q1.discount_code, q1.discount_kind, q1.discount_value = 'ONCE', 'percent', 10
        assert redeem(q1) is None
        db.session.commit()
        assert dc.use_count == 1
        assert redeem(q1) is None  # re-redeeming the same quote doesn't double count
        db.session.commit()
        assert DiscountRedemption.query.count() == 1

        assert check_code('ONCE', client_id=ava)[1] == "You've already used that code."
        assert check_code('ONCE', email='AVA@example.test')[1] == "You've already used that code."
        assert check_code('ONCE', client_id=ava, quote_id=q1.id)[1] is None  # its own use
        assert check_code('ONCE', client_id=ben)[1] is None

        q2 = _quote('Ben')
        q2.discount_code, q2.discount_kind, q2.discount_value = 'ONCE', 'percent', 10
        assert redeem(q2) is None
        db.session.commit()
        db.session.add(Client(name='Cat', email='cat@example.test'))
        db.session.commit()
        assert check_code('ONCE', client_id=_client_id('Cat'))[1] == 'That code has been fully redeemed.'


# --- Dashboard -------------------------------------------------------------------------

def test_dashboard_create_edit_disable(app):
    c = _login(app.test_client())
    assert c.get('/dash/discounts').status_code == 200
    r = c.post('/dash/discounts/new', data={'code': 'summer 10', 'kind': 'percent', 'value': '10',
                                            'max_uses': '5', 'once_per_customer': 'on',
                                            'ends_on': '2026-12-31', 'notes': 'Newsletter'},
               follow_redirects=True)
    assert b'SUMMER10' in r.data
    with app.app_context():
        dc = DiscountCode.query.filter_by(code='SUMMER10').one()
        assert dc.max_uses == 5 and dc.once_per_customer and dc.ends_on == date(2026, 12, 31)
        code_id = dc.id

    # duplicate (case-insensitive) and bad values are rejected
    r = c.post('/dash/discounts/new', data={'code': 'Summer10', 'kind': 'fixed', 'value': '5'},
               follow_redirects=True)
    assert b'already a code called SUMMER10' in r.data
    r = c.post('/dash/discounts/new', data={'code': 'X', 'kind': 'percent', 'value': '150'},
               follow_redirects=True)
    assert b'more than 100%' in r.data
    r = c.post('/dash/discounts/new', data={'code': 'Y', 'kind': 'fixed', 'value': '5',
                                            'starts_on': '2026-05-02', 'ends_on': '2026-05-01'},
               follow_redirects=True)
    assert b'end date is before' in r.data

    c.post(f'/dash/discounts/{code_id}/edit', data={'code': 'SUMMER10', 'kind': 'fixed', 'value': '15'})
    c.post(f'/dash/discounts/{code_id}/toggle')
    with app.app_context():
        dc = DiscountCode.query.get(code_id)
        assert dc.kind == 'fixed' and dc.value == 15 and dc.max_uses is None and not dc.active
        assert DiscountCode.query.count() == 1


def test_owner_applies_code_to_quote_and_invoice(app):
    with app.app_context():
        _code(code='TENOFF', kind='fixed', value=10, min_order=150)
        q = _quote(price=100, surcharge_percent=10)
        qid = q.id
    c = _login(app.test_client())
    r = c.post(f'/dash/discounts/apply/quote/{qid}', data={'code': 'tenoff'}, follow_redirects=True)
    assert b'minimum order of $150.00' in r.data
    with app.app_context():
        q = Quote.query.get(qid)
        q.items[0].unit_price = 200
        recalculate_quote_total(q)
        db.session.commit()
    c.post(f'/dash/discounts/apply/quote/{qid}', data={'code': 'tenoff'})
    with app.app_context():
        q = Quote.query.get(qid)
        assert q.discount_code == 'TENOFF' and q.total == 209.0  # (200-10) * 1.1
        assert DiscountRedemption.query.count() == 0  # not accepted yet
    page = c.get(f'/dash/quotes/{qid}')
    assert b'Discount (TENOFF)' in page.data
    assert c.get(f'/dash/quotes/{qid}/pdf/preview').status_code == 200

    # Quote -> invoice carries the code and records one use
    c.post(f'/dash/quotes/{qid}/convert-to-invoice')
    with app.app_context():
        inv = Invoice.query.filter_by(quote_id=qid).one()
        assert inv.discount_code == 'TENOFF' and inv.total == 209.0
        r = DiscountRedemption.query.one()
        assert r.quote_id == qid and r.invoice_id == inv.id and r.amount == 10.0
        inv_id = inv.id
    assert c.get(f'/dash/invoices/{inv_id}/pdf/preview').status_code == 200

    c.post(f'/dash/discounts/apply/invoice/{inv_id}', data={'action': 'remove'})
    with app.app_context():
        inv = Invoice.query.get(inv_id)
        assert inv.discount_code is None and inv.total == 220.0
        # The quote's use still stands; the invoice just unlinks.
        assert DiscountRedemption.query.one().invoice_id is None


# --- Order form → request → quote → accepted -------------------------------------------

def test_public_check_endpoint(app):
    with app.app_context():
        _code(code='HELLO', kind='fixed', value=5, min_order=20)
    c = app.test_client()
    ok = c.post('/order/discount', json={'code': 'hello'}).get_json()
    assert ok['ok'] and ok['code'] == 'HELLO' and ok['kind'] == 'fixed' and ok['min_order'] == 20
    bad = c.post('/order/discount', json={'code': 'nope'}).get_json()
    assert bad == {'ok': False, 'error': "That code isn't valid."}


def test_order_form_code_flows_to_quote_and_accept(app):
    with app.app_context():
        _code(code='WELCOME', kind='percent', value=10, max_uses=1)
    c = app.test_client()
    form = {'name': 'Ava', 'phone': '0400000000', 'email': 'ava@example.test',
            'model_source': 'need_design', 'description': 'A bracket', 'discount_code': 'welcome'}
    r = c.post('/order', data=form, content_type='multipart/form-data')
    assert r.status_code == 200
    with app.app_context():
        req = Request.query.one()
        assert req.discount_code == 'WELCOME'
        req_id = req.id

    admin = _login(app.test_client())
    assert b'WELCOME' in admin.get(f'/dash/requests/{req_id}').data
    admin.post(f'/dash/requests/{req_id}/convert-to-quote')
    with app.app_context():
        q = Request.query.get(req_id).quote
        assert q.discount_code == 'WELCOME' and q.discount_kind == 'percent'
        q.items.append(QuoteItem(description='Bracket', item_type='flat', quantity=1, rate=50, unit_price=50))
        q.status = 'Sent'
        q.upload_token = TOKEN
        recalculate_quote_total(q)
        db.session.commit()
        assert q.total == 45.0
        qid = q.id

    page = c.get(f'/q/{TOKEN}/upload')
    assert b'Discount (WELCOME, 10% off)' in page.data and b'45.00' in page.data
    c.post(f'/q/{TOKEN}/accept', data={'accepted_name': 'Ava Thompson', 'agree': 'on'})
    with app.app_context():
        assert Quote.query.get(qid).accepted_at is not None
        r = DiscountRedemption.query.one()
        assert r.quote_id == qid and r.amount == 5.0

    # Code is now used up: a second order with it is accepted without the code.
    form['email'] = 'ben@example.test'
    form['name'] = 'Ben'
    c.post('/order', data=form, content_type='multipart/form-data')
    with app.app_context():
        req2 = Request.query.order_by(Request.id.desc()).first()
        assert req2.discount_code is None
        assert 'fully redeemed' in req2.order_data['discount_code_rejected']


def test_online_accept_blocked_when_limit_reached(app):
    with app.app_context():
        _code(code='ONE', max_uses=1)
        q1 = _quote('Ava')
        q2 = _quote('Ben', upload_token=TOKEN)
        for q in (q1, q2):
            q.discount_code, q.discount_kind, q.discount_value = 'ONE', 'percent', 10
        assert redeem(q1) is None
        db.session.commit()
        q2_id = q2.id
    c = app.test_client()
    r = c.post(f'/q/{TOKEN}/accept', data={'accepted_name': 'Ben Smith', 'agree': 'on'},
               follow_redirects=True)
    assert b'no longer available' in r.data
    with app.app_context():
        assert Quote.query.get(q2_id).accepted_at is None
        assert DiscountRedemption.query.count() == 1


def test_pdf_totals_include_discount_row(app):
    from app.pdf_utils import build_pdf
    with app.app_context():
        business = BusinessSettings.query.first()
        client = Client.query.first()
        pdf = build_pdf('Quote', business, client,
                        [{'description': 'Part', 'detail': '-', 'line_total': 100}], 99.0, '',
                        subtotal=100, surcharge_percent=10, discount_label='Discount (SAVE10, 10% off)',
                        discount_amount=10)
        assert pdf[:4] == b'%PDF'


@pytest.mark.parametrize('ua', ['Mozilla/5.0 (X11; Linux x86_64)',
                                'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile'])
def test_pages_render_desktop_and_mobile(app, ua):
    from app.helpers import copy_quote_items_to_invoice
    with app.app_context():
        _code(code='SAVE10')
        q = _quote()
        q.discount_code, q.discount_kind, q.discount_value = 'SAVE10', 'percent', 10
        inv = Invoice(invoice_number='INV-1', client_id=q.client_id, quote_id=q.id)
        copy_quote_items_to_invoice(q, inv)
        db.session.add(inv)
        db.session.flush()
        redeem(inv)
        db.session.commit()
        qid, iid = q.id, inv.id
    c = _login(app.test_client())
    h = {'User-Agent': ua}
    for url in ('/dash/discounts', '/dash/discounts?edit=1', f'/dash/quotes/{qid}', f'/dash/invoices/{iid}'):
        r = c.get(url, headers=h)
        assert r.status_code == 200 and b'SAVE10' in r.data, url
    r = app.test_client().get('/order', headers=h)
    assert r.status_code == 200 and b'name="discount_code"' in r.data
