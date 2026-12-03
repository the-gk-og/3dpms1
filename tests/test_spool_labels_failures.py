"""Spool QR labels / quick log and failed-print tracking."""
import os
import tempfile
from datetime import date, datetime

import pytest

from app import create_app, db
from app.failures import delete_failed_print, log_failed_print, waste_cost
from app.inventory import draw_from_spools
from app.models import (BusinessSettings, FailedPrint, Filament, FilamentSpool, Job, Material, Printer,
                        SpoolUsage, User)
from app.reports import failure_report
from app.spool_log import log_usage, mark_empty, set_remaining_from_weight, spool_tare_g


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
        yield c


def _colour(name='PLA Black', cost_per_kg=25.0, spools=(1000,)):
    m = Material(name='PLA Basic', brand='Bambu Lab', cost_per_kg=cost_per_kg, price_per_kg=60)
    db.session.add(m)
    db.session.flush()
    f = Filament(name=name, color=name.split()[-1], material='PLA', material_id=m.id,
                 cost_per_kg=cost_per_kg, color_hex='#111111')
    db.session.add(f)
    db.session.flush()
    for g in spools:
        db.session.add(FilamentSpool(filament_id=f.id, initial_weight_g=1000, weight_remaining_g=g))
    db.session.flush()
    return f


# ---- deduction ----

def test_draw_prefers_given_spool_then_smallest(app):
    with app.app_context():
        f = _colour(spools=(1000, 300, 150))
        big, mid, small = sorted(f.spools, key=lambda s: s.id)
        usage, short = draw_from_spools(f, 1100, spool=big)
        assert short == 0
        assert [u['spool_id'] for u in usage] == [big.id, small.id]
        assert big.weight_remaining_g == 0 and small.weight_remaining_g == 50 and mid.weight_remaining_g == 300


def test_draw_reports_shortfall(app):
    with app.app_context():
        f = _colour(spools=(100,))
        usage, short = draw_from_spools(f, 130)
        assert short == 30 and f.spools[0].weight_remaining_g == 0


def test_failed_print_deducts_costs_and_restores(app):
    with app.app_context():
        f = _colour(cost_per_kg=32.0, spools=(800,))
        spool = f.spools[0]
        printer = Printer(name='X2D')
        db.session.add(printer)
        db.session.flush()
        job = Job(title='Bracket', printer_id=printer.id)
        db.session.add(job)
        db.session.flush()
        fp, short = log_failed_print(grams=125, reason='spaghetti', minutes_lost=95, job=job, spool=spool)
        db.session.commit()
        assert short == 0
        assert spool.weight_remaining_g == 675
        assert fp.printer_id == printer.id  # defaulted from the job
        assert fp.waste_cost == 4.0  # 125g × $32/kg
        assert fp.filament_name == 'PLA Black' and fp.reason_label == 'Spaghetti'
        assert SpoolUsage.query.filter_by(kind='failure').count() == 1
        assert job.failed_prints == [fp]

        restored = delete_failed_print(fp)
        db.session.commit()
        assert restored == 125 and spool.weight_remaining_g == 800
        assert FailedPrint.query.count() == 0


def test_waste_cost_uses_custom_colour_pricing(app):
    with app.app_context():
        f = _colour(cost_per_kg=20.0)
        f.custom_pricing = True
        f.cost_per_kg = 48.0  # e.g. a silk colour that costs more than the material default
        fp, _ = log_failed_print(grams=50, reason='clog', filament=f)
        assert fp.waste_cost == 2.4 and fp.cost_per_kg == 48.0
    assert waste_cost(333, 30) == 9.99
    assert waste_cost(-5, 25) == 0


def test_unknown_reason_falls_back_to_other(app):
    with app.app_context():
        fp, _ = log_failed_print(grams=0, reason='aliens')
        assert fp.reason == 'other' and fp.waste_cost == 0


# ---- quick log ----

def test_quick_log_usage_weigh_and_empty(app):
    with app.app_context():
        f = _colour(spools=(900,))
        spool = f.spools[0]
        log_usage(spool, 40)
        assert spool.weight_remaining_g == 860
        entry = log_usage(spool, 2000)
        assert spool.weight_remaining_g == 0 and entry.grams == 860

        spool.weight_remaining_g = 500
        settings = BusinessSettings.query.first()
        settings.empty_spool_weight_g = 210
        assert spool_tare_g(spool, settings) == 210
        spool.tare_weight_g = 180
        assert spool_tare_g(spool, settings) == 180
        e = set_remaining_from_weight(spool, 600, 180)
        assert spool.weight_remaining_g == 420 and e.grams == 80
        set_remaining_from_weight(spool, 100, 180)  # below the empty spool weight
        assert spool.weight_remaining_g == 0
        spool.weight_remaining_g = 50
        mark_empty(spool)
        assert spool.weight_remaining_g == 0


def test_quick_log_routes(app, client):
    with app.app_context():
        f = _colour(spools=(1000,))
        job = Job(title='Vase')
        db.session.add(job)
        db.session.commit()
        spool_id, job_id = f.spools[0].id, job.id
    r = client.get(f'/dash/filament/spool/{spool_id}/log')
    assert r.status_code == 200 and b'1000' in r.data
    client.post(f'/dash/filament/spool/{spool_id}/log/use', data={'grams': '35.5', 'job_id': job_id})
    client.post(f'/dash/filament/spool/{spool_id}/log/weigh', data={'gross_g': '1100', 'tare_g': '250', 'save_tare': 'on'})
    with app.app_context():
        s = FilamentSpool.query.get(spool_id)
        assert s.weight_remaining_g == 850 and s.tare_weight_g == 250
        assert SpoolUsage.query.filter_by(kind='usage').first().job_id == job_id
    client.post(f'/dash/filament/spool/{spool_id}/log/empty')
    with app.app_context():
        assert FilamentSpool.query.get(spool_id).weight_remaining_g == 0
    # mobile variant renders too
    r = client.get(f'/dash/filament/spool/{spool_id}/log', headers={'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148'})
    assert r.status_code == 200


def test_quick_log_requires_login(app):
    with app.app_context():
        f = _colour()
        db.session.commit()
        sid = f.spools[0].id
    r = app.test_client().get(f'/dash/filament/spool/{sid}/log')
    assert r.status_code in (302, 401)


def test_labels_and_qr(app, client):
    with app.app_context():
        f = _colour(spools=(1000, 500))
        db.session.commit()
        ids = [s.id for s in f.spools]
    r = client.get(f'/dash/filament/spool/{ids[0]}/qr.svg')
    assert r.status_code == 200 and r.mimetype == 'image/svg+xml' and b'<svg' in r.data
    r = client.get(f'/dash/filament/spool/{ids[0]}/label')
    assert r.status_code == 200 and b'SPOOL #' in r.data and b'<?xml' not in r.data
    r = client.get('/dash/filament/labels')
    assert r.status_code == 200 and r.data.count(b'class="label"') == 2
    r = client.get(f'/dash/filament/labels?spool={ids[1]}')
    assert r.data.count(b'class="label"') == 1


def test_failure_routes(app, client):
    with app.app_context():
        f = _colour(cost_per_kg=30, spools=(400,))
        db.session.commit()
        sid = f.spools[0].id
    assert client.get('/dash/filament/failures').status_code == 200
    client.post('/dash/filament/failures/add', data={'reason': 'adhesion', 'source': f'spool:{sid}', 'grams': '20',
                                                    'hours': '1', 'minutes': '30', 'failed_on': '2026-11-02'})
    with app.app_context():
        fp = FailedPrint.query.one()
        assert fp.minutes_lost == 90 and fp.waste_cost == 0.6 and fp.failed_at.date() == date(2026, 11, 2)
        assert FilamentSpool.query.get(sid).weight_remaining_g == 380
        fid = fp.id
    assert client.get('/dash/filament/failures').status_code == 200
    client.post(f'/dash/filament/failures/{fid}/delete')
    with app.app_context():
        assert FailedPrint.query.count() == 0 and FilamentSpool.query.get(sid).weight_remaining_g == 400


# ---- reports ----

def test_failure_report_aggregation(app, client):
    with app.app_context():
        f = _colour(cost_per_kg=20, spools=(1000,))
        p1, p2 = Printer(name='X2D'), Printer(name='P1S')
        db.session.add_all([p1, p2])
        db.session.flush()
        # Completed jobs in Nov 2026: two on X2D, one on P1S; one in Oct (outside "this month")
        for printer, when in ((p1, datetime(2026, 11, 3)), (p1, datetime(2026, 11, 9)),
                              (p2, datetime(2026, 11, 12)), (p1, datetime(2026, 10, 20))):
            db.session.add(Job(title='j', status='Complete', printer_id=printer.id, completed_at=when))
        log_failed_print(grams=100, reason='spaghetti', minutes_lost=60, printer=p1, filament=f,
                         failed_at=datetime(2026, 11, 4))
        log_failed_print(grams=50, reason='spaghetti', minutes_lost=30, printer=p1, filament=f,
                         failed_at=datetime(2026, 11, 20))
        log_failed_print(grams=25, reason='adhesion', printer=p2, filament=f, failed_at=datetime(2026, 11, 21))
        log_failed_print(grams=200, reason='clog', printer=p2, filament=f, failed_at=datetime(2026, 10, 2))
        db.session.commit()

        rep = failure_report('this_month', today=date(2026, 11, 25))
        t = rep['totals']
        assert t['count'] == 3 and t['completed'] == 3
        assert t['rate'] == 50.0
        assert t['grams'] == 175 and t['cost'] == 3.5 and t['minutes'] == 90
        assert [r['reason'] for r in rep['by_reason']] == ['spaghetti', 'adhesion']
        assert rep['by_reason'][0]['cost'] == 3.0
        by_p = {p['name']: p for p in rep['by_printer']}
        assert by_p['X2D']['count'] == 2 and by_p['X2D']['completed'] == 2 and by_p['X2D']['rate'] == 50.0
        assert by_p['P1S']['rate'] == 50.0
        assert len(rep['by_month']) == 1 and rep['by_month'][0]['count'] == 3

        rep = failure_report('all', today=date(2026, 11, 25))
        months = {m['month']: m for m in rep['by_month']}
        assert months[date(2026, 10, 1)]['cost'] == 4.0 and months[date(2026, 11, 1)]['grams'] == 175
        assert rep['totals']['rate'] == 50.0  # 4 failed of 8 attempts

    r = client.get('/dash/reports/?period=all')
    assert r.status_code == 200 and b'Failed prints' in r.data and b'Spaghetti' in r.data


def test_failure_report_empty(app):
    with app.app_context():
        rep = failure_report('this_month', today=date(2026, 11, 25))
        assert rep['totals']['rate'] is None and rep['by_reason'] == [] and rep['by_printer'] == []


def test_deleting_colour_keeps_failure_history(app, client):
    with app.app_context():
        f = _colour()
        log_failed_print(grams=10, reason='other', filament=f)
        db.session.commit()
        fid = f.id
    client.post(f'/dash/filament/{fid}/delete')
    with app.app_context():
        fp = FailedPrint.query.one()
        assert fp.filament_id is None and fp.filament_name == 'PLA Black'
