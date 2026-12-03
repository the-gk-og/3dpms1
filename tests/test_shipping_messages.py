"""Shipping (carrier, tracking, shipped email, postage bands) and order message threads."""
import json
import os
import re
import tempfile
from datetime import date

import pytest

import app.helpers as helpers
import app.portal as portal
from app import create_app, db
from app.models import (
    BusinessSettings, Client, Invoice, InvoiceItem, Job, OrderMessage, Quote, QuoteItem,
    Request, User,
)
from app.shipping import tracking_url, postage_suggestion, carrier_label


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(
            name='Acme 3D', contact_email='owner@example.test', smtp_host='smtp.example.test',
            smtp_username='u', smtp_password='p', portal_enabled=True))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        ava = Client(name='Ava Thompson', email='ava@example.test', phone='0400 111 222')
        ben = Client(name='Ben Stone', email='ben@example.test')
        db.session.add_all([ava, ben])
        db.session.flush()
        q = Quote(quote_number='Q-1', reference_number='REF-AVA', client_id=ava.id, status='Accepted', total=50,
                  upload_token='u' * 64)
        db.session.add(q)
        db.session.flush()
        db.session.add(Request(request_number='R-1', reference_number='REF-AVA', client_id=ava.id,
                               status='Converted', quote_id=q.id, notify_me=True,
                               order_details='{"description": "Bracket"}'))
        db.session.add(Job(job_number='J-1', reference_number='REF-AVA', title='Bracket',
                           client_id=ava.id, quote_id=q.id, status='Printing', notify_me=True))
        db.session.add(Invoice(invoice_number='I-1', reference_number='REF-AVA', client_id=ava.id,
                               quote_id=q.id, status='Sent', total=50))
        # A second order with no opt-in, for the notify_me rules.
        q2 = Quote(quote_number='Q-2', reference_number='REF-BEN', client_id=ben.id, status='Accepted', total=10, upload_token='v' * 64)
        db.session.add(q2)
        db.session.flush()
        db.session.add(Job(job_number='J-2', reference_number='REF-BEN', title='Gear',
                           client_id=ben.id, quote_id=q2.id, status='Printing'))
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(helpers, '_smtp_send', lambda business, msg: sent.append(msg))
    return sent


def _staff(app):
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    return c


def _ids(app):
    with app.app_context():
        return {
            'job': Job.query.filter_by(job_number='J-1').first().id,
            'job2': Job.query.filter_by(job_number='J-2').first().id,
            'quote': Quote.query.filter_by(quote_number='Q-1').first().id,
            'invoice': Invoice.query.filter_by(invoice_number='I-1').first().id,
            'request': Request.query.filter_by(request_number='R-1').first().id,
        }


def _html(msg):
    return msg.get_body(('html',)).get_content()


# --- Shipping ----------------------------------------------------------------------

def test_tracking_urls_per_carrier():
    assert tracking_url('auspost', 'AB 123') == 'https://auspost.com.au/mypost/track/details/AB%20123'
    assert tracking_url('sendle', 'S1').startswith('https://track.sendle.com/')
    assert tracking_url('startrack', 'X9').startswith('https://startrack.com.au/')
    assert tracking_url('courier', 'C1') is None
    assert tracking_url('pickup', 'P1') is None
    assert tracking_url('auspost', '') is None
    assert carrier_label('auspost') == 'Australia Post'


def test_marking_shipped_saves_details_and_emails_customer_once(app, outbox):
    ids = _ids(app)
    c = _staff(app)
    r = c.post(f'/dash/jobs/{ids["job"]}/shipping', data={
        'shipping_carrier': 'auspost', 'tracking_number': '33XYZ0001', 'mark_shipped': '1'})
    assert r.status_code == 302
    with app.app_context():
        job = Job.query.get(ids['job'])
        assert job.package_status == 'Shipped'
        assert job.shipped_at == date.today()
        assert job.tracking_url == 'https://auspost.com.au/mypost/track/details/33XYZ0001'
        assert job.shipped_notified_at is not None
    assert len(outbox) == 1
    msg = outbox[0]
    assert msg['To'] == 'ava@example.test' and 'shipped' in msg['Subject']
    html = _html(msg)
    assert 'Australia Post' in html and '33XYZ0001' in html
    assert 'https://auspost.com.au/mypost/track/details/33XYZ0001' in html

    # Saving again doesn't re-send.
    c.post(f'/dash/jobs/{ids["job"]}/shipping', data={
        'shipping_carrier': 'auspost', 'tracking_number': '33XYZ0001'})
    assert len(outbox) == 1


def test_no_shipped_email_without_tracking_or_opt_in(app, outbox):
    ids = _ids(app)
    c = _staff(app)
    c.post(f'/dash/jobs/{ids["job"]}/shipping', data={'shipping_carrier': 'auspost', 'mark_shipped': '1'})
    c.post(f'/dash/jobs/{ids["job2"]}/shipping', data={
        'shipping_carrier': 'sendle', 'tracking_number': 'SNDL1', 'mark_shipped': '1'})
    assert outbox == []
    with app.app_context():
        assert Job.query.get(ids['job2']).package_status == 'Shipped'


def test_package_status_change_on_job_form_triggers_shipped_email(app, outbox):
    ids = _ids(app)
    c = _staff(app)
    c.post(f'/dash/jobs/{ids["job"]}/shipping', data={'shipping_carrier': 'startrack', 'tracking_number': 'ST77'})
    assert outbox == []
    c.post(f'/dash/jobs/{ids["job"]}/edit', data={'title': 'Bracket', 'status': 'Printing', 'package_status': 'Shipped'})
    assert len(outbox) == 1 and 'StarTrack' in _html(outbox[0])


def test_complete_email_includes_tracking(app, outbox):
    ids = _ids(app)
    with app.app_context():
        job = Job.query.get(ids['job'])
        job.shipping_carrier, job.tracking_number = 'auspost', 'TRK42'
        db.session.commit()
    _staff(app).post(f'/dash/jobs/{ids["job"]}/edit', data={'title': 'Bracket', 'status': 'Complete'})
    assert len(outbox) == 1
    assert 'TRK42' in _html(outbox[0]) and 'auspost.com.au/mypost/track/details/TRK42' in _html(outbox[0])


def test_tracking_page_and_portal_show_shipping(app, outbox, monkeypatch):
    ids = _ids(app)
    with app.app_context():
        job = Job.query.get(ids['job'])
        job.shipping_carrier, job.tracking_number, job.package_status = 'auspost', 'TRK99', 'Shipped'
        job.shipped_at = date(2026, 12, 1)
        db.session.commit()
    c = app.test_client()
    r = c.post('/track', data={'job_number': 'REF-AVA', 'verify_method': 'email',
                               'contact_value': 'ava@example.test'})
    body = r.get_data(as_text=True)
    assert 'TRK99' in body and 'https://auspost.com.au/mypost/track/details/TRK99' in body
    assert 'Australia Post' in body

    sent = []
    monkeypatch.setattr(portal, '_deliver_email', lambda b, to, s, t, h: sent.append(t))
    p = app.test_client()
    p.post('/account/sign-in', data={'email': 'ava@example.test'})
    link = re.search(r'/account/verify/[A-Za-z0-9_\-]+', sent[-1]).group(0)
    p.post(link)
    body = p.get(f'/account/orders/{ids["request"]}').get_data(as_text=True)
    assert 'TRK99' in body and 'Track parcel' in body


# --- Postage bands -----------------------------------------------------------------

def _set_bands(app):
    c = _staff(app)
    r = c.post('/dash/settings/postage', data={
        'band_max_g': ['500', '250', '1000', ''], 'band_price': ['14.95', '10.95', '18.95', ''],
        'postage_packaging_g': '100'})
    assert r.status_code == 302
    return c


def test_postage_settings_saved_sorted(app):
    _set_bands(app)
    with app.app_context():
        b = BusinessSettings.query.first()
        assert json.loads(b.postage_bands) == [
            {'max_g': 250.0, 'price': 10.95}, {'max_g': 500.0, 'price': 14.95}, {'max_g': 1000.0, 'price': 18.95}]
        assert b.postage_packaging_g == 100


def test_postage_suggestion_and_button(app):
    ids = _ids(app)
    c = _set_bands(app)
    with app.app_context():
        db.session.add(QuoteItem(quote_id=ids['quote'], description='Part', item_type='print',
                                 weight_g=180, quantity=2, unit_price=30))
        db.session.add(QuoteItem(quote_id=ids['quote'], description='Design', item_type='flat',
                                 quantity=1, rate=20, unit_price=20))
        db.session.commit()
        s = postage_suggestion(Quote.query.get(ids['quote']), BusinessSettings.query.first())
        # 2 x 180 g of parts + 100 g packaging = 460 g -> the 500 g band
        assert s['weight_g'] == 460 and s['price'] == 14.95 and s['description'] == 'Postage (up to 500 g)'

    page = c.get(f'/dash/quotes/{ids["quote"]}').get_data(as_text=True)
    assert 'Add Postage (up to 500 g)' in page
    # Nothing added just by viewing.
    with app.app_context():
        assert QuoteItem.query.filter_by(quote_id=ids['quote']).count() == 2

    c.post(f'/dash/quotes/{ids["quote"]}/postage')
    with app.app_context():
        quote = Quote.query.get(ids['quote'])
        postage = [i for i in quote.items if i.description.startswith('Postage')]
        assert len(postage) == 1 and postage[0].unit_price == 14.95
        assert quote.total == pytest.approx(64.95)
        # Once added, no more suggestion.
        assert postage_suggestion(quote, BusinessSettings.query.first()) is None


def test_postage_on_invoice_and_over_max(app):
    ids = _ids(app)
    c = _set_bands(app)
    with app.app_context():
        db.session.add(InvoiceItem(invoice_id=ids['invoice'], description='Big', item_type='print',
                                   weight_g=2000, quantity=1, unit_price=80))
        db.session.commit()
        s = postage_suggestion(Invoice.query.get(ids['invoice']), BusinessSettings.query.first())
        assert s['over_max'] and s['price'] is None
    assert 'heavier than your largest postage band' in c.get(f'/dash/invoices/{ids["invoice"]}').get_data(as_text=True)
    c.post(f'/dash/invoices/{ids["invoice"]}/postage')
    with app.app_context():
        assert InvoiceItem.query.filter_by(invoice_id=ids['invoice']).count() == 1


def test_no_postage_suggestion_without_bands(app):
    ids = _ids(app)
    with app.app_context():
        db.session.add(QuoteItem(quote_id=ids['quote'], description='Part', item_type='print', weight_g=100, unit_price=5))
        db.session.commit()
        assert postage_suggestion(Quote.query.get(ids['quote']), BusinessSettings.query.first()) is None


# --- Messages ----------------------------------------------------------------------

def _track(c, ref='REF-AVA', email='ava@example.test'):
    return c.post('/track', data={'job_number': ref, 'verify_method': 'email', 'contact_value': email})


def test_track_page_message_requires_verification(app, outbox):
    c = app.test_client()
    r = c.post('/track/messages', data={'body': 'Hello?'})
    assert r.status_code == 302
    with app.app_context():
        assert OrderMessage.query.count() == 0
    # Wrong email doesn't unlock it either.
    _track(c, email='nope@example.test')
    c.post('/track/messages', data={'body': 'Hello?'})
    with app.app_context():
        assert OrderMessage.query.count() == 0


def test_customer_message_via_tracking_page_notifies_owner_and_shows_in_dashboard(app, outbox):
    ids = _ids(app)
    c = app.test_client()
    body = _track(c).get_data(as_text=True)
    assert 'Send message' in body
    r = c.post('/track/messages', data={'body': 'Can I get it in blue?'})
    assert r.status_code == 302 and 'ref=REF-AVA' in r.headers['Location']
    page = c.get(r.headers['Location']).get_data(as_text=True)
    assert 'Can I get it in blue?' in page

    with app.app_context():
        m = OrderMessage.query.one()
        assert m.author == 'customer' and m.via == 'track'
        assert m.request_id == ids['request'] and m.job_id == ids['job'] and m.quote_id == ids['quote']
        assert m.read_by_owner_at is None
    assert len(outbox) == 1
    assert outbox[0]['To'] == 'owner@example.test' and 'New message from Ava Thompson' in outbox[0]['Subject']
    assert 'Can I get it in blue?' in _html(outbox[0])

    s = _staff(app)
    dash = s.get('/dash/').get_data(as_text=True)
    assert 'nav-badge' in dash and 'Messages' in dash
    inbox = s.get('/dash/messages').get_data(as_text=True)
    assert 'REF-AVA' in inbox and 'Can I get it in blue?' in inbox
    # Viewing the job marks it read and clears the badge.
    job_page = s.get(f'/dash/jobs/{ids["job"]}').get_data(as_text=True)
    assert 'Can I get it in blue?' in job_page
    with app.app_context():
        assert OrderMessage.query.one().read_by_owner_at is not None
    assert 'class="nav-badge"' not in s.get('/dash/').get_data(as_text=True)


def test_thread_is_shared_across_pipeline(app, outbox):
    ids = _ids(app)
    with app.app_context():
        db.session.add(OrderMessage(request_id=ids['request'], author='customer', body='From the request'))
        db.session.commit()
    s = _staff(app)
    for url in (f'/dash/jobs/{ids["job"]}', f'/dash/quotes/{ids["quote"]}',
                f'/dash/invoices/{ids["invoice"]}', f'/dash/requests/{ids["request"]}'):
        assert 'From the request' in s.get(url).get_data(as_text=True), url
    # Not on the other customer's job.
    assert 'From the request' not in s.get(f'/dash/jobs/{ids["job2"]}').get_data(as_text=True)


def test_owner_reply_emails_customer_when_ticked(app, outbox):
    ids = _ids(app)
    s = _staff(app)
    # Opted-in customer: checkbox is pre-ticked.
    page = s.get(f'/dash/jobs/{ids["job"]}').get_data(as_text=True)
    assert re.search(r'name="email_customer" value="1"\s+checked', page)
    r = s.post(f'/dash/messages/reply/job/{ids["job"]}', data={'body': 'Yes, blue is fine.', 'email_customer': '1'})
    assert r.status_code == 302
    assert len(outbox) == 1 and outbox[0]['To'] == 'ava@example.test'
    assert 'Yes, blue is fine.' in _html(outbox[0])
    # Portal is on and there's a request, so the link goes to the account order page.
    assert f'/account/orders/{ids["request"]}' in _html(outbox[0])
    with app.app_context():
        m = OrderMessage.query.one()
        assert m.author == 'owner' and m.read_by_customer_at is None

    # Customer sees it on the tracking page, which marks it read.
    c = app.test_client()
    assert 'Yes, blue is fine.' in _track(c).get_data(as_text=True)
    with app.app_context():
        assert OrderMessage.query.one().read_by_customer_at is not None


def test_owner_reply_respects_notify_me(app, outbox):
    ids = _ids(app)
    s = _staff(app)
    page = s.get(f'/dash/jobs/{ids["job2"]}').get_data(as_text=True)
    assert not re.search(r'name="email_customer" value="1"\s+checked', page)
    assert "didn't opt into updates" in page
    s.post(f'/dash/messages/reply/job/{ids["job2"]}', data={'body': 'Saved only'})
    assert outbox == []
    with app.app_context():
        assert OrderMessage.query.filter_by(body='Saved only').count() == 1


def test_owner_notification_can_be_switched_off(app, outbox):
    with app.app_context():
        BusinessSettings.query.first().notify_customer_message = False
        db.session.commit()
    c = app.test_client()
    _track(c)
    c.post('/track/messages', data={'body': 'Quiet please'})
    assert outbox == []
    with app.app_context():
        assert OrderMessage.query.count() == 1
    assert 'notify_customer_message' in _staff(app).get('/dash/settings/?tab=email').get_data(as_text=True)


def test_portal_message_thread(app, outbox, monkeypatch):
    ids = _ids(app)
    sent = []
    monkeypatch.setattr(portal, '_deliver_email', lambda b, to, s, t, h: sent.append(t))
    p = app.test_client()
    p.post('/account/sign-in', data={'email': 'ava@example.test'})
    p.post(re.search(r'/account/verify/[A-Za-z0-9_\-]+', sent[-1]).group(0))
    page = p.get(f'/account/orders/{ids["request"]}').get_data(as_text=True)
    assert 'id="messages"' in page
    r = p.post(f'/account/orders/{ids["request"]}/messages', data={'body': 'Portal hello'})
    assert r.status_code == 302
    assert 'Portal hello' in p.get(f'/account/orders/{ids["request"]}').get_data(as_text=True)
    with app.app_context():
        m = OrderMessage.query.one()
        assert m.via == 'portal' and m.author == 'customer'
    assert len(outbox) == 1 and outbox[0]['To'] == 'owner@example.test'

    # Signed-out visitors can't post.
    anon = app.test_client()
    anon.post(f'/account/orders/{ids["request"]}/messages', data={'body': 'spam'})
    with app.app_context():
        assert OrderMessage.query.count() == 1


def test_portal_cannot_post_to_someone_elses_order(app, outbox, monkeypatch):
    ids = _ids(app)
    sent = []
    monkeypatch.setattr(portal, '_deliver_email', lambda b, to, s, t, h: sent.append(t))
    p = app.test_client()
    p.post('/account/sign-in', data={'email': 'ben@example.test'})
    p.post(re.search(r'/account/verify/[A-Za-z0-9_\-]+', sent[-1]).group(0))
    r = p.post(f'/account/orders/{ids["request"]}/messages', data={'body': 'not mine'})
    assert r.status_code == 404
    with app.app_context():
        assert OrderMessage.query.count() == 0


def test_empty_and_overlong_messages(app, outbox):
    c = app.test_client()
    _track(c)
    c.post('/track/messages', data={'body': '   '})
    with app.app_context():
        assert OrderMessage.query.count() == 0
    c.post('/track/messages', data={'body': 'x' * 5000})
    with app.app_context():
        assert len(OrderMessage.query.one().body) == 4000


def test_message_body_is_escaped(app, outbox):
    ids = _ids(app)
    c = app.test_client()
    _track(c)
    c.post('/track/messages', data={'body': '<script>alert(1)</script>'})
    page = _staff(app).get(f'/dash/jobs/{ids["job"]}').get_data(as_text=True)
    assert '<script>alert(1)</script>' not in page and '&lt;script&gt;' in page
