"""Accepting a quote online from the public quote page (/q/<token>/upload)."""
import os
import re
import tempfile
from datetime import date, timedelta

import pytest

import app.helpers as helpers
from app import create_app, db
from app.models import BusinessSettings, Client, Quote, QuoteItem, User

TOKEN = 'a' * 64
PAGE = f'/q/{TOKEN}/upload'
ACCEPT = f'/q/{TOKEN}/accept'


def _make_app(extra=None):
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    config = {'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'}
    config.update(extra or {})
    app = create_app(config)
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', contact_email='owner@example.test',
                                        smtp_host='smtp.example.test', smtp_username='u', smtp_password='p'))
        ava = Client(name='Ava Thompson', email='ava@example.test')
        db.session.add(ava)
        db.session.flush()
        q = Quote(quote_number='Q-1', reference_number='REF-1', client_id=ava.id, status='Sent',
                  total=132, surcharge_percent=10, markup_percent=0, version='2',
                  upload_token=TOKEN, valid_until=date.today() + timedelta(days=14),
                  notes='Thanks for the order', internal_notes='SECRET-INTERNAL margin is huge')
        db.session.add(q)
        db.session.flush()
        db.session.add(QuoteItem(quote_id=q.id, description='Bracket set', item_type='flat',
                                 quantity=2, rate=60, unit_price=120))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        db.session.commit()
    return app, db_path


@pytest.fixture()
def app():
    app, db_path = _make_app()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(helpers, '_smtp_send', lambda business, msg: sent.append(msg))
    return sent


def _accept(client, name='Ava Thompson', agree=True):
    data = {'accepted_name': name}
    if agree:
        data['agree'] = 'on'
    return client.post(ACCEPT, data=data, headers={'User-Agent': 'TestBrowser/1.0'})


def _quote(app):
    with app.app_context():
        q = Quote.query.first()
        db.session.expunge(q)
        return q


def test_page_offers_both_ways_and_shows_summary(app):
    html = app.test_client().get(PAGE).get_data(as_text=True)
    assert 'Accept online' in html and 'Upload a signed copy' in html
    assert 'REF-1' in html and 'v2' in html and 'Bracket set' in html
    assert '$120.00' in html and '$12.00' in html and '$132.00' in html  # subtotal, surcharge, total
    assert 'Valid until' in html and f'/q/{TOKEN}/pdf' in html and '/terms' in html


def test_internal_notes_never_on_public_page(app):
    c = app.test_client()
    assert 'SECRET-INTERNAL' not in c.get(PAGE).get_data(as_text=True)
    _accept(c)
    assert 'SECRET-INTERNAL' not in c.get(PAGE).get_data(as_text=True)


def test_token_pdf_route(app):
    r = app.test_client().get(f'/q/{TOKEN}/pdf')
    assert r.status_code == 200 and r.mimetype == 'application/pdf'
    assert app.test_client().get('/q/' + 'b' * 64 + '/pdf').status_code == 404


def test_accept_sets_fields_status_and_version(app, outbox):
    r = _accept(app.test_client(), name='  Ava   Thompson ')
    assert r.status_code == 302
    q = _quote(app)
    assert q.status == 'Accepted'
    assert q.accepted_name == 'Ava Thompson'
    assert q.accepted_at is not None
    assert q.accepted_version == '2'
    assert q.accepted_user_agent == 'TestBrowser/1.0'
    assert q.accepted_ip
    html = app.test_client().get(PAGE).get_data(as_text=True)
    assert 'Quote accepted' in html and 'version 2' in html


def test_name_and_tick_box_required(app, outbox):
    c = app.test_client()
    _accept(c, name='')
    _accept(c, agree=False)
    q = _quote(app)
    assert q.accepted_at is None and q.status == 'Sent'
    assert outbox == []


def test_expired_quote_cannot_be_accepted(app, outbox):
    with app.app_context():
        Quote.query.first().valid_until = date.today() - timedelta(days=1)
        db.session.commit()
    c = app.test_client()
    html = c.get(PAGE).get_data(as_text=True)
    assert 'expired' in html and 'name="accepted_name"' not in html
    _accept(c)
    q = _quote(app)
    assert q.accepted_at is None and q.status == 'Sent'
    assert outbox == []


def test_second_acceptance_does_not_overwrite(app, outbox):
    c = app.test_client()
    _accept(c, name='Ava Thompson')
    first = _quote(app)
    r = _accept(c, name='Someone Else')
    assert r.status_code == 302
    q = _quote(app)
    assert q.accepted_name == 'Ava Thompson' and q.accepted_at == first.accepted_at
    assert len(outbox) == 2  # only the first acceptance emailed
    assert 'Quote accepted' in c.get(PAGE).get_data(as_text=True)


def test_newer_version_keeps_accepted_version(app, outbox):
    c = app.test_client()
    _accept(c)
    with app.app_context():
        Quote.query.first().version = '3'
        db.session.commit()
    q = _quote(app)
    assert q.accepted_version == '2'
    html = c.get(PAGE).get_data(as_text=True)
    assert 'version 2' in html and 'updated to version 3' in html


def test_declined_quote_cannot_be_accepted(app, outbox):
    with app.app_context():
        Quote.query.first().status = 'Declined'
        db.session.commit()
    _accept(app.test_client())
    q = _quote(app)
    assert q.accepted_at is None and q.status == 'Declined'


def test_owner_and_customer_emails(app, outbox):
    _accept(app.test_client())
    assert len(outbox) == 2
    owner = next(m for m in outbox if m['To'] == 'owner@example.test')
    customer = next(m for m in outbox if m['To'] == 'ava@example.test')
    assert 'accepted online' in owner['Subject'] and 'REF-1' in owner['Subject']
    owner_html = owner.get_body(('html',)).get_content()
    assert 'accepted online by <strong>Ava Thompson</strong>' in owner_html and '/dash/quotes/' in owner_html
    assert 'REF-1' in customer['Subject']
    cust_html = customer.get_body(('html',)).get_content()
    assert 'accepted online by Ava Thompson' in cust_html and 'SECRET-INTERNAL' not in cust_html


def test_owner_switch_off_still_confirms_to_customer(app, outbox):
    with app.app_context():
        BusinessSettings.query.first().notify_signed_quote = False
        db.session.commit()
    _accept(app.test_client())
    assert [m['To'] for m in outbox] == ['ava@example.test']


def test_email_failure_does_not_block_acceptance(app, monkeypatch):
    def boom(business, msg):
        raise RuntimeError('smtp down')
    monkeypatch.setattr(helpers, '_smtp_send', boom)
    assert _accept(app.test_client()).status_code == 302
    assert _quote(app).status == 'Accepted'


def test_staff_page_shows_acceptance(app, outbox):
    _accept(app.test_client())
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    with app.app_context():
        qid = Quote.query.first().id
    html = c.get(f'/dash/quotes/{qid}').get_data(as_text=True)
    assert 'Accepted online by <strong>Ava Thompson</strong>' in html and '(v2)' in html
    mobile = c.get(f'/dash/quotes/{qid}?mobile=1').get_data(as_text=True)
    assert 'm-card-sub' in mobile and 'Accepted online by <strong>Ava Thompson</strong>' in mobile


def test_pdf_shows_acceptance_line(app, outbox, monkeypatch):
    import app.pdf_utils as pdf_utils
    seen = {}
    real = pdf_utils.build_pdf

    def spy(*args, **kwargs):
        seen['accepted_line'] = kwargs.get('accepted_line')
        return real(*args, **kwargs)
    import app.main as main
    monkeypatch.setattr(main, 'build_pdf', spy)
    _accept(app.test_client())
    r = app.test_client().get(f'/q/{TOKEN}/pdf')
    assert r.status_code == 200
    assert seen['accepted_line'].startswith('Accepted online by Ava Thompson, ')


def test_csrf_required_when_enabled(outbox):
    app, db_path = _make_app({'WTF_CSRF_ENABLED': True})
    try:
        c = app.test_client()
        assert _accept(c).status_code == 400
        page = c.get(PAGE).get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        r = c.post(ACCEPT, data={'csrf_token': token, 'accepted_name': 'Ava Thompson', 'agree': 'on'})
        assert r.status_code == 302
        with app.app_context():
            assert Quote.query.first().status == 'Accepted'
    finally:
        with app.app_context():
            db.drop_all()
        os.remove(db_path)
