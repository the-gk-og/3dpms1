"""Accounting export / GST summary, TOTP two-factor sign-in, and automatic backups."""
import csv
import io
import os
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime

import pyotp
import pytest

from app import create_app, db
from app.models import BusinessSettings, User, Client, Invoice, InvoiceItem, Payment, TwoFactorRecoveryCode


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    tmp = tempfile.mkdtemp()
    uploads = os.path.join(tmp, 'uploads')
    os.makedirs(os.path.join(uploads, 'job_files', 'JOB-0001'))
    with open(os.path.join(uploads, 'job_files', 'JOB-0001', 'part.stl'), 'w') as f:
        f.write('solid part')
    application = create_app({
        'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}',
        'BACKUP_DIR': os.path.join(tmp, 'backups'), 'BACKUP_UPLOADS_DIR': uploads,
        'BACKUP_STATIC_UPLOADS_DIR': os.path.join(tmp, 'static_uploads'),
    })
    with application.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        db.session.commit()
    yield application
    with application.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def client(app):
    # Not used as a context manager: a kept-open request context would share `g` (and
    # Flask-Login's cached user) with the separate anonymous clients some tests create.
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    yield c


def _csv(resp):
    assert resp.status_code == 200, resp.data[:300]
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


def _invoice(number, total, created, status='Sent', client_name='Ava Thompson', items=(), paid_at=None):
    c = Client.query.filter_by(name=client_name).first() or Client(name=client_name, email='ava@example.com')
    db.session.add(c)
    db.session.flush()
    inv = Invoice(invoice_number=number, client_id=c.id, total=total, status=status, created_at=created,
                  paid_at=paid_at, due_date=date(created.year, created.month, 28))
    db.session.add(inv)
    db.session.flush()
    for desc, price in items:
        db.session.add(InvoiceItem(invoice_id=inv.id, description=desc, item_type='flat', unit_price=price))
    db.session.flush()
    return inv


def _set_gst(app, on):
    with app.app_context():
        BusinessSettings.query.first().gst_registered = on
        db.session.commit()


# --- Accounting export ----------------------------------------------------------------

def _seed_invoices(app):
    with app.app_context():
        _invoice('INV-1', 110.0, datetime(2026, 8, 5), status='Paid', items=[('Bracket', 100.0)],
                 paid_at=datetime(2026, 8, 10))
        inv2 = _invoice('INV-2', 220.0, datetime(2026, 11, 2), client_name='Ben Lee')
        db.session.add(Payment(invoice_id=inv2.id, amount=55.0, method='Bank Transfer', paid_at=datetime(2026, 11, 3)))
        _invoice('INV-3', 33.0, datetime(2026, 9, 1), status='Cancelled')
        _invoice('INV-4', 99.0, datetime(2026, 9, 2), status='Draft')
        _invoice('INV-OLD', 500.0, datetime(2026, 5, 2))  # previous financial year
        db.session.commit()


def test_generic_invoice_export_with_gst(app, client):
    _seed_invoices(app)
    _set_gst(app, True)
    rows = _csv(client.get('/dash/accounting/invoices.csv?start=2026-07-01&end=2026-12-31'))
    header, body = rows[0], rows[1:]
    assert header[:3] == ['Invoice Number', 'Reference', 'Date']
    by_number = {r[0]: dict(zip(header, r)) for r in body}
    assert set(by_number) == {'INV-1', 'INV-2', 'INV-3'}  # draft and out-of-range excluded
    inv1 = by_number['INV-1']
    assert (inv1['Subtotal (ex GST)'], inv1['GST'], inv1['Total'], inv1['Status']) == ('100.00', '10.00', '110.00', 'Paid')
    assert inv1['Client'] == 'Ava Thompson'
    assert by_number['INV-2']['Amount Paid'] == '55.00' and by_number['INV-2']['Balance Due'] == '165.00'
    assert by_number['INV-3']['GST'] == '0.00'  # cancelled


def test_generic_invoice_export_without_gst(app, client):
    _seed_invoices(app)
    rows = _csv(client.get('/dash/accounting/invoices.csv?start=2026-08-01&end=2026-08-31'))
    assert len(rows) == 2
    row = dict(zip(rows[0], rows[1]))
    assert (row['Subtotal (ex GST)'], row['GST'], row['Total']) == ('110.00', '0.00', '110.00')


def test_xero_invoice_export_layout(app, client):
    _seed_invoices(app)
    _set_gst(app, True)
    with app.app_context():  # line items short of the total -> surcharge line
        _invoice('INV-5', 105.0, datetime(2026, 10, 1), items=[('Vase', 60.0), ('Lid', 40.0)])
        db.session.commit()
    rows = _csv(client.get('/dash/accounting/invoices.csv?format=xero&start=2026-07-01&end=2026-12-31'))
    header = rows[0]
    assert header[0] == '*ContactName' and '*InvoiceNumber' in header and '*TaxType' in header
    recs = [dict(zip(header, r)) for r in rows[1:]]
    numbers = [r['*InvoiceNumber'] for r in recs]
    assert 'INV-3' not in numbers  # cancelled left out
    inv5 = [r for r in recs if r['*InvoiceNumber'] == 'INV-5']
    assert [(r['*Description'], r['*UnitAmount']) for r in inv5] == [('Vase', '60.00'), ('Lid', '40.00'), ('Surcharge', '5.00')]
    assert inv5[0]['*InvoiceDate'] == '01/10/2026' and inv5[0]['*TaxType'] == 'GST on Income'
    assert inv5[0]['*AccountCode'] == '200' and inv5[0]['Currency'] == 'AUD'
    inv2 = [r for r in recs if r['*InvoiceNumber'] == 'INV-2']
    assert len(inv2) == 1 and inv2[0]['*UnitAmount'] == '220.00'  # no items -> single line


def test_payments_export_includes_marked_paid(app, client):
    _seed_invoices(app)
    _set_gst(app, True)
    rows = _csv(client.get('/dash/accounting/payments.csv?start=2026-07-01&end=2026-12-31'))
    recs = [dict(zip(rows[0], r)) for r in rows[1:]]
    assert [(r['Invoice Number'], r['Amount'], r['GST'], r['Source']) for r in recs] == [
        ('INV-1', '110.00', '10.00', 'marked paid'),
        ('INV-2', '55.00', '5.00', 'manual'),
    ]
    xero = _csv(client.get('/dash/accounting/payments.csv?format=xero&start=2026-07-01&end=2026-12-31'))
    assert xero[0] == ['*Date', '*Amount', 'Payee', 'Description', 'Reference']
    assert xero[2][:3] == ['03/11/2026', '55.00', 'Ben Lee']


def test_gst_summary_by_quarter(app, client):
    _seed_invoices(app)
    page = client.get('/dash/accounting/?fy=2027')
    assert b'isn\xe2\x80\x99t turned on' in page.data
    assert client.get('/dash/accounting/gst.csv?fy=2027').status_code == 404

    _set_gst(app, True)
    from app.accounting import gst_summary, fy_quarters
    assert fy_quarters(2027)[0][1:] == (date(2026, 7, 1), date(2026, 10, 1))
    with app.app_context():
        quarters, totals = gst_summary(2027)
    q1, q2 = quarters[0], quarters[1]
    assert (q1['invoice_count'], q1['invoiced'], q1['invoiced_gst']) == (1, 110.0, 10.0)  # cancelled excluded
    assert (q1['received'], q1['received_gst']) == (110.0, 10.0)
    assert (q2['invoiced'], q2['invoiced_gst'], q2['received'], q2['received_gst']) == (220.0, 20.0, 55.0, 5.0)
    assert totals['invoiced_gst'] == 30.0

    page = client.get('/dash/accounting/?fy=2027')
    assert page.status_code == 200 and b'Q1 Jul' in page.data
    rows = _csv(client.get('/dash/accounting/gst.csv?fy=2027'))
    assert rows[1][0].startswith('Q1') and rows[1][4:6] == ['110.00', '10.00']
    assert rows[-1][0].startswith('FY2026')


def test_gst_setting_saved_from_business_tab(app, client):
    client.post('/dash/settings/save', data={'tab': 'business', 'name': 'Acme 3D', 'gst_registered': 'on'})
    with app.app_context():
        assert BusinessSettings.query.first().gst_registered is True


def test_accounting_requires_login(app):
    anon = app.test_client()
    assert anon.get('/dash/accounting/invoices.csv').status_code == 302


# --- Two-factor sign-in ---------------------------------------------------------------

def _enable_2fa(client):
    client.get('/dash/settings/2fa/setup')
    with client.session_transaction() as sess:
        secret = sess['pending_totp_secret']
    resp = client.post('/dash/settings/2fa/setup', data={'code': pyotp.TOTP(secret).now()})
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/dash/settings/2fa/recovery-codes')
    page = client.get('/dash/settings/2fa/recovery-codes')
    import re
    codes = re.findall(r'<code>([a-z0-9]{5}-[a-z0-9]{5})</code>', page.get_data(as_text=True))
    return secret, codes


def test_totp_setup_shows_recovery_codes_once_and_stores_hashes(app, client):
    secret, codes = _enable_2fa(client)
    assert len(codes) == 8 and len(set(codes)) == 8
    # Shown once only.
    assert client.get('/dash/settings/2fa/recovery-codes').status_code == 302
    with app.app_context():
        stored = [r.code_hash for r in TwoFactorRecoveryCode.query.all()]
        assert len(stored) == 8
        assert not any(c in h or c.replace('-', '') in h for c in codes for h in stored)
        assert User.query.first().two_factor_enabled


def _login(c):
    return c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})


def test_login_requires_code_then_accepts_totp(app, client):
    secret, _ = _enable_2fa(client)
    c = app.test_client()
    resp = _login(c)
    assert resp.headers['Location'].endswith('/dash/auth/verify-2fa')
    assert c.get('/dash/settings/').status_code == 302  # not signed in yet
    c.post('/dash/auth/verify-2fa', data={'code': '000000' if pyotp.TOTP(secret).now() != '000000' else '111111'})
    assert c.get('/dash/settings/').status_code == 302
    resp = c.post('/dash/auth/verify-2fa', data={'code': pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert c.get('/dash/settings/').status_code == 200


def test_recovery_code_works_once(app, client):
    _, codes = _enable_2fa(client)
    c = app.test_client()
    _login(c)
    c.post('/dash/auth/verify-2fa', data={'code': codes[0].upper()})
    assert c.get('/dash/settings/').status_code == 200
    c = app.test_client()
    _login(c)
    c.post('/dash/auth/verify-2fa', data={'code': codes[0]})
    assert c.get('/dash/settings/').status_code == 302  # already used
    with app.app_context():
        from app.two_factor import remaining_recovery_codes
        assert remaining_recovery_codes(User.query.first()) == 7


def test_too_many_wrong_codes_restarts_login(app, client):
    secret, _ = _enable_2fa(client)
    c = app.test_client()
    _login(c)
    for _ in range(5):
        resp = c.post('/dash/auth/verify-2fa', data={'code': 'zzzzz-zzzzz'})
    assert resp.headers['Location'].endswith('/dash/auth/login')
    resp = c.post('/dash/auth/verify-2fa', data={'code': pyotp.TOTP(secret).now()})
    assert resp.headers['Location'].endswith('/dash/auth/login')
    assert c.get('/dash/settings/').status_code == 302


def test_disable_requires_current_code(app, client):
    secret, _ = _enable_2fa(client)
    client.post('/dash/settings/2fa/disable', data={'code': '123', 'password': 'password123'})
    with app.app_context():
        assert User.query.first().two_factor_enabled
    client.post('/dash/settings/2fa/disable', data={'code': pyotp.TOTP(secret).now()})
    with app.app_context():
        user = User.query.first()
        assert not user.two_factor_enabled and user.totp_secret is None
        assert TwoFactorRecoveryCode.query.count() == 0


def test_regenerate_recovery_codes(app, client):
    secret, old = _enable_2fa(client)
    resp = client.post('/dash/settings/2fa/recovery-codes/regenerate', data={'code': pyotp.TOTP(secret).now()})
    assert resp.headers['Location'].endswith('/dash/settings/2fa/recovery-codes')
    page = client.get('/dash/settings/2fa/recovery-codes').get_data(as_text=True)
    assert old[0] not in page
    with app.app_context():
        from app.two_factor import use_recovery_code
        assert not use_recovery_code(User.query.first(), old[0])


# --- Backups --------------------------------------------------------------------------

def test_backup_cli_creates_consistent_zip(app):
    with app.app_context():
        _invoice('INV-B', 42.0, datetime(2026, 10, 1))
        db.session.commit()
    result = app.test_cli_runner().invoke(args=['backup'])
    assert result.exit_code == 0, result.output
    with app.app_context():
        from app.backup import list_backups, backups_dir
        backups = list_backups()
        assert len(backups) == 1
        path = os.path.join(backups_dir(), backups[0]['name'])
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        assert 'app.db' in names and 'uploads/job_files/JOB-0001/part.stl' in names
        extracted = tempfile.mkdtemp()
        zf.extract('app.db', extracted)
    con = sqlite3.connect(os.path.join(extracted, 'app.db'))
    assert con.execute("SELECT total FROM invoice WHERE invoice_number = 'INV-B'").fetchone() == (42.0,)
    con.close()


def test_backup_rotation_keeps_newest(app):
    with app.app_context():
        from app.backup import backups_dir, list_backups, prune_backups, create_backup
        d = backups_dir()
        for i in range(5):
            with open(os.path.join(d, f'3dpms-backup-2026010{i + 1}-020000.zip'), 'wb') as f:
                f.write(b'x')
        with open(os.path.join(d, 'notes.txt'), 'w') as f:
            f.write('not a backup')
        removed = prune_backups(3)
        assert sorted(removed) == ['3dpms-backup-20260101-020000.zip', '3dpms-backup-20260102-020000.zip']
        assert [b['name'] for b in list_backups()] == [
            '3dpms-backup-20260105-020000.zip', '3dpms-backup-20260104-020000.zip', '3dpms-backup-20260103-020000.zip']
        assert os.path.exists(os.path.join(d, 'notes.txt'))

        BusinessSettings.query.first().backup_keep_count = 2
        db.session.commit()
        new = create_backup()
        assert [b['name'] for b in list_backups()] == [new, '3dpms-backup-20260105-020000.zip']


def test_backup_settings_page_run_and_download(app, client):
    page = client.get('/dash/settings/?tab=export')
    assert b'Last backup: <strong>never' in page.data
    resp = client.post('/dash/settings/backups/run')
    assert resp.status_code == 302
    with app.app_context():
        from app.backup import list_backups
        name = list_backups()[0]['name']
    page = client.get('/dash/settings/?tab=export')
    assert name.encode() in page.data and b'never' not in page.data
    dl = client.get(f'/dash/settings/backups/{name}')
    assert dl.status_code == 200 and dl.mimetype == 'application/zip' and dl.data[:2] == b'PK'
    # Path-safe: only real backup names in the backups folder.
    for bad in ('..%2Fapp.db', 'app.db', '3dpms-backup-20990101-000000.zip', '..%2F..%2Fetc%2Fpasswd'):
        assert client.get(f'/dash/settings/backups/{bad}').status_code == 404
    anon = app.test_client()
    assert anon.get(f'/dash/settings/backups/{name}').status_code == 302
    assert anon.post('/dash/settings/backups/run').status_code == 302


def test_backup_keep_count_setting(app, client):
    client.post('/dash/settings/save', data={'tab': 'export', 'backup_form': '1', 'backup_keep_count': '7'})
    with app.app_context():
        assert BusinessSettings.query.first().backup_keep_count == 7
