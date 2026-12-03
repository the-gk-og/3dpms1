"""Bambu Lab live status: MQTT report parsing, stored state, job automation, the
Printers page / JSON endpoint and the customer tracking line. No network — MQTT
payloads are fed straight to the parser, and poll_once is monkeypatched."""
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta

import pytest

from app import create_app, db
from app import bambu
from app.models import (
    AuditLog, BusinessSettings, Client, Job, Printer, PrinterStatus, Quote, User,
)

MOBILE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148'

FULL_REPORT = {
    'print': {
        'command': 'push_status',
        'gcode_state': 'RUNNING',
        'mc_percent': 64,
        'mc_remaining_time': 125,
        'layer_num': 120,
        'total_layer_num': 300,
        'subtask_name': 'Bracket_v3',
        'gcode_file': '/data/Metadata/plate_1.gcode',
        'nozzle_temper': 219.94,
        'nozzle_target_temper': 220,
        'bed_temper': 54.8,
        'bed_target_temper': 55,
        'chamber_temper': 31,
    }
}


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


def _printer(**kw):
    p = Printer(name=kw.pop('name', 'X2D'), active=True, bambu_enabled=True, bambu_ip='192.168.1.50',
                bambu_serial='0938AB123456789', bambu_access_code='12345678', **kw)
    db.session.add(p)
    db.session.commit()
    return p


def _job(printer, status='Queued', pos=0, email='cust@example.com'):
    c = Client(name='Cust', email=email)
    db.session.add(c)
    db.session.flush()
    q = Quote(quote_number=f'Q-{pos}-{status}', client_id=c.id, reference_number=f'REF-2026-{pos:04d}', status='In Production')
    db.session.add(q)
    db.session.flush()
    j = Job(title=f'Job {pos}', status=status, client_id=c.id, quote_id=q.id,
            printer_id=printer.id if printer else None, queue_position=pos)
    db.session.add(j)
    db.session.commit()
    return j


# --- parser ------------------------------------------------------------------------

def test_parse_full_report():
    f = bambu.parse_report(json.dumps(FULL_REPORT).encode())
    assert f['gcode_state'] == 'RUNNING'
    assert f['percent'] == 64 and f['remaining_minutes'] == 125
    assert f['layer'] == 120 and f['total_layers'] == 300
    assert f['file_name'] == 'Bracket_v3'
    assert f['nozzle_temp'] == 219.9 and f['nozzle_target'] == 220
    assert f['bed_temp'] == 54.8 and f['chamber_temp'] == 31


def test_parse_delta_only_has_changed_fields():
    f = bambu.parse_report({'print': {'mc_percent': '65', 'nozzle_temper': 220.1, 'sequence_id': '7'}})
    assert f == {'percent': 65, 'nozzle_temp': 220.1}


def test_parse_ignores_junk_and_other_messages():
    assert bambu.parse_report(b'not json') == {}
    assert bambu.parse_report(b'[1,2]') == {}
    assert bambu.parse_report({'info': {'command': 'get_version'}}) == {}
    assert bambu.parse_report({'print': {'mc_percent': 'abc', 'gcode_state': ''}}) == {}


def test_parse_clamps_and_cleans():
    f = bambu.parse_report({'print': {'mc_percent': 140, 'mc_remaining_time': -3,
                                      'gcode_file': 'C:\\prints\\Widget.gcode.3mf', 'gcode_state': 'finish'}})
    assert f['percent'] == 100 and f['remaining_minutes'] == 0
    assert f['file_name'] == 'Widget' and f['gcode_state'] == 'FINISH'


def test_parse_dual_nozzle_packed_temps():
    packed = (215 << 16) | 210  # target 215, current 210
    f = bambu.parse_report({'print': {'gcode_state': 'RUNNING', 'device': {
        'extruder': {'state': 0x10, 'info': [{'id': 0, 'temp': 25}, {'id': 1, 'temp': packed}]},
        'bed': {'info': {'temp': (60 << 16) | 58}},
        'ctc': {'info': {'temp': 33}},
    }}})
    assert f['nozzle_temp'] == 210 and f['nozzle_target'] == 215
    assert f['bed_temp'] == 58 and f['bed_target'] == 60
    assert f['chamber_temp'] == 33


def test_format_remaining():
    assert bambu.format_remaining(45) == 'about 45 min'
    assert bambu.format_remaining(0) == 'about 1 min'
    assert bambu.format_remaining(125) == 'about 2 h'
    assert bambu.format_remaining(95) == 'about 1.5 h'


# --- storing + automation -------------------------------------------------------------

def test_apply_report_stores_state_and_merges_deltas(app):
    with app.app_context():
        p = _printer()
        bambu.apply_report(p, bambu.parse_report(FULL_REPORT))
        db.session.commit()
        bambu.apply_report(p, bambu.parse_report({'print': {'mc_percent': 70}}))
        db.session.commit()
        s = PrinterStatus.query.filter_by(printer_id=p.id).one()
        assert s.percent == 70 and s.gcode_state == 'RUNNING' and s.file_name == 'Bracket_v3'
        assert s.updated_at is not None and s.last_error is None


def test_running_then_finish_moves_first_queued_job(app):
    with app.app_context():
        p = _printer()
        first, second = _job(p, pos=0), _job(p, pos=1)
        changes = bambu.apply_report(p, {'gcode_state': 'RUNNING'})
        db.session.commit()
        assert [(c[0].id, c[2]) for c in changes] == [(first.id, 'Printing')]
        assert db.session.get(Job, second.id).status == 'Queued'
        # Further RUNNING reports (deltas, pause/resume) don't move anything else.
        assert bambu.apply_report(p, {'gcode_state': 'PAUSE'}) == []
        assert bambu.apply_report(p, {'gcode_state': 'RUNNING'}) == []
        bambu.apply_report(p, {'gcode_state': 'FINISH'})
        db.session.commit()
        assert db.session.get(Job, first.id).status == 'Post-Processing'
        # Next print starts -> the next queued job, not the post-processing one.
        bambu.apply_report(p, {'gcode_state': 'PREPARE'})
        bambu.apply_report(p, {'gcode_state': 'RUNNING'})
        db.session.commit()
        assert db.session.get(Job, second.id).status == 'Printing'
        assert db.session.get(Job, first.id).status == 'Post-Processing'
        assert AuditLog.query.filter_by(action='job_status_auto').count() == 3


def test_running_keeps_a_job_already_marked_printing(app):
    with app.app_context():
        p = _printer()
        queued, printing = _job(p, pos=0), _job(p, status='Printing', pos=1)
        assert bambu.apply_report(p, {'gcode_state': 'RUNNING'}) == []
        assert db.session.get(Job, queued.id).status == 'Queued'
        bambu.apply_report(p, {'gcode_state': 'FINISH'})
        assert db.session.get(Job, printing.id).status == 'Post-Processing'


def test_automation_can_be_turned_off_per_printer(app):
    with app.app_context():
        p = _printer(bambu_auto_status=False)
        j = _job(p)
        assert bambu.apply_report(p, {'gcode_state': 'RUNNING'}) == []
        assert db.session.get(Job, j.id).status == 'Queued'
        assert PrinterStatus.query.one().gcode_state == 'RUNNING'


def test_automation_ignores_other_printers_and_failed_prints(app):
    with app.app_context():
        p, other = _printer(), _printer(name='Other')
        j = _job(other)
        bambu.apply_report(p, {'gcode_state': 'RUNNING'})
        assert db.session.get(Job, j.id).status == 'Queued'
        j2 = _job(p, status='Printing', pos=3)
        bambu.apply_report(p, {'gcode_state': 'FAILED'})
        assert db.session.get(Job, j2.id).status == 'Printing'


# --- web ---------------------------------------------------------------------------

def test_edit_printer_saves_bambu_settings_and_masks_code(app, client):
    with app.app_context():
        p = Printer(name='X2D', active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id
    form = {'name': 'X2D', 'model': 'Bambu Lab X2D', 'notes': '', 'bambu_form': '1',
            'bambu_enabled': '1', 'bambu_ip': '192.168.1.50', 'bambu_serial': '0938ab123456789',
            'bambu_access_code': 'secret99', 'bambu_auto_status': '1'}
    client.post(f'/dash/printers/{pid}/edit', data=form)
    with app.app_context():
        p = db.session.get(Printer, pid)
        assert p.bambu_enabled and p.bambu_configured and p.bambu_serial == '0938AB123456789'
        assert p.bambu_access_code == 'secret99'
        raw = db.session.execute(db.text('SELECT bambu_access_code FROM printer')).scalar()
        assert raw and 'secret99' not in raw  # encrypted at rest
    page = client.get('/dash/printers/').get_data(as_text=True)
    assert 'secret99' not in page and 'saved — leave blank to keep' in page
    # Blank code keeps the saved one; unticking switches off.
    form.update(bambu_access_code='', bambu_auto_status='')
    form.pop('bambu_enabled')
    client.post(f'/dash/printers/{pid}/edit', data=form)
    with app.app_context():
        p = db.session.get(Printer, pid)
        assert p.bambu_access_code == 'secret99' and not p.bambu_enabled and not p.bambu_auto_status
    # Bad input is rejected without saving.
    client.post(f'/dash/printers/{pid}/edit', data=dict(form, bambu_ip='http://x/; rm', bambu_enabled='1'))
    with app.app_context():
        assert db.session.get(Printer, pid).bambu_ip == '192.168.1.50'


def test_edit_without_bambu_form_leaves_settings(app, client):
    with app.app_context():
        pid = _printer().id
    client.post(f'/dash/printers/{pid}/edit', data={'name': 'Renamed', 'model': '', 'notes': ''})
    with app.app_context():
        p = db.session.get(Printer, pid)
        assert p.name == 'Renamed' and p.bambu_enabled and p.bambu_access_code == '12345678'


def test_printers_page_and_live_json(app, client):
    with app.app_context():
        p = _printer()
        j = _job(p, status='Printing')
        bambu.apply_report(p, bambu.parse_report(FULL_REPORT))
        db.session.commit()
        pid, number = p.id, j.display_number
    page = client.get('/dash/printers/').get_data(as_text=True)
    assert 'data-live-printer' in page and '64%' in page and 'about 2 h left' in page
    assert 'Refresh now' in page
    mobile = client.get('/dash/printers/', headers={'User-Agent': MOBILE_UA}).get_data(as_text=True)
    assert 'data-live-printer' in mobile and '64%' in mobile
    data = client.get('/dash/printers/live').get_json()
    row = data['printers'][0]
    assert row['id'] == pid and row['state'] == 'RUNNING' and row['percent'] == 64
    assert row['fresh'] and row['eta'] and row['job'] == number
    assert '64%' in row['html'] and '12345678' not in json.dumps(data)


def test_live_json_requires_login(app):
    with app.test_client() as anon:
        r = anon.get('/dash/printers/live')
        assert r.status_code in (302, 401)


def test_stale_state_is_not_shown_as_live(app, client):
    with app.app_context():
        p = _printer()
        bambu.apply_report(p, {'gcode_state': 'RUNNING', 'percent': 10},
                           now=datetime.utcnow() - timedelta(hours=1))
        db.session.commit()
    row = client.get('/dash/printers/live').get_json()['printers'][0]
    assert not row['fresh'] and row['eta'] is None
    assert 'Last report' in row['html']


def test_refresh_now_stores_poll_result(app, client, monkeypatch):
    with app.app_context():
        p = _printer()
        j = _job(p)
        pid, jid = p.id, j.id
    monkeypatch.setattr(bambu, 'poll_once', lambda printer, timeout=10: bambu.parse_report(FULL_REPORT))
    r = client.post(f'/dash/printers/{pid}/live/refresh', follow_redirects=True)
    assert 'Printing' in r.get_data(as_text=True)
    with app.app_context():
        assert PrinterStatus.query.one().percent == 64
        assert db.session.get(Job, jid).status == 'Printing'


def test_refresh_now_records_errors(app, client, monkeypatch):
    with app.app_context():
        pid = _printer().id

    def fail(printer, timeout=10):
        raise bambu.BambuError('could not reach 192.168.1.50:8883 (timed out)')
    monkeypatch.setattr(bambu, 'poll_once', fail)
    r = client.post(f'/dash/printers/{pid}/live/refresh', follow_redirects=True)
    assert 'could not reach' in r.get_data(as_text=True)
    with app.app_context():
        assert 'could not reach' in PrinterStatus.query.one().last_error


def test_poll_once_needs_full_config(app):
    with app.app_context():
        p = Printer(name='Half', bambu_enabled=True, bambu_ip='10.0.0.2')
        with pytest.raises(bambu.BambuError):
            bambu.poll_once(p)


# --- customer tracking -----------------------------------------------------------------

def _track(client, ref, email='cust@example.com'):
    return client.post('/track', data={'job_number': ref, 'verify_method': 'email',
                                       'contact_value': email}).get_data(as_text=True)


def test_track_page_shows_live_progress(app):
    with app.app_context():
        p = _printer()
        _job(p, status='Printing', pos=7)
        bambu.apply_report(p, {'gcode_state': 'RUNNING', 'percent': 64, 'remaining_minutes': 125})
        db.session.commit()
    with app.test_client() as anon:
        html = _track(anon, 'REF-2026-0007')
    assert 'Printing — 64%, about 2 h left' in html


def test_track_page_hides_progress_when_not_live(app):
    with app.app_context():
        p = _printer(bambu_auto_status=False)  # keep the job Queued
        _job(p, status='Queued', pos=8)
        bambu.apply_report(p, {'gcode_state': 'RUNNING', 'percent': 64, 'remaining_minutes': 125})
        p2 = _printer(name='Stale')
        _job(p2, status='Printing', pos=9)
        bambu.apply_report(p2, {'gcode_state': 'RUNNING', 'percent': 30},
                           now=datetime.utcnow() - timedelta(hours=2))
        db.session.commit()
    with app.test_client() as anon:
        assert '64%' not in _track(anon, 'REF-2026-0008')
        assert '30%' not in _track(anon, 'REF-2026-0009')


# --- watcher lock --------------------------------------------------------------------

def test_watcher_exits_when_another_holds_the_lock(app):
    os.makedirs(app.instance_path, exist_ok=True)
    held = bambu._acquire_lock(os.path.join(app.instance_path, 'printers-watch.lock'))
    assert held is not None
    try:
        out = []
        assert bambu.run_watcher(app, echo=out.append) is False
        assert 'already running' in out[0]
    finally:
        held.close()


def test_watcher_stops_cleanly_with_no_printers(app):
    stop = threading.Event()
    stop.set()
    assert bambu.run_watcher(app, stop_event=stop, echo=lambda *_: None) is True
