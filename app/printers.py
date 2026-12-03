"""Printers and the print queue board (/dash/printers)."""
from datetime import date

from flask import Blueprint, request, redirect, url_for, flash, jsonify
from flask_login import login_required

from app import db
from app.models import Job, Printer
from app.helpers import log_audit, render_template
from app.job_schedule import (
    assign_to_printer, due_badge, job_print_hours, move_in_queue, queue_board,
)

printers_bp = Blueprint('printers', __name__, url_prefix='/dash/printers')


@printers_bp.app_template_global('due_badge')
def _due_badge_global(job):
    return due_badge(job, date.today())


@printers_bp.app_template_global('job_print_hours')
def _job_print_hours_global(job):
    return job_print_hours(job)


@printers_bp.app_template_global('active_printers')
def _active_printers_global():
    return Printer.query.filter(Printer.active.is_(True)).order_by(Printer.name).all()


@printers_bp.route('/')
@login_required
def index():
    columns = queue_board()
    inactive = Printer.query.filter(Printer.active.is_(False)).order_by(Printer.name).all()
    return render_template('printers.html', columns=columns, inactive_printers=inactive)


@printers_bp.route('/add', methods=['POST'])
@login_required
def add_printer():
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Enter a printer name.')
        return redirect(url_for('printers.index'))
    printer = Printer(
        name=name,
        model=(request.form.get('model') or '').strip(),
        notes=(request.form.get('notes') or '').strip(),
        active=True,
    )
    db.session.add(printer)
    db.session.commit()
    log_audit('printer_added', target_type='printer', target_id=printer.id, detail=printer.name)
    flash(f'Printer "{printer.name}" added.')
    return redirect(url_for('printers.index'))


@printers_bp.route('/<int:printer_id>/edit', methods=['POST'])
@login_required
def edit_printer(printer_id):
    printer = Printer.query.get_or_404(printer_id)
    name = (request.form.get('name') or '').strip()
    if name:
        printer.name = name
    printer.model = (request.form.get('model') or '').strip()
    printer.notes = (request.form.get('notes') or '').strip()
    if request.form.get('bambu_form'):
        error = _save_bambu_settings(printer, request.form)
        if error:
            db.session.rollback()
            flash(error)
            return redirect(url_for('printers.index'))
    db.session.commit()
    log_audit('printer_updated', target_type='printer', target_id=printer.id, detail=printer.name)
    flash('Printer updated.')
    return redirect(url_for('printers.index'))


@printers_bp.route('/<int:printer_id>/deactivate', methods=['POST'])
@login_required
def deactivate_printer(printer_id):
    """Take a printer off the board. Its open jobs move to Unassigned so they
    don't disappear from the queue."""
    printer = Printer.query.get_or_404(printer_id)
    moved = 0
    for job in Job.query.filter(Job.printer_id == printer.id).all():
        if job.status not in ('Complete', 'Cancelled') and not job.archived:
            assign_to_printer(job, None)
            moved += 1
    printer.active = False
    db.session.commit()
    log_audit('printer_deactivated', target_type='printer', target_id=printer.id,
              detail=f'{printer.name} ({moved} job(s) moved to Unassigned)')
    msg = f'"{printer.name}" deactivated.'
    if moved:
        msg += f' {moved} queued job{"s" if moved != 1 else ""} moved to Unassigned.'
    flash(msg)
    return redirect(url_for('printers.index'))


@printers_bp.route('/<int:printer_id>/activate', methods=['POST'])
@login_required
def activate_printer(printer_id):
    printer = Printer.query.get_or_404(printer_id)
    printer.active = True
    db.session.commit()
    log_audit('printer_activated', target_type='printer', target_id=printer.id, detail=printer.name)
    flash(f'"{printer.name}" is back on the board.')
    return redirect(url_for('printers.index'))


@printers_bp.route('/jobs/<int:job_id>/assign', methods=['POST'])
@login_required
def assign_job(job_id):
    job = Job.query.get_or_404(job_id)
    printer_id = request.form.get('printer_id', type=int)
    printer = Printer.query.get(printer_id) if printer_id else None
    if printer_id and (printer is None or not printer.active):
        flash('That printer is not available.')
        return redirect(url_for('printers.index'))
    if assign_to_printer(job, printer.id if printer else None):
        db.session.commit()
        log_audit('job_assigned_printer', target_type='job', target_id=job.id,
                  detail=printer.name if printer else 'Unassigned')
        flash(f'{job.display_number} → {printer.name if printer else "Unassigned"}.')
    return redirect(url_for('printers.index') + f'#job-{job.id}')


@printers_bp.route('/jobs/<int:job_id>/move', methods=['POST'])
@login_required
def move_job(job_id):
    job = Job.query.get_or_404(job_id)
    direction = request.form.get('direction')
    if direction in ('up', 'down') and move_in_queue(job, direction):
        db.session.commit()
    return redirect(url_for('printers.index') + f'#job-{job.id}')


# --- Bambu Lab live status (see app/bambu.py) -------------------------------------

def _save_bambu_settings(printer, form):
    """Apply the live-status fields from the printer edit form. A blank access code
    keeps the saved one (it's never sent back to the browser). Returns an error
    message, or None."""
    import ipaddress
    import re
    ip = (form.get('bambu_ip') or '').strip()
    serial = (form.get('bambu_serial') or '').strip().upper()
    code = (form.get('bambu_access_code') or '').strip()
    if ip:
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            if not re.fullmatch(r'[A-Za-z0-9.-]{1,64}', ip):
                return 'Enter the printer\'s IP address, e.g. 192.168.1.50.'
    if serial and not re.fullmatch(r'[A-Z0-9]{6,32}', serial):
        return 'The serial number should be letters and numbers only (Settings > Device on the printer).'
    if code and not re.fullmatch(r'[A-Za-z0-9]{4,32}', code):
        return 'The LAN access code should be letters and numbers only (Settings > Network on the printer).'
    printer.bambu_ip = ip or None
    printer.bambu_serial = serial or None
    if form.get('bambu_clear_code'):
        printer.bambu_access_code = None
    elif code:
        printer.bambu_access_code = code
    printer.bambu_enabled = bool(form.get('bambu_enabled'))
    printer.bambu_auto_status = bool(form.get('bambu_auto_status'))
    if printer.bambu_enabled and not printer.bambu_configured:
        missing = [label for label, value in (('IP address', printer.bambu_ip),
                                              ('serial number', printer.bambu_serial),
                                              ('access code', printer.bambu_access_code)) if not value]
        flash(f'Live status is on but still needs the {", ".join(missing)}.')
    return None


@printers_bp.app_template_global('printer_live')
def _printer_live_global(printer):
    from app.bambu import live_summary
    return live_summary(printer)


@printers_bp.route('/live')
@login_required
def live_json():
    """Latest live state for every active printer with live status on — polled by
    the Printers page to refresh its live cards."""
    from flask import render_template as flask_render_template
    from app.bambu import live_summary
    out = []
    for printer in Printer.query.filter(Printer.active.is_(True), Printer.bambu_enabled.is_(True)).order_by(Printer.name):
        live = live_summary(printer)
        out.append({
            'id': printer.id,
            'name': printer.name,
            'state': live['state'],
            'label': live['label'],
            'fresh': live['fresh'],
            'percent': live['percent'],
            'remaining_minutes': live['remaining_minutes'],
            'eta': live['eta'],
            'layer': live['layer'],
            'total_layers': live['total_layers'],
            'file_name': live['file_name'],
            'nozzle_temp': live['nozzle_temp'],
            'bed_temp': live['bed_temp'],
            'chamber_temp': live['chamber_temp'],
            'updated_at': live['updated_at'].isoformat() + 'Z' if live['updated_at'] else None,
            'last_error': live['last_error'],
            'job': live['job'].display_number if live['job'] else None,
            'html': flask_render_template('_printer_live.html', printer=printer, live=live),
        })
    return jsonify({'printers': out})


@printers_bp.route('/<int:printer_id>/live/refresh', methods=['POST'])
@login_required
def refresh_live(printer_id):
    """Poll the printer once right now (a few seconds) — works without the
    background `flask printers-watch` process."""
    from app.bambu import refresh_printer
    printer = Printer.query.get_or_404(printer_id)
    if not printer.bambu_configured:
        flash('Turn on live status and enter the IP address, serial number and access code first.')
        return redirect(url_for('printers.index'))
    ok, message, changes = refresh_printer(printer)
    if ok:
        flash(f'{printer.name}: {message}.')
        for job, old, new in changes:
            flash(f'{job.display_number} moved from {old} to {new}.')
    else:
        flash(f'Couldn\'t get live status from {printer.name}: {message}')
    return redirect(url_for('printers.index'))
