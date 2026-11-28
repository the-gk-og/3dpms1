"""Emails to the business owner when customers do things, and the switches for them."""
import io
import os
import tempfile
from datetime import datetime

import pytest

import app.helpers as helpers
from app import create_app, db
from app.models import BusinessSettings, Client, FeedbackSurvey, Quote, User


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', contact_email='owner@example.test',
                                        smtp_host='smtp.example.test', smtp_username='u', smtp_password='p'))
        ava = Client(name='Ava Thompson', email='ava@example.test')
        db.session.add(ava)
        db.session.flush()
        db.session.add(Quote(quote_number='Q-1', reference_number='REF-1', client_id=ava.id,
                             status='Sent', total=120, upload_token='t' * 64))
        db.session.add(FeedbackSurvey(client_id=ava.id, token='f' * 64))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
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


def _upload(client, data=b'%PDF-1.4 signed', name='signed.pdf'):
    return client.post('/q/' + 't' * 64 + '/upload', data={'signed_copy': (io.BytesIO(data), name)},
                       content_type='multipart/form-data')


def test_signed_quote_upload_emails_owner_with_file_attached(app, outbox):
    r = _upload(app.test_client())
    assert r.status_code == 200
    assert len(outbox) == 1
    msg = outbox[0]
    assert msg['To'] == 'owner@example.test'
    assert 'Signed quote received' in msg['Subject'] and 'REF-1' in msg['Subject'] and 'Ava Thompson' in msg['Subject']
    attachments = list(msg.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_content_type() == 'application/pdf'
    assert attachments[0].get_content() == b'%PDF-1.4 signed'
    html = msg.get_body(('html',)).get_content()
    assert 'Open the quote' in html and '/dash/quotes/' in html


def test_large_signed_copy_is_linked_not_attached(app, outbox, monkeypatch):
    import app.public as public
    monkeypatch.setattr(public, 'MAX_NOTIFICATION_ATTACHMENT_BYTES', 5)
    _upload(app.test_client())
    assert len(outbox) == 1 and not list(outbox[0].iter_attachments())


def test_switching_off_a_notification_stops_it(app, outbox):
    with app.app_context():
        BusinessSettings.query.first().notify_signed_quote = False
        db.session.commit()
    _upload(app.test_client())
    assert outbox == []


def test_null_flag_counts_as_on():
    class B:
        notify_feedback = None
    assert helpers.owner_wants(B(), 'feedback')
    B.notify_feedback = False
    assert not helpers.owner_wants(B(), 'feedback')


def test_feedback_email_is_branded_and_switchable(app, outbox):
    c = app.test_client()
    c.post('/feedback/' + 'f' * 64, data={'rating': '5', 'comments': 'Brilliant!', 'would_recommend': 'yes',
                                          'testimonial_ok': 'on'})
    assert len(outbox) == 1
    html = outbox[0].get_body(('html',)).get_content()
    assert 'New feedback' in html and 'Brilliant!' in html and 'OK to use as a testimonial' in html
    assert '5/5' in outbox[0]['Subject']


def test_settings_save_notification_switches(app):
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    page = c.get('/dash/settings/?tab=email').get_data(as_text=True)
    assert 'Email me when' in page and 'A customer uploads a signed quote' in page
    c.post('/dash/settings/save', data={'tab': 'email', 'owner_notifications_form': '1',
                                        'notify_new_order': 'on', 'notify_payments': 'on'})
    with app.app_context():
        b = BusinessSettings.query.first()
        assert b.notify_new_order and b.notify_payments
        assert b.notify_contact is False and b.notify_signed_quote is False and b.notify_feedback is False


@pytest.mark.parametrize('key', ['signed_quote_notification', 'feedback_notification', 'part_payment_notification'])
def test_new_email_previews_render(app, key):
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    r = c.get(f'/dash/settings/email-preview/{key}')
    assert r.status_code == 200 and 'Acme 3D' in r.get_data(as_text=True)
