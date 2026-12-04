"""Warranty replacement slips on jobs."""
import os
import tempfile

import pytest

from app import create_app, db
from app.main import _parse_warranty_items
from app.models import BusinessSettings, Client, Job, Quote, QuoteItem, User, WarrantyReplacement


@pytest.fixture()
def client():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', abn='12 345 678 901'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        ava = Client(name='Ava Thompson', email='ava@example.com')
        db.session.add(ava)
        db.session.flush()
        quote = Quote(quote_number='Q-1', reference_number='REF-AVA', client_id=ava.id, status='Accepted', total=40)
        db.session.add(quote)
        db.session.flush()
        db.session.add(QuoteItem(quote_id=quote.id, description='Wall bracket', item_type='flat',
                                 quantity=2, unit_price=10))
        db.session.add(Job(job_number='J-1', reference_number='REF-AVA', title='Wall brackets',
                           client_id=ava.id, quote_id=quote.id, status='Complete'))
        db.session.commit()
    with app.test_client() as c:
        c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
        c.app_ref = app
        yield c
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


def _job_id(c):
    with c.app_ref.app_context():
        return Job.query.one().id


def test_parse_items():
    assert _parse_warranty_items('2 x Bracket\n\n  Lid \n3× Clip') == [
        {'description': 'Bracket', 'qty': 2}, {'description': 'Lid', 'qty': 1}, {'description': 'Clip', 'qty': 3}]
    assert _parse_warranty_items('Bracket x4\nPart X') == [
        {'description': 'Bracket', 'qty': 4}, {'description': 'Part X', 'qty': 1}]
    assert _parse_warranty_items('') == []


def test_job_page_offers_warranty_form_prefilled_from_quote(client):
    page = client.get(f'/dash/jobs/{_job_id(client)}').get_data(as_text=True)
    assert 'New warranty replacement' in page
    assert '2 x Wall bracket' in page


def test_create_numbers_and_renders_slip(client):
    job_id = _job_id(client)
    form = {'items': '1 x Wall bracket', 'reason': 'broke', 'details': 'Clip snapped',
            'original_part': 'keep', 'original_date': '2026-11-20', 'notes': 'Reprinted in PETG'}
    r = client.post(f'/dash/jobs/{job_id}/warranty', data=form)
    assert r.status_code == 302 and '/warranty/' in r.headers['Location'] and r.headers['Location'].endswith('/slip')
    pdf = client.get(r.headers['Location'])
    assert pdf.status_code == 200 and pdf.mimetype == 'application/pdf' and pdf.data.startswith(b'%PDF')
    assert 'W1-warranty-replacement.pdf' in pdf.headers['Content-Disposition']

    client.post(f'/dash/jobs/{job_id}/warranty', data={**form, 'reason': 'nonsense'})
    with client.app_ref.app_context():
        reps = WarrantyReplacement.query.order_by(WarrantyReplacement.number).all()
        assert [r.number for r in reps] == [1, 2]
        assert reps[0].reference.endswith('-W1') and reps[0].reason_label == 'Broke in normal use'
        assert reps[0].item_list == [{'description': 'Wall bracket', 'qty': 1}]
        assert reps[1].reason == 'other'
    assert 'W2' in client.get(f'/dash/jobs/{job_id}').get_data(as_text=True)


def test_needs_items_and_delete(client):
    job_id = _job_id(client)
    r = client.post(f'/dash/jobs/{job_id}/warranty', data={'items': '  ', 'reason': 'defect'})
    assert r.status_code == 302 and r.headers['Location'].endswith('#warranty')
    client.post(f'/dash/jobs/{job_id}/warranty', data={'items': 'Lid', 'reason': 'defect'})
    with client.app_ref.app_context():
        rid = WarrantyReplacement.query.one().id
    # A replacement can only be opened through its own job.
    assert client.get(f'/dash/jobs/{job_id + 1}/warranty/{rid}/slip').status_code == 404
    client.post(f'/dash/jobs/{job_id}/warranty/{rid}/delete')
    with client.app_ref.app_context():
        assert WarrantyReplacement.query.count() == 0


def test_delivery_slip_still_renders(client):
    r = client.get(f'/dash/jobs/{_job_id(client)}/packing-slip/preview')
    assert r.status_code == 200 and r.data.startswith(b'%PDF')


def test_requires_login(client):
    client.get('/dash/auth/logout')
    r = client.get(f'/dash/jobs/{_job_id(client)}/warranty/1/slip')
    assert r.status_code == 302 and '/dash/auth/login' in r.headers['Location']
