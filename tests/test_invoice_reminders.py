import os
import tempfile
from datetime import date, datetime, timedelta

import pytest

from app import create_app, db
from app.invoice_reminders import parse_offsets, offset_due, reminders_due, run_reminders
from app.models import BusinessSettings, User, Client, Invoice, InvoiceReminder, Payment


@pytest.fixture()
def client():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', invoice_reminders_enabled=True,
                                        invoice_reminder_offsets='-3, 0, 7',
                                        invoice_reminder_message='Bank: BSB 000-000'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        db.session.commit()
    with app.test_client() as test_client:
        test_client.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
        yield test_client
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def outbox(monkeypatch):
    sent = []

    def fake_send(business, to_email, subject, body_text, pdf_bytes, filename, html_body=None):
        sent.append({'to': to_email, 'subject': subject, 'text': body_text, 'html': html_body})
    monkeypatch.setattr('app.helpers.send_document_email', fake_send)
    monkeypatch.setattr('app.main._invoice_pdf_bytes', lambda invoice: b'%PDF-fake')
    return sent


def _invoice(number='INV-1', due_in=3, status='Sent', total=200.0, email='ava@example.com',
             created_days_ago=14, **kw):
    c = Client(name='Ava Thompson', email=email)
    db.session.add(c)
    db.session.flush()
    inv = Invoice(invoice_number=number, client_id=c.id, status=status, total=total,
                  due_date=date.today() + timedelta(days=due_in) if due_in is not None else None,
                  created_at=datetime.utcnow() - timedelta(days=created_days_ago), **kw)
    db.session.add(inv)
    db.session.commit()
    return inv


def _run(app, *args):
    return app.test_cli_runner().invoke(args=['send-reminders', '--base-url', 'https://print.example.com', *args])


# ---- schedule arithmetic ----------------------------------------------------------

def test_parse_offsets():
    assert parse_offsets(None) == [-3, 0, 7]
    assert parse_offsets('') == [-3, 0, 7]
    assert parse_offsets('7, -3, +0, 7; 14 junk 9999') == [-3, 0, 7, 14]
    assert parse_offsets('nothing') == []


@pytest.mark.parametrize('due_in, expected', [
    (5, None),   # nothing reached yet
    (3, -3),     # exactly 3 days before
    (2, -3),     # a missed run catches up the next day
    (0, 0),      # due date
    (-1, 0),
    (-7, 7),     # 7 days after
    (-10, 7),    # within the grace window
    (-11, None), # stale: 7-day step fell 4 days ago, beyond grace
    (-60, None), # long overdue when the feature is switched on: nothing is sent
])
def test_offset_due(client, due_in, expected):
    with client.application.app_context():
        inv = _invoice(due_in=due_in)
        assert offset_due(inv, [-3, 0, 7]) == expected


def test_no_pre_due_reminder_before_invoice_was_issued(client):
    with client.application.app_context():
        inv = _invoice(due_in=2, created_days_ago=0)  # issued today, -3 step was yesterday
        assert offset_due(inv, [-3, 0, 7]) is None


# ---- sending ----------------------------------------------------------------------

def test_cli_sends_each_offset_once_with_balance_and_link(client, outbox):
    app = client.application
    with app.app_context():
        inv = _invoice(due_in=3, pay_token='tok123')
        db.session.add(Payment(invoice_id=inv.id, amount=50, method='Bank Transfer'))
        db.session.commit()
        inv_id = inv.id

    result = _run(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    mail = outbox[0]
    assert mail['to'] == 'ava@example.com'
    assert '$150.00' in mail['html']           # balance due, not the $200 total
    assert '$200.00' not in mail['subject']
    assert 'https://print.example.com/pay/tok123' in mail['html']
    assert 'Bank: BSB 000-000' in mail['html']  # custom message
    assert 'due' in mail['subject'].lower()

    # Running again the same day sends nothing new.
    result = _run(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    with app.app_context():
        logs = InvoiceReminder.query.filter_by(invoice_id=inv_id).all()
        assert [(r.offset_days, r.amount_due) for r in logs] == [(-3, 150.0)]

        # Later, on the due date, the next step goes out — once.
        inv = db.session.get(Invoice, inv_id)
        inv.due_date = date.today()
        db.session.commit()
    _run(app)
    _run(app)
    assert len(outbox) == 2
    with app.app_context():
        assert sorted(r.offset_days for r in InvoiceReminder.query.all()) == [-3, 0]


def test_skips_paid_cancelled_draft_optout_no_due_no_email(client, outbox):
    app = client.application
    with app.app_context():
        _invoice('PAID', due_in=0, status='Paid')
        _invoice('CANCELLED', due_in=0, status='Cancelled')
        _invoice('DRAFT', due_in=0, status='Draft')
        _invoice('OPTOUT', due_in=0, send_reminders=False)
        _invoice('NODUE', due_in=None)
        _invoice('ARCHIVED', due_in=0, archived=True)
        fully = _invoice('PAIDUP', due_in=0, total=80)
        db.session.add(Payment(invoice_id=fully.id, amount=80, method='Cash'))
        _invoice('NOEMAIL', due_in=0, email=None)
        _invoice('DUE', due_in=0)
        db.session.commit()

    result = _run(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert 'DUE' in result.output and 'NOEMAIL' in result.output  # sent / skipped
    with app.app_context():
        assert [r.invoice.invoice_number for r in InvoiceReminder.query.all()] == ['DUE']


def test_stops_once_paid(client, outbox):
    app = client.application
    with app.app_context():
        inv = _invoice(due_in=0)
        inv_id = inv.id
    _run(app)
    assert len(outbox) == 1
    with app.app_context():
        inv = db.session.get(Invoice, inv_id)
        inv.status = 'Paid'
        inv.due_date = date.today() - timedelta(days=7)
        db.session.commit()
    _run(app)
    assert len(outbox) == 1


def test_disabled_and_dry_run_send_nothing(client, outbox):
    app = client.application
    with app.app_context():
        _invoice(due_in=0)
    result = _run(app, '--dry-run')
    assert 'Would send 1 reminder(s)' in result.output
    assert outbox == []
    with app.app_context():
        assert InvoiceReminder.query.count() == 0
        db.session.get(BusinessSettings, 1).invoice_reminders_enabled = False
        db.session.commit()
    result = _run(app)
    assert 'turned off' in result.output and outbox == []


def test_failed_send_is_not_logged(client, monkeypatch):
    app = client.application

    def boom(*a, **k):
        raise RuntimeError('smtp exploded')
    monkeypatch.setattr('app.helpers.send_document_email', boom)
    monkeypatch.setattr('app.main._invoice_pdf_bytes', lambda invoice: b'%PDF-fake')
    with app.app_context():
        _invoice(due_in=0)
    result = _run(app)
    assert 'Failed' in result.output
    with app.app_context():
        assert InvoiceReminder.query.count() == 0


# ---- dashboard ----------------------------------------------------------------------

def test_invoice_page_shows_history_and_toggle(client, outbox):
    app = client.application
    with app.app_context():
        inv = _invoice(due_in=0)
        inv_id = inv.id
    _run(app)
    with app.app_context():
        sent_on = InvoiceReminder.query.one().sent_at.strftime('%d %b %Y')
    page = client.get(f'/dash/invoices/{inv_id}').data.decode()
    assert 'Automatic Reminders' in page
    assert 'On the due date' in page and 'Sent ' + sent_on in page
    assert '3 days before due' in page

    client.post(f'/dash/invoices/{inv_id}/toggle-reminders')
    with app.app_context():
        assert db.session.get(Invoice, inv_id).send_reminders is False
        inv = db.session.get(Invoice, inv_id)
        inv.due_date = date.today() - timedelta(days=7)
        db.session.commit()
    _run(app)
    assert len(outbox) == 1  # opted out: the +7 step isn't sent


def test_settings_save_schedule(client):
    app = client.application
    r = client.post('/dash/settings/save', data={
        'tab': 'email', 'invoice_reminders_enabled': 'on',
        'invoice_reminder_offsets': '14, -1, bogus', 'invoice_reminder_message': ' Thanks! ',
    })
    assert r.status_code == 302
    with app.app_context():
        b = db.session.get(BusinessSettings, 1)
        assert b.invoice_reminders_enabled is True
        assert b.invoice_reminder_offsets == '-1, +14'
        assert b.invoice_reminder_message == 'Thanks!'
    assert client.get('/dash/settings/email-preview/invoice_reminder').status_code == 200
