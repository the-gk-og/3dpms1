"""Live status from Bambu Lab printers over their LAN MQTT interface.

How it works
------------
Each Bambu printer runs an MQTT broker on its LAN IP (TLS, port 8883, username
``bblp``, password = the printer's LAN access code). It publishes JSON reports on
``device/<serial>/report``; after connecting we publish a ``pushall`` request on
``device/<serial>/request`` so it sends one full report straight away (after that
it only sends deltas — the fields that changed).

Design (simplest reliable option)
---------------------------------
Nothing runs inside the web workers, so gunicorn's multiple workers can't start
duplicate pollers:

* ``flask printers-watch`` — a long-running, opt-in process that keeps one MQTT
  connection per enabled printer, writes the latest state into ``PrinterStatus``
  (throttled to one write every few seconds) and runs the job automation. It
  takes a file lock in the instance folder, so starting it twice is harmless:
  the second copy exits. Run it as its own container/service (see
  docker-compose.yml) on a machine that can reach the printer's LAN IP.
* "Refresh now" on the Printers page — connects once, asks for ``pushall``,
  stores the first full report and disconnects (a few seconds). Works without
  the watcher, e.g. to check the settings are right.

The dashboard polls a small JSON endpoint (``printers.live_json``) to refresh the
live cards; the customer tracking page reads the stored state when it renders.

The printer's certificate is self-signed by Bambu, so TLS is used for encryption
only — the certificate isn't verified (the same as Bambu Studio / Home Assistant
integrations do on the LAN).
"""
import json
import logging
import os
import secrets
import ssl
import threading
from datetime import datetime, timedelta

from app import db
from app.models import AuditLog, Job, Printer, PrinterStatus

log = logging.getLogger(__name__)

MQTT_PORT = 8883
MQTT_USER = 'bblp'
PUSHALL = json.dumps({'pushing': {'sequence_id': '0', 'command': 'pushall'}})

# gcode_state values the printer reports -> what we show.
STATE_LABELS = {
    'IDLE': 'Idle',
    'INIT': 'Starting',
    'PREPARE': 'Preparing',
    'SLICING': 'Slicing',
    'RUNNING': 'Printing',
    'PAUSE': 'Paused',
    'FINISH': 'Finished',
    'FAILED': 'Failed',
}

# A stored report older than this is shown as "last seen …" rather than live, and
# is never shown to customers.
STALE_AFTER = timedelta(minutes=10)

# Job statuses the automation moves between (see templates' status lists).
JOB_QUEUED, JOB_PRINTING, JOB_PRINTED = 'Queued', 'Printing', 'Post-Processing'


class BambuError(Exception):
    """Couldn't get a report from the printer (unreachable, bad access code, …)."""


def topic_report(serial):
    return f'device/{serial}/report'


def topic_request(serial):
    return f'device/{serial}/request'


# --- Parsing ---------------------------------------------------------------------

def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float(value):
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _unpack_temp(value):
    """Newer dual-nozzle printers (H2D/X2D family) pack temperatures as one int:
    current in the low 16 bits, target in the high 16 bits."""
    v = _int(value)
    if v is None or v < 0:
        return None, None
    return float(v & 0xFFFF), float((v >> 16) & 0xFFFF)


def _clean_file_name(name):
    name = os.path.basename(str(name or '').strip().replace('\\', '/'))
    for ext in ('.gcode.3mf', '.3mf', '.gcode'):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    return name[:300] or None


def parse_report(payload):
    """One MQTT report (bytes, str or already-decoded dict) -> a dict of the
    PrinterStatus fields present in it. Bambu sends deltas, so missing keys mean
    "unchanged" and are left out. Anything unparseable gives {}."""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode('utf-8', 'replace')
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    if not isinstance(payload, dict):
        return {}
    p = payload.get('print')
    if not isinstance(p, dict):
        return {}

    out = {}
    if p.get('gcode_state'):
        out['gcode_state'] = str(p['gcode_state']).strip().upper()[:20]
    for src, dest in (('mc_percent', 'percent'), ('mc_remaining_time', 'remaining_minutes'),
                      ('layer_num', 'layer'), ('total_layer_num', 'total_layers')):
        if src in p:
            v = _int(p[src])
            if v is not None:
                out[dest] = max(v, 0)
    if 'percent' in out:
        out['percent'] = min(out['percent'], 100)
    for src, dest in (('nozzle_temper', 'nozzle_temp'), ('nozzle_target_temper', 'nozzle_target'),
                      ('bed_temper', 'bed_temp'), ('bed_target_temper', 'bed_target'),
                      ('chamber_temper', 'chamber_temp')):
        if src in p:
            v = _float(p[src])
            if v is not None:
                out[dest] = v
    name = p.get('subtask_name') or p.get('gcode_file')
    if name:
        cleaned = _clean_file_name(name)
        if cleaned:
            out['file_name'] = cleaned

    # Dual-nozzle printers report temps under print.device instead (best effort).
    device = p.get('device') if isinstance(p.get('device'), dict) else {}
    extruder = device.get('extruder') if isinstance(device.get('extruder'), dict) else {}
    infos = extruder.get('info') if isinstance(extruder.get('info'), list) else []
    if 'nozzle_temp' not in out and infos:
        active = (_int(extruder.get('state')) or 0) >> 4 & 0xF
        info = next((i for i in infos if isinstance(i, dict) and _int(i.get('id')) == active), None)
        info = info or (infos[0] if isinstance(infos[0], dict) else None)
        if info and 'temp' in info:
            cur, target = _unpack_temp(info['temp'])
            if cur is not None:
                out['nozzle_temp'], out['nozzle_target'] = cur, target
    for key, cur_key, tgt_key in (('bed', 'bed_temp', 'bed_target'), ('ctc', 'chamber_temp', None)):
        part = device.get(key) if isinstance(device.get(key), dict) else {}
        info = part.get('info') if isinstance(part.get('info'), dict) else {}
        if cur_key not in out and 'temp' in info:
            cur, target = _unpack_temp(info['temp'])
            if cur is not None:
                out[cur_key] = cur
                if tgt_key:
                    out[tgt_key] = target
    return out


# --- Storing + job automation -----------------------------------------------------

def _audit(action, job, detail):
    db.session.add(AuditLog(username='printer-watch', action=action, target_type='job',
                            target_id=str(job.id), detail=detail[:500]))


def _queue(printer):
    from app.job_schedule import queue_for
    return queue_for(printer.id)


def active_job(printer):
    """The job currently printing on this printer: the first job in its queue
    that's marked Printing, else None."""
    return next((j for j in _queue(printer) if j.status == JOB_PRINTING), None)


def auto_advance_job(printer, new_state):
    """Move the printer's job along when its state changes:
    RUNNING -> the first Queued job becomes Printing (unless one already is);
    FINISH  -> the Printing job becomes Post-Processing.
    Returns [(job, old_status, new_status)]. Caller commits."""
    changes = []
    if new_state == 'RUNNING':
        if active_job(printer) is None:
            job = next((j for j in _queue(printer) if j.status == JOB_QUEUED), None)
            if job:
                changes.append((job, job.status, JOB_PRINTING))
                job.status = JOB_PRINTING
    elif new_state == 'FINISH':
        job = active_job(printer)
        if job:
            changes.append((job, job.status, JOB_PRINTED))
            job.status = JOB_PRINTED
    for job, old, new in changes:
        _audit('job_status_auto', job, f'{old} -> {new} ({printer.name} reported {new_state})')
    return changes


def apply_report(printer, fields, now=None):
    """Merge parsed report fields into the printer's PrinterStatus row and run the
    job automation if the state changed. Returns the job changes. Caller commits."""
    now = now or datetime.utcnow()
    status = printer.live_status
    if status is None:
        status = PrinterStatus(printer=printer)
        db.session.add(status)
    previous = status.gcode_state
    for key, value in fields.items():
        setattr(status, key, value)
    status.updated_at = now
    status.last_attempt_at = now
    status.last_error = None
    new_state = fields.get('gcode_state')
    if new_state and new_state != previous and printer.bambu_auto_status:
        return auto_advance_job(printer, new_state)
    return []


def record_error(printer, message, now=None):
    """Note a failed connection/poll on the printer's status row. Caller commits."""
    status = printer.live_status
    if status is None:
        status = PrinterStatus(printer=printer)
        db.session.add(status)
    status.last_error = str(message)[:300]
    status.last_attempt_at = now or datetime.utcnow()


# --- Display helpers --------------------------------------------------------------

def format_remaining(minutes):
    """45 -> 'about 45 min', 130 -> 'about 2 h', 95 -> 'about 1.5 h'."""
    if minutes is None:
        return ''
    minutes = max(int(minutes), 0)
    if minutes < 60:
        return f'about {max(minutes, 1)} min'
    hours = round(minutes / 30) / 2
    return f'about {hours:g} h'


def _ago(delta):
    seconds = max(int(delta.total_seconds()), 0)
    if seconds < 60:
        return 'just now'
    if seconds < 3600:
        return f'{seconds // 60} min ago'
    if seconds < 86400:
        return f'{seconds // 3600} h ago'
    return f'{seconds // 86400} d ago'


def is_fresh(status, now=None):
    return bool(status and status.updated_at
                and (now or datetime.utcnow()) - status.updated_at <= STALE_AFTER)


def live_summary(printer, now=None):
    """A template/JSON-friendly view of a printer's latest live state, or None when
    live status isn't set up for it."""
    if not printer.bambu_enabled:
        return None
    now = now or datetime.utcnow()
    status = printer.live_status
    state = status.gcode_state if status else None
    fresh = is_fresh(status, now)
    remaining = status.remaining_minutes if status else None
    eta = None
    if fresh and state in ('RUNNING', 'PAUSE') and remaining is not None:
        # Local wall-clock finish time (the queue board uses local time too).
        left = timedelta(minutes=remaining) - (now - status.updated_at)
        eta = datetime.now() + max(left, timedelta(0))
    job = active_job(printer)
    return {
        'printer_id': printer.id,
        'configured': printer.bambu_configured,
        'state': state,
        'label': STATE_LABELS.get(state, state.title() if state else 'No data yet'),
        'fresh': fresh,
        'printing': fresh and state in ('RUNNING', 'PAUSE'),
        'percent': status.percent if status else None,
        'remaining_minutes': remaining,
        'remaining_text': format_remaining(remaining) if remaining else '',
        'eta': eta.strftime('%a %H:%M') if eta else None,
        'layer': status.layer if status else None,
        'total_layers': status.total_layers if status else None,
        'file_name': status.file_name if status else None,
        'nozzle_temp': status.nozzle_temp if status else None,
        'nozzle_target': status.nozzle_target if status else None,
        'bed_temp': status.bed_temp if status else None,
        'bed_target': status.bed_target if status else None,
        'chamber_temp': status.chamber_temp if status else None,
        'updated_at': status.updated_at if status else None,
        'age_text': _ago(now - status.updated_at) if status and status.updated_at else '',
        'last_error': status.last_error if status else None,
        'job': job,
    }


def customer_progress(job, now=None):
    """'Printing — 64%, about 2 h left' for the public tracking page, or None when
    this job isn't the one live-printing on a Bambu printer right now."""
    if not job or job.status != JOB_PRINTING or not job.printer or not job.printer.bambu_enabled:
        return None
    status = job.printer.live_status
    if not is_fresh(status, now) or status.gcode_state not in ('RUNNING', 'PAUSE'):
        return None
    if active_job(job.printer) is not job:
        return None
    word = 'Paused' if status.gcode_state == 'PAUSE' else 'Printing'
    parts = []
    if status.percent is not None:
        parts.append(f'{status.percent}%')
    if status.remaining_minutes and status.gcode_state == 'RUNNING':
        parts.append(f'{format_remaining(status.remaining_minutes)} left')
    return f'{word} — {", ".join(parts)}' if parts else word


# --- MQTT -------------------------------------------------------------------------

def _make_client(printer):
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=f'3dpms-{secrets.token_hex(4)}', protocol=mqtt.MQTTv311)
    client.username_pw_set(MQTT_USER, printer.bambu_access_code)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # Bambu's self-signed LAN certificate
    client.tls_set_context(ctx)
    client.connect_timeout = 5
    return client


def poll_once(printer, timeout=10):
    """Connect, request a full report, return its parsed fields, disconnect.
    Raises BambuError on any failure. Doesn't touch the database."""
    if not printer.bambu_configured:
        raise BambuError('Live status is not fully set up for this printer.')
    serial = printer.bambu_serial
    result, errors, done = {}, [], threading.Event()
    client = _make_client(printer)

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            errors.append(f'printer refused the connection ({reason_code}) — check the access code')
            done.set()
            return
        c.subscribe(topic_report(serial))

    def on_subscribe(c, userdata, mid, reason_codes, properties):
        c.publish(topic_request(serial), PUSHALL)

    def on_message(c, userdata, msg):
        fields = parse_report(msg.payload)
        result.update(fields)
        if 'gcode_state' in fields:  # the full pushall report always has it
            done.set()

    client.on_connect, client.on_subscribe, client.on_message = on_connect, on_subscribe, on_message
    try:
        client.connect(printer.bambu_ip, MQTT_PORT, keepalive=30)
    except (OSError, ValueError) as e:
        raise BambuError(f'could not reach {printer.bambu_ip}:{MQTT_PORT} ({e})') from e
    client.loop_start()
    try:
        done.wait(timeout)
    finally:
        try:
            client.disconnect()
        finally:
            client.loop_stop()
    if errors:
        raise BambuError(errors[0])
    if 'gcode_state' not in result:
        raise BambuError(f'no report from the printer within {timeout}s — check the serial number')
    return result


def refresh_printer(printer, timeout=10):
    """poll_once + store the result (or the error). Returns (ok, message, changes).
    Commits."""
    try:
        fields = poll_once(printer, timeout=timeout)
    except BambuError as e:
        record_error(printer, e)
        db.session.commit()
        return False, str(e), []
    changes = apply_report(printer, fields)
    db.session.commit()
    return True, STATE_LABELS.get(fields.get('gcode_state'), fields.get('gcode_state')), changes


class _Watched:
    """One printer's persistent MQTT connection inside the watcher."""

    def __init__(self, printer):
        self.printer_id = printer.id
        self.config = (printer.bambu_ip, printer.bambu_serial, printer.bambu_access_code)
        self.serial = printer.bambu_serial
        self.pending = {}
        self.error = None
        self.lock = threading.Lock()
        self.client = _make_client(printer)
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = lambda c, *a: c.publish(topic_request(self.serial), PUSHALL)
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect
        self.client.on_connect_fail = lambda c, userdata: self._set_error('could not reach the printer')
        self.client.reconnect_delay_set(5, 120)
        self.client.connect_async(printer.bambu_ip, MQTT_PORT, keepalive=30)
        self.client.loop_start()

    def _set_error(self, message):
        with self.lock:
            self.error = message

    def _on_connect(self, c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self._set_error(f'printer refused the connection ({reason_code}) — check the access code')
            return
        c.subscribe(topic_report(self.serial))

    def _on_disconnect(self, c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self._set_error(f'disconnected ({reason_code})')

    def _on_message(self, c, userdata, msg):
        fields = parse_report(msg.payload)
        if fields:
            with self.lock:
                self.pending.update(fields)
                self.error = None

    def take(self):
        with self.lock:
            pending, error = self.pending, self.error
            self.pending, self.error = {}, None
            return pending, error

    def pushall(self):
        if self.client.is_connected():
            self.client.publish(topic_request(self.serial), PUSHALL)

    def stop(self):
        try:
            self.client.disconnect()
        finally:
            self.client.loop_stop()


def _acquire_lock(path):
    """Exclusive non-blocking file lock; returns the open file (keep it open) or
    None if another watcher already holds it."""
    import fcntl
    handle = open(path, 'w')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def run_watcher(app, flush_seconds=5, reload_seconds=60, pushall_seconds=300,
                stop_event=None, echo=print):
    """The `flask printers-watch` loop. Every flush_seconds it writes buffered
    reports to the database; every reload_seconds it picks up printer setting
    changes; every pushall_seconds it re-requests a full report to stay in sync.
    Returns False if another watcher is already running."""
    os.makedirs(app.instance_path, exist_ok=True)
    lock = _acquire_lock(os.path.join(app.instance_path, 'printers-watch.lock'))
    if lock is None:
        echo('Another printers-watch is already running — exiting.')
        return False
    stop_event = stop_event or threading.Event()
    watched = {}
    last_reload = last_pushall = None
    try:
        while not stop_event.is_set():
            now = datetime.utcnow()
            with app.app_context():
                if last_reload is None or (now - last_reload).total_seconds() >= reload_seconds:
                    last_reload = now
                    printers = {p.id: p for p in Printer.query.filter(Printer.active.is_(True)).all()
                                if p.bambu_configured}
                    for pid in list(watched):
                        p = printers.get(pid)
                        if p is None or watched[pid].config != (p.bambu_ip, p.bambu_serial, p.bambu_access_code):
                            watched.pop(pid).stop()
                            echo(f'Stopped watching printer {pid}.')
                    for pid, p in printers.items():
                        if pid not in watched:
                            watched[pid] = _Watched(p)
                            echo(f'Watching {p.name} at {p.bambu_ip}.')
                if last_pushall is None or (now - last_pushall).total_seconds() >= pushall_seconds:
                    last_pushall = now
                    for w in watched.values():
                        w.pushall()
                for pid, w in watched.items():
                    fields, error = w.take()
                    if not fields and not error:
                        continue
                    printer = db.session.get(Printer, pid)
                    if printer is None:
                        continue
                    try:
                        if fields:
                            for job, old, new in apply_report(printer, fields):
                                echo(f'{job.display_number}: {old} -> {new} ({printer.name})')
                        if error:
                            record_error(printer, error)
                            echo(f'{printer.name}: {error}')
                        db.session.commit()
                    except Exception:  # keep watching other printers / later reports
                        db.session.rollback()
                        log.exception('printers-watch: failed to store report for printer %s', pid)
                db.session.remove()
            stop_event.wait(flush_seconds)
    finally:
        for w in watched.values():
            w.stop()
        lock.close()
    return True
