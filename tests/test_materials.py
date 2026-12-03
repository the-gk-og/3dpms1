"""Material types with colours: conversion of old filaments, price inheritance,
templates, the inventory routes, and the order form's type → colour choice."""
import io
import json
import os
import tempfile

import pytest

from app import create_app, db
from app.materials import group_legacy_filaments, guess_hex, sync_material
from app.models import BusinessSettings, Filament, FilamentSpool, Material, Request, User
from tests.test_estimate import cube_binary_stl


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', hourly_rate=5.0, instant_estimate_enabled=True))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def staff(app):
    c = app.test_client()
    c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    return c


def _spool(f, grams=1000):
    db.session.add(FilamentSpool(filament_id=f.id, initial_weight_g=1000, weight_remaining_g=grams))


# --- conversion of existing filaments --------------------------------------------------

def test_old_filaments_are_grouped_into_material_types(app):
    with app.app_context():
        db.session.add_all([
            Filament(name='PLA Matte Black', material='PLA', brand='Bambu', color='Black', cost_per_kg=25, price_per_kg=60),
            Filament(name='PLA White', material='PLA', brand='Bambu', cost_per_kg=25, price_per_kg=60),
            Filament(name='PLA Gold', material='PLA', brand='Bambu', color='Gold', cost_per_kg=30, price_per_kg=75),
            Filament(name='PETG Clear', material='PETG', brand='Polymaker', color='Clear', cost_per_kg=30, price_per_kg=70),
            Filament(name='Mystery spool', cost_per_kg=10, price_per_kg=20),
        ])
        db.session.commit()
        group_legacy_filaments()
        mats = {m.name: m for m in Material.query.all()}
        assert set(mats) == {'PLA', 'PETG', 'Other'}
        pla = mats['PLA']
        assert pla.brand == 'Bambu' and pla.price_per_kg == 60 and pla.density == 1.24  # template density
        colours = {c.color: c for c in pla.colors}
        assert set(colours) == {'Black', 'White', 'Gold'}  # "White" derived from the name
        assert not colours['Black'].custom_pricing and colours['Gold'].custom_pricing  # Gold kept its own price
        assert colours['Gold'].sell_price_per_kg == 75
        assert colours['Black'].name == 'PLA Matte Black'  # existing names left alone
        assert mats['Other'].is_other and mats['Other'].colors[0].name == 'Mystery spool'
        # Safe to run again
        group_legacy_filaments()
        assert Material.query.count() == 3


def test_material_price_changes_flow_to_colours_without_custom_price(app):
    with app.app_context():
        m = Material(name='PLA', cost_per_kg=20, price_per_kg=50)
        db.session.add(m)
        db.session.flush()
        plain = Filament(name='x', color='Black', material_id=m.id)
        custom = Filament(name='y', color='Silk Gold', material_id=m.id, custom_pricing=True, cost_per_kg=35, price_per_kg=90)
        db.session.add_all([plain, custom])
        db.session.flush()
        m.price_per_kg, m.cost_per_kg = 55, 22
        sync_material(m)
        db.session.commit()
        assert (plain.cost_per_kg, plain.sell_price_per_kg) == (22, 55)
        assert (custom.cost_per_kg, custom.sell_price_per_kg) == (35, 90)
        assert plain.name == 'PLA Black' and plain.material == 'PLA'


def test_guess_hex():
    assert guess_hex('Matte Black') == '#2a2a2e'
    assert guess_hex('Galaxy Blue') == '#3a7bd5'
    assert guess_hex('Unicorn') == '#9a9ba3'


# --- inventory routes ------------------------------------------------------------------

def test_add_material_from_template_with_colours(app, staff):
    r = staff.post('/dash/filament/materials/add', data={
        'template': 'pla-silk', 'name': 'Silk PLA', 'brand': 'Polymaker', 'cost_per_kg': '32',
        'price_per_kg': '80', 'density': '1.24', 'description': 'Glossy', 'colors': 'Gold\nSilver\n\n',
        'active': 'on'})
    assert r.status_code == 302
    with app.app_context():
        m = Material.query.filter_by(name='Silk PLA').one()
        assert m.brand == 'Polymaker' and m.active and [c.color for c in m.colors] == ['Gold', 'Silver']
        assert all(c.sell_price_per_kg == 80 and c.name.startswith('Silk PLA ') for c in m.colors)


def test_add_colour_with_its_own_price_and_spool(app, staff):
    with app.app_context():
        m = Material(name='PETG', cost_per_kg=30, price_per_kg=70)
        db.session.add(m)
        db.session.commit()
        mid = m.id
    staff.post(f'/dash/filament/materials/{mid}/colors/add', data={
        'color': 'Translucent Orange', 'color_hex': '#FF7A1A', 'custom_pricing': 'on',
        'cost_per_kg': '38', 'price_per_kg': '85', 'add_spool': 'on', 'spool_weight': '750'})
    with app.app_context():
        c = Filament.query.filter_by(color='Translucent Orange').one()
        assert c.custom_pricing and c.sell_price_per_kg == 85 and c.color_hex == '#ff7a1a'
        assert c.total_remaining_g == 750 and c.name == 'PETG Translucent Orange'


def test_deleting_a_material_removes_its_colours_and_spools_safely(app, staff):
    from app.models import Client, Quote, QuoteItem
    with app.app_context():
        m = Material(name='ABS')
        keep = Material(name='PLA')
        db.session.add_all([m, keep])
        db.session.flush()
        red = Filament(name='ABS Red', color='Red', material_id=m.id)
        other = Filament(name='PLA Black', color='Black', material_id=keep.id)
        db.session.add_all([red, other])
        db.session.flush()
        _spool(red)
        q = Quote(quote_number='Q-1')
        db.session.add(q)
        db.session.flush()
        db.session.add(QuoteItem(quote_id=q.id, description='Bracket', filament_id=red.id, weight_g=50, unit_price=12.5))
        BusinessSettings.query.first().estimate_support_filament_id = red.id
        db.session.commit()
        mid, rid, oid = m.id, red.id, other.id
    r = staff.post(f'/dash/filament/materials/{mid}/delete', follow_redirects=True)
    assert b'ABS (1 colour) deleted' in r.data
    with app.app_context():
        assert Material.query.get(mid) is None and Filament.query.get(rid) is None
        assert FilamentSpool.query.filter_by(filament_id=rid).count() == 0
        item = QuoteItem.query.one()
        assert item.filament_id is None and item.unit_price == 12.5 and item.description == 'Bracket'
        assert BusinessSettings.query.first().estimate_support_filament_id is None
        assert Filament.query.get(oid) is not None  # other materials untouched


def test_delete_buttons_on_desktop_and_phone(app, staff):
    with app.app_context():
        m = Material(name='ABS')
        db.session.add(m)
        db.session.flush()
        db.session.add(Filament(name='ABS Red', color='Red', material_id=m.id))
        db.session.commit()
        mid = m.id
    desk = staff.get('/dash/filament/').get_data(as_text=True)
    assert f'/dash/filament/materials/{mid}/delete' in desk and 'and its 1 colour' in desk
    phone = staff.get('/dash/filament/?mobile=1').get_data(as_text=True)
    assert f'/dash/filament/materials/{mid}/delete' in phone and 'Delete colour' in phone


def test_inventory_page_lists_materials_and_colours(app, staff):
    with app.app_context():
        m = Material(name='PLA Matte', brand='Bambu', price_per_kg=60)
        db.session.add(m)
        db.session.flush()
        db.session.add(Filament(name='PLA Matte Black', color='Black', material_id=m.id, color_hex='#111111'))
        db.session.commit()
    html = staff.get('/dash/filament/').get_data(as_text=True)
    assert 'PLA Matte' in html and 'Black' in html and '#111111' in html and 'Start from a template' in html


# --- order form ------------------------------------------------------------------------

def _shop(app):
    with app.app_context():
        pla = Material(name='PLA', brand='Bambu', price_per_kg=40, density=1.24, description='All-rounder')
        petg = Material(name='PETG', price_per_kg=60, density=1.27)
        empty = Material(name='ASA', price_per_kg=50)
        db.session.add_all([pla, petg, empty])
        db.session.flush()
        black = Filament(name='PLA Black', color='Black', material='PLA', material_id=pla.id, price_per_kg=40)
        gold = Filament(name='PLA Gold', color='Gold', material='PLA', material_id=pla.id, price_per_kg=75, custom_pricing=True)
        clear = Filament(name='PETG Clear', color='Clear', material='PETG', material_id=petg.id, price_per_kg=60)
        out = Filament(name='ASA Grey', color='Grey', material='ASA', material_id=empty.id, price_per_kg=50)
        db.session.add_all([black, gold, clear, out])
        db.session.flush()
        for f in (black, gold, clear):
            _spool(f)
        db.session.commit()
        return {'pla': pla.id, 'petg': petg.id, 'asa': empty.id, 'black': black.id, 'gold': gold.id, 'clear': clear.id}


def test_order_form_offers_material_then_colour(app):
    ids = _shop(app)
    html = app.test_client().get('/order').get_data(as_text=True)
    assert 'name="material_type" value="%d"' % ids['pla'] in html
    assert 'name="material_color" value="%d"' % ids['gold'] in html
    assert 'value="other"' in html and 'Other / special request' in html
    # ASA has no stock → offered but disabled
    assert 'name="material_type" value="%d" disabled' % ids['asa'] in html


def _order(client, **extra):
    data = {'name': 'Ava', 'phone': '0400', 'email': 'ava@example.test', 'model_source': 'has_model',
            'model_files': [(io.BytesIO(cube_binary_stl()), 'cube.stl')]}
    data.update(extra)
    r = client.post('/order', data=data, content_type='multipart/form-data')
    assert r.status_code == 200
    with client.application.app_context():
        return json.loads(Request.query.order_by(Request.id.desc()).first().order_details)


def test_chosen_colour_is_saved_and_used_for_unassigned_parts(app):
    ids = _shop(app)
    details = _order(app.test_client(), material_type=str(ids['pla']), material_color=str(ids['gold']))
    assert details['materials'] == ['PLA (Bambu) · Gold']
    assert details['material_id'] == ids['pla'] and details['color_id'] == ids['gold']
    assert [l['filament'] for l in details['estimate']['lines']] == ['PLA Gold']  # main choice used for the part


def test_any_colour_prices_with_first_in_stock_colour(app):
    ids = _shop(app)
    details = _order(app.test_client(), material_type=str(ids['petg']), material_color='')
    assert details['materials'] == ['PETG · any colour']
    assert details['estimate']['lines'][0]['filament'] == 'PETG Clear'


def test_part_pick_overrides_main_choice(app):
    ids = _shop(app)
    details = _order(app.test_client(), material_type=str(ids['pla']), material_color=str(ids['gold']),
                     part_material_0_0=str(ids['clear']))
    assert details['estimate']['lines'][0]['filament'] == 'PETG Clear'


def test_other_material_request(app):
    _shop(app)
    details = _order(app.test_client(), material_type='other', other_material='Glow-in-the-dark PLA')
    assert details['other_material'] == 'Glow-in-the-dark PLA' and details['materials'] == []
    # Other material text is ignored unless "Other" was chosen
    details = _order(app.test_client(), material_type='', other_material='ignored')
    assert details['other_material'] == ''


def test_about_page_groups_colours_by_material(app):
    _shop(app)
    html = app.test_client().get('/about').get_data(as_text=True)
    assert 'about-material-type' in html and 'Gold' in html and 'All-rounder' in html
    assert 'ASA' not in html  # nothing in stock


def test_clean_hex_accepts_common_formats():
    from app.materials import clean_hex
    assert clean_hex('#C9A227') == '#c9a227'
    assert clean_hex('c9a227') == '#c9a227'
    assert clean_hex('#abc') == '#aabbcc'
    assert clean_hex('nope') is None and clean_hex('') is None and clean_hex('#12345') is None


def test_colour_edit_saves_hex_typed_without_hash(app, staff):
    with app.app_context():
        m = Material(name='PLA')
        db.session.add(m)
        db.session.flush()
        c = Filament(name='PLA Gold', color='Gold', material_id=m.id)
        db.session.add(c)
        db.session.commit()
        cid, mid = c.id, m.id
    staff.post(f'/dash/filament/{cid}/edit', data={'color_form': '1', 'color': 'Gold', 'color_hex': 'D4AF37',
                                                  'material_id': str(mid)})
    with app.app_context():
        assert Filament.query.get(cid).color_hex == '#d4af37'


def test_inventory_has_swatch_tools(app, staff):
    with app.app_context():
        m = Material(name='PLA')
        db.session.add(m)
        db.session.commit()
    html = staff.get('/dash/filament/').get_data(as_text=True)
    assert 'data-swatch-field' in html and 'swatch-eyedropper' in html and 'swatch-hex' in html
    assert 'data-hex="#1f1f22"' in html  # quick-pick presets
