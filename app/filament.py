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
    )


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
