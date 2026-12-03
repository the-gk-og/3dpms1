from flask import Blueprint, request, redirect, url_for, flash
from flask_login import login_required

from app import db
from app.models import Filament, FilamentSpool, Material
from app.materials import (
    MATERIAL_TEMPLATES, clean_hex, group_legacy_filaments, guess_hex, sync_color, sync_material,
)
from app.helpers import log_audit, render_template, get_business_settings

filament_bp = Blueprint('filament', __name__, url_prefix='/dash/filament')


@filament_bp.route('/')
@login_required
def index():
    group_legacy_filaments()  # pick up any filament added without a material type (e.g. imports)
    materials = Material.query.order_by(Material.is_other, Material.sort_order, Material.name).all()
    filaments = Filament.query.order_by(Filament.name).all()
    total_spools = sum(f.total_spools for f in filaments)
    total_weight = sum(f.total_weight_g for f in filaments)
    threshold = get_business_settings().low_stock_threshold_g
    threshold = threshold if threshold is not None else 200
    return render_template(
        'filament.html',
        filaments=filaments,
        total_spools=total_spools,
        total_weight=total_weight,
        low_stock_threshold=threshold,
        low_stock_count=sum(1 for f in filaments if f.total_remaining_g <= threshold),
        materials=materials,
        templates=MATERIAL_TEMPLATES,
        empty_spool_weight_g=_default_tare(),
    )


def _default_tare():
    from app.spool_log import default_tare_g
    return default_tare_g(get_business_settings())


def _money(name, default=0.0):
    try:
        return max(0.0, float(request.form.get(name, default) or 0))
    except ValueError:
        return default


def _density():
    try:
        v = float(request.form.get('density') or 0)
        return v if 0.3 < v < 5 else None
    except ValueError:
        return None


def _add_spool_from_form(color, prefix=''):
    weight = _money(prefix + 'spool_weight', 1000) or 1000
    db.session.add(FilamentSpool(
        filament_id=color.id, initial_weight_g=weight, weight_remaining_g=weight,
        purchase_cost=_money(prefix + 'spool_cost'), location=request.form.get(prefix + 'spool_location', ''),
    ))


@filament_bp.route('/materials/add', methods=['POST'])
@login_required
def add_material():
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Give the material a name.')
        return redirect(url_for('filament.index'))
    m = Material(
        name=name[:100], brand=(request.form.get('brand') or '').strip()[:100] or None,
        density=_density(), cost_per_kg=_money('cost_per_kg'), price_per_kg=_money('price_per_kg'),
        description=(request.form.get('description') or '').strip()[:300] or None,
        notes=request.form.get('notes', ''), is_other=request.form.get('template') == 'other',
        active=request.form.get('active', 'on') == 'on',
    )
    db.session.add(m)
    db.session.flush()
    # Colours can be added in the same step — one per line
    added = 0
    for line in (request.form.get('colors') or '').splitlines():
        color_name = line.strip()[:50]
        if not color_name:
            continue
        c = Filament(name=color_name, color=color_name, material_id=m.id, color_hex=guess_hex(color_name))
        db.session.add(c)
        db.session.flush()
        sync_color(c)
        added += 1
    db.session.commit()
    log_audit('material_added', target_type='material', target_id=m.id, detail=m.display_name)
    flash(f'{m.display_name} added' + (f' with {added} colour{"s" if added != 1 else ""}' if added else ' — now add its colours'))
    return redirect(url_for('filament.index') + f'#material-{m.id}')


@filament_bp.route('/materials/<int:material_id>/edit', methods=['POST'])
@login_required
def edit_material(material_id):
    m = Material.query.get_or_404(material_id)
    m.name = (request.form.get('name') or m.name).strip()[:100]
    m.brand = (request.form.get('brand') or '').strip()[:100] or None
    m.density = _density()
    m.cost_per_kg = _money('cost_per_kg')
    m.price_per_kg = _money('price_per_kg')
    m.description = (request.form.get('description') or '').strip()[:300] or None
    m.notes = request.form.get('notes', '')
    m.active = request.form.get('active') == 'on'
    sync_material(m)
    db.session.commit()
    flash(f'{m.display_name} updated — colours using its prices were updated too')
    return redirect(url_for('filament.index') + f'#material-{m.id}')


@filament_bp.route('/materials/<int:material_id>/delete', methods=['POST'])
@login_required
def delete_material(material_id):
    """Delete a material type together with its colours and their spools."""
    m = Material.query.get_or_404(material_id)
    name = m.display_name
    colours = list(m.colors)
    for c in colours:
        _remove_colour(c)
    db.session.delete(m)
    db.session.commit()
    detail = f'{name} ({len(colours)} colour{"s" if len(colours) != 1 else ""})'
    log_audit('material_deleted', target_type='material', target_id=material_id, detail=detail)
    flash(f'{detail} deleted')
    return redirect(url_for('filament.index'))


def _remove_colour(colour):
    """Delete one colour (its spools go with it). Quote/invoice lines that used it
    keep their saved prices and descriptions but no longer point at it, and the
    clean-supports setting is cleared if it was this colour."""
    from app.models import BusinessSettings, InvoiceItem, QuoteItem
    QuoteItem.query.filter_by(filament_id=colour.id).update({'filament_id': None}, synchronize_session=False)
    InvoiceItem.query.filter_by(filament_id=colour.id).update({'filament_id': None}, synchronize_session=False)
    BusinessSettings.query.filter_by(estimate_support_filament_id=colour.id).update(
        {'estimate_support_filament_id': None}, synchronize_session=False)
    db.session.delete(colour)


@filament_bp.route('/materials/<int:material_id>/colors/add', methods=['POST'])
@login_required
def add_color(material_id):
    m = Material.query.get_or_404(material_id)
    color_name = (request.form.get('color') or '').strip()[:50]
    if not color_name:
        flash('Give the colour a name.')
        return redirect(url_for('filament.index') + f'#material-{m.id}')
    c = Filament(name=color_name, color=color_name, material_id=m.id,
                 color_hex=clean_hex(request.form.get('color_hex')) or guess_hex(color_name),
                 custom_pricing=request.form.get('custom_pricing') == 'on', notes=request.form.get('notes', ''))
    if c.custom_pricing:
        c.cost_per_kg = _money('cost_per_kg')
        c.price_per_kg = _money('price_per_kg')
    db.session.add(c)
    db.session.flush()
    sync_color(c)
    if request.form.get('add_spool') == 'on':
        _add_spool_from_form(c)
    db.session.commit()
    flash(f'{c.name} added')
    return redirect(url_for('filament.index') + f'#material-{m.id}')


@filament_bp.route('/restock')
@login_required
def restock():
    from app.restock import restock_list
    threshold = get_business_settings().low_stock_threshold_g
    threshold = threshold if threshold is not None else 200
    lines, grand_total = restock_list(threshold)
    return render_template('filament_restock.html', lines=lines, grand_total=grand_total,
                           low_stock_threshold=threshold)


@filament_bp.route('/add', methods=['POST'])
@login_required
def add_filament():
    filament = Filament(
        name=request.form['name'],
        brand=request.form.get('brand', ''),
        material=request.form.get('material', ''),
        color=request.form.get('color', ''),
        cost_per_kg=float(request.form.get('cost_per_kg', 0) or 0),
        price_per_kg=float(request.form.get('price_per_kg', 0) or 0),
        notes=request.form.get('notes', ''),
    )
    db.session.add(filament)
    db.session.commit()

    if request.form.get('add_spool') == 'on':
        weight = float(request.form.get('spool_weight', 1000) or 1000)
        spool = FilamentSpool(
            filament_id=filament.id,
            initial_weight_g=weight,
            weight_remaining_g=weight,
            purchase_cost=float(request.form.get('spool_cost', 0) or 0),
            location=request.form.get('spool_location', ''),
        )
        db.session.add(spool)
        db.session.commit()

    group_legacy_filaments()
    flash('Filament added successfully')
    return redirect(url_for('filament.index'))


@filament_bp.route('/<int:filament_id>/edit', methods=['POST'])
@login_required
def edit_filament(filament_id):
    filament = Filament.query.get_or_404(filament_id)
    if request.form.get('color_form'):
        # Colour of a material type
        filament.color = (request.form.get('color') or filament.color or '').strip()[:50]
        filament.color_hex = clean_hex(request.form.get('color_hex')) or filament.color_hex
        new_material = request.form.get('material_id', type=int)
        if new_material and Material.query.get(new_material):
            filament.material_id = new_material
        filament.custom_pricing = request.form.get('custom_pricing') == 'on'
        if filament.custom_pricing:
            filament.cost_per_kg = _money('cost_per_kg')
            filament.price_per_kg = _money('price_per_kg')
            filament.charge_per_gram = 0.0
        filament.notes = request.form.get('notes', '')
        db.session.flush()
        db.session.refresh(filament)
        sync_color(filament)
    else:
        filament.name = request.form['name']
        filament.brand = request.form.get('brand', '')
        filament.material = request.form.get('material', '')
        filament.color = request.form.get('color', '')
        filament.cost_per_kg = float(request.form.get('cost_per_kg', 0) or 0)
        filament.price_per_kg = float(request.form.get('price_per_kg', 0) or 0)
        filament.notes = request.form.get('notes', '')
    db.session.commit()
    flash(f'{filament.name} updated')
    anchor = f'#material-{filament.material_id}' if filament.material_id else ''
    return redirect(url_for('filament.index') + anchor)


@filament_bp.route('/<int:filament_id>/delete', methods=['POST'])
@login_required
def delete_filament(filament_id):
    filament = Filament.query.get_or_404(filament_id)
    filament_name = filament.name
    material_id = filament.material_id
    _remove_colour(filament)
    db.session.commit()
    log_audit('filament_deleted', target_type='filament', target_id=filament_id, detail=filament_name)
    flash(f'{filament_name} deleted')
    return redirect(url_for('filament.index') + (f'#material-{material_id}' if material_id else ''))


@filament_bp.route('/<int:filament_id>/spool/add', methods=['POST'])
@login_required
def add_spool(filament_id):
    filament = Filament.query.get_or_404(filament_id)
    weight = float(request.form.get('weight_g', 1000) or 1000)
    spool = FilamentSpool(
        filament_id=filament.id,
        initial_weight_g=weight,
        weight_remaining_g=weight,
        purchase_cost=float(request.form.get('purchase_cost', 0) or 0),
        location=request.form.get('location', ''),
        notes=request.form.get('notes', ''),
    )
    db.session.add(spool)
    db.session.commit()
    flash(f'Spool added to {filament.name}')
    return redirect(url_for('filament.index'))


@filament_bp.route('/spool/<int:spool_id>/edit', methods=['POST'])
@login_required
def edit_spool(spool_id):
    spool = FilamentSpool.query.get_or_404(spool_id)
    spool.weight_remaining_g = float(request.form.get('weight_remaining_g', spool.weight_remaining_g) or 0)
    spool.initial_weight_g = float(request.form.get('initial_weight_g', spool.initial_weight_g) or spool.initial_weight_g)
    spool.purchase_cost = float(request.form.get('purchase_cost', 0) or 0)
    spool.location = request.form.get('location', '')
    spool.notes = request.form.get('notes', '')
    db.session.commit()
    flash('Spool updated')
    return redirect(url_for('filament.index'))


@filament_bp.route('/spool/<int:spool_id>/delete', methods=['POST'])
@login_required
def delete_spool(spool_id):
    spool = FilamentSpool.query.get_or_404(spool_id)
    db.session.delete(spool)
    db.session.commit()
    log_audit('spool_deleted', target_type='filament_spool', target_id=spool_id)
    flash('Spool removed')
    return redirect(url_for('filament.index'))


# ---------------------------------------------------------------------------
# Spool QR labels + quick log (app/spool_log.py)
# ---------------------------------------------------------------------------

def _spool_qr_svg(spool):
    import io
    import qrcode
    import qrcode.image.svg
    url = url_for('filament.spool_log', spool_id=spool.id, _external=True)
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode('utf-8')


def _inline_svg(svg):
    """Drop the XML declaration so the SVG can sit inside an HTML page."""
    return svg.split('?>', 1)[1].lstrip() if svg.startswith('<?xml') else svg


def _open_jobs():
    from app.models import Job
    return (Job.query.filter(Job.archived.isnot(True))
            .order_by(Job.created_at.desc()).limit(40).all())


def _float_field(name):
    try:
        v = float(request.form.get(name) or '')
    except ValueError:
        return None
    return v if v == v and abs(v) != float('inf') else None


@filament_bp.route('/spool/<int:spool_id>/qr.svg')
@login_required
def spool_qr(spool_id):
    from flask import Response
    spool = FilamentSpool.query.get_or_404(spool_id)
    return Response(_spool_qr_svg(spool), mimetype='image/svg+xml')


@filament_bp.route('/spool/<int:spool_id>/label')
@login_required
def spool_label(spool_id):
    spool = FilamentSpool.query.get_or_404(spool_id)
    return render_template('spool_labels.html', labels=[(spool, _inline_svg(_spool_qr_svg(spool)))], sheet=False)


@filament_bp.route('/labels')
@login_required
def spool_labels():
    """A4 sheet of labels: ?spool=<id> (repeatable), ?filament=<colour id>, or every
    spool that still has filament on it."""
    ids = request.args.getlist('spool', type=int)
    colour = request.args.get('filament', type=int)
    query = FilamentSpool.query
    if ids:
        query = query.filter(FilamentSpool.id.in_(ids))
    elif colour:
        query = query.filter_by(filament_id=colour)
    else:
        query = query.filter(FilamentSpool.weight_remaining_g > 0)
    spools = query.order_by(FilamentSpool.filament_id, FilamentSpool.id).all()
    return render_template('spool_labels.html', labels=[(s, _inline_svg(_spool_qr_svg(s))) for s in spools], sheet=True)


@filament_bp.route('/spool/<int:spool_id>/log')
@login_required
def spool_log(spool_id):
    from app.spool_log import default_tare_g, spool_tare_g
    spool = FilamentSpool.query.get_or_404(spool_id)
    settings = get_business_settings()
    return render_template('spool_log.html', spool=spool, f=spool.filament,
                           tare_g=spool_tare_g(spool, settings), default_tare_g=default_tare_g(settings),
                           jobs=_open_jobs(), history=spool.usage_log[:15])


@filament_bp.route('/spool/<int:spool_id>/log/use', methods=['POST'])
@login_required
def spool_log_use(spool_id):
    from app.models import Job
    from app.spool_log import log_usage
    spool = FilamentSpool.query.get_or_404(spool_id)
    grams = _float_field('grams')
    if not grams or grams <= 0:
        flash('Enter how many grams were used.')
        return redirect(url_for('filament.spool_log', spool_id=spool.id))
    job = Job.query.get(request.form.get('job_id', type=int) or 0)
    log_usage(spool, grams, job=job, note=request.form.get('note'))
    db.session.commit()
    flash(f'Logged {grams:g}g used — {spool.weight_remaining_g:g}g left')
    return redirect(url_for('filament.spool_log', spool_id=spool.id))


@filament_bp.route('/spool/<int:spool_id>/log/weigh', methods=['POST'])
@login_required
def spool_log_weigh(spool_id):
    from app.spool_log import set_remaining_from_weight, spool_tare_g
    spool = FilamentSpool.query.get_or_404(spool_id)
    gross = _float_field('gross_g')
    if gross is None or gross < 0:
        flash('Enter the scale reading in grams.')
        return redirect(url_for('filament.spool_log', spool_id=spool.id))
    tare = _float_field('tare_g')
    if tare is not None and tare >= 0 and request.form.get('save_tare') == 'on':
        spool.tare_weight_g = tare
    if tare is None or tare < 0:
        tare = spool_tare_g(spool, get_business_settings())
    set_remaining_from_weight(spool, gross, tare)
    db.session.commit()
    flash(f'Remaining set to {spool.weight_remaining_g:g}g')
    return redirect(url_for('filament.spool_log', spool_id=spool.id))


@filament_bp.route('/spool/<int:spool_id>/log/empty', methods=['POST'])
@login_required
def spool_log_empty(spool_id):
    from app.spool_log import mark_empty
    spool = FilamentSpool.query.get_or_404(spool_id)
    mark_empty(spool)
    db.session.commit()
    flash('Spool marked empty')
    return redirect(url_for('filament.spool_log', spool_id=spool.id))


@filament_bp.route('/empty-spool-weight', methods=['POST'])
@login_required
def set_empty_spool_weight():
    v = _float_field('empty_spool_weight_g')
    if v is None or v < 0 or v > 5000:
        flash('Enter the empty spool weight in grams.')
    else:
        get_business_settings().empty_spool_weight_g = v
        db.session.commit()
        flash(f'Empty spool weight set to {v:g}g')
    return redirect(request.form.get('next') if (request.form.get('next') or '').startswith('/dash/')
                    else url_for('filament.index'))


# ---------------------------------------------------------------------------
# Failed prints (app/failures.py)
# ---------------------------------------------------------------------------

@filament_bp.route('/failures')
@login_required
def failures():
    from app.failures import REASONS
    from app.models import FailedPrint, Printer
    entries = FailedPrint.query.order_by(FailedPrint.failed_at.desc(), FailedPrint.id.desc()).limit(100).all()
    colours = Filament.query.order_by(Filament.name).all()
    return render_template(
        'failed_prints.html', entries=entries, reasons=REASONS, jobs=_open_jobs(),
        printers=Printer.query.filter(Printer.active.isnot(False)).order_by(Printer.name).all(),
        colours=colours, preset_job=request.args.get('job', type=int),
        preset_spool=request.args.get('spool', type=int),
        total_cost=sum(e.waste_cost or 0 for e in entries), total_grams=sum(e.grams_wasted or 0 for e in entries),
    )


@filament_bp.route('/failures/add', methods=['POST'])
@login_required
def add_failure():
    from datetime import datetime
    from app.failures import log_failed_print
    from app.models import Job, Printer
    job = Job.query.get(request.form.get('job_id', type=int) or 0)
    printer = Printer.query.get(request.form.get('printer_id', type=int) or 0)
    # The colour picker sends "spool:<id>" or "filament:<id>"
    spool = filament = None
    kind, _, ident = (request.form.get('source') or '').partition(':')
    if kind == 'spool' and ident.isdigit():
        spool = FilamentSpool.query.get(int(ident))
    elif kind == 'filament' and ident.isdigit():
        filament = Filament.query.get(int(ident))
    grams = max(0.0, _float_field('grams') or 0.0)
    hours, minutes = max(0.0, _float_field('hours') or 0.0), max(0.0, _float_field('minutes') or 0.0)
    failed_at = None
    if request.form.get('failed_on'):
        try:
            failed_at = datetime.strptime(request.form['failed_on'], '%Y-%m-%d').replace(
                hour=datetime.utcnow().hour, minute=datetime.utcnow().minute)
        except ValueError:
            failed_at = None
    fp, shortfall = log_failed_print(
        grams=grams, reason=request.form.get('reason'), notes=request.form.get('notes'),
        minutes_lost=round(hours * 60 + minutes), job=job, printer=printer,
        filament=filament, spool=spool, failed_at=failed_at,
    )
    db.session.commit()
    log_audit('failed_print_logged', target_type='failed_print', target_id=fp.id,
              detail=f'{fp.reason_label}, {fp.grams_wasted:g}g')
    msg = f'Failed print logged — {fp.grams_wasted:g}g wasted (${fp.waste_cost:.2f})'
    if shortfall > 0:
        msg += f'. The spools were {shortfall:g}g short.'
    elif grams > 0 and fp.filament_id is None:
        msg += '. No colour picked, so nothing was taken off the spools.'
    flash(msg)
    nxt = request.form.get('next') or ''
    return redirect(nxt if nxt.startswith('/dash/') else url_for('filament.failures'))


@filament_bp.route('/failures/<int:failure_id>/delete', methods=['POST'])
@login_required
def delete_failure(failure_id):
    from app.failures import delete_failed_print
    from app.models import FailedPrint
    fp = FailedPrint.query.get_or_404(failure_id)
    restored = delete_failed_print(fp)
    db.session.commit()
    log_audit('failed_print_deleted', target_type='failed_print', target_id=failure_id)
    flash(f'Failed print removed' + (f' — {restored:g}g put back on the spools' if restored else ''))
    nxt = request.form.get('next') or ''
    return redirect(nxt if nxt.startswith('/dash/') else url_for('filament.failures'))
