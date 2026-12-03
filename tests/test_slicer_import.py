"""Importing a sliced Bambu Studio file (.gcode.3mf / .3mf / .gcode) into quote and
invoice line items: parsing, inventory matching, the preview page and confirm."""
import io
import json
import os
import re
import tempfile
import zipfile

import pytest

from app import create_app, db
from app.materials import sync_material
from app.models import (
    BusinessSettings, Client, Filament, Invoice, InvoiceItem, Material, Quote, QuoteItem, User,
    AuditLog,
)
from app.slicer import (
    FilamentUse, NotSlicedError, SlicerError, match_filament, parse_duration,
    parse_sliced_file, normalize_hex,
)

SLICE_INFO = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <header>
    <header_item key="X-BBL-Client-Type" value="slicer"/>
    <header_item key="X-BBL-Client-Version" value="02.00.00.00"/>
  </header>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="prediction" value="5400"/>
    <metadata key="weight" value="40.50"/>
    <object identify_id="1" name="Bracket" skipped="false"/>
    <filament id="1" tray_info_idx="GFA01" type="PLA" color="#000000FF" used_m="13.5" used_g="40.50"/>
  </plate>
  <plate>
    <metadata key="index" value="2"/>
    <metadata key="prediction" value="9000"/>
    <metadata key="weight" value="35.00"/>
    <filament id="2" type="PLA" color="#F2F2F2" used_m="8.1" used_g="25.00"/>
    <filament id="3" type="PETG" color="#E02020" used_m="3.2" used_g="10.00"/>
  </plate>
</config>
"""

PROJECT_SETTINGS = {
    'filament_type': ['PLA', 'PLA', 'PETG'],
    'filament_colour': ['#000000', '#F2F2F2', '#E02020'],
    'filament_settings_id': ['Bambu PLA Matte @BBL X2D', 'Bambu PLA Basic @BBL X2D', 'Generic PETG @BBL X2D'],
}

GCODE = """; HEADER_BLOCK_START
; BambuStudio 02.00.00.00
; model printing time: 1h 2m 3s; total estimated time: 1h 10m 0s
; total layer number: 120
; total filament weight [g] : 22.40
; HEADER_BLOCK_END
G28
G1 X10 Y10
; filament used [mm] = 7000.00
; filament used [g] = 22.40
; filament_type = PETG
; filament_colour = #E02020
; filament_settings_id = "Generic PETG @BBL X2D"
"""


def sliced_3mf(slice_info=SLICE_INFO, project=PROJECT_SETTINGS, extra=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', '<Types/>')
        zf.writestr('3D/3dmodel.model', '<model/>')
        if slice_info is not None:
            zf.writestr('Metadata/slice_info.config', slice_info)
        if project is not None:
            zf.writestr('Metadata/project_settings.config', json.dumps(project))
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D', hourly_rate=4.0))
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        pla = Material(name='PLA', price_per_kg=40)
        matte = Material(name='PLA Matte', price_per_kg=50)
        petg = Material(name='PETG', price_per_kg=60)
        db.session.add_all([pla, matte, petg])
        db.session.flush()
        db.session.add_all([
            Filament(name='x', material_id=pla.id, color='Black', color_hex='#111111'),
            Filament(name='x', material_id=pla.id, color='White', color_hex='#ffffff'),
            Filament(name='x', material_id=matte.id, color='Charcoal', color_hex='#222222'),
            Filament(name='x', material_id=matte.id, color='Ivory', color_hex='#eeeeee'),
            Filament(name='x', material_id=petg.id, color='Red', color_hex='#cc2222'),
            Filament(name='x', material_id=petg.id, color='Blue', color_hex='#2222cc'),
        ])
        db.session.flush()
        for m in (pla, matte, petg):
            sync_material(m)
        c = Client(name='Ava')
        db.session.add(c)
        db.session.flush()
        db.session.add(Quote(quote_number='Q-1', client_id=c.id, upload_token='tok-q1'))
        db.session.add(Invoice(invoice_number='I-1', client_id=c.id))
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


def _fil(app, material, color):
    with app.app_context():
        m = Material.query.filter_by(name=material).one()
        return Filament.query.filter_by(material_id=m.id, color=color).one().id


# --- parsing -------------------------------------------------------------------

def test_parses_plates_from_sliced_3mf():
    sliced = parse_sliced_file(sliced_3mf(), 'bracket.gcode.3mf')
    assert sliced.kind == '3mf'
    assert [p.index for p in sliced.plates] == [1, 2]
    p1, p2 = sliced.plates
    assert p1.print_hours == pytest.approx(1.5)
    assert [(f.type, f.color_hex, f.grams) for f in p1.filaments] == [('PLA', '#000000', 40.5)]
    assert p1.filaments[0].settings_id == 'Bambu PLA Matte @BBL X2D'
    assert p2.print_hours == pytest.approx(2.5)
    assert [(f.slot, f.type, f.grams) for f in p2.filaments] == [(2, 'PLA', 25.0), (3, 'PETG', 10.0)]


def test_missing_attributes_fall_back_to_project_settings():
    info = """<config><plate><metadata key="index" value="1"/><metadata key="prediction" value="60"/>
      <filament id="3" used_g="5"/></plate></config>"""
    sliced = parse_sliced_file(sliced_3mf(slice_info=info), 'x.3mf')
    f = sliced.plates[0].filaments[0]
    assert (f.type, f.color_hex, f.grams) == ('PETG', '#e02020', 5.0)


def test_plate_names_from_model_settings():
    model = """<config><plate><metadata key="plater_id" value="2"/>
      <metadata key="plater_name" value="Lids"/></plate></config>"""
    sliced = parse_sliced_file(sliced_3mf(extra={'Metadata/model_settings.config': model}), 'x.3mf')
    assert sliced.plates[1].name == 'Lids'


def test_unsliced_3mf_says_slice_it_first():
    with pytest.raises(NotSlicedError, match='slice'):
        parse_sliced_file(sliced_3mf(slice_info=None), 'model.3mf')
    # Bambu writes a header-only slice_info into unsliced projects.
    with pytest.raises(NotSlicedError):
        parse_sliced_file(sliced_3mf(slice_info='<config><header/></config>'), 'model.3mf')


def test_junk_and_hostile_files_are_rejected():
    with pytest.raises(SlicerError):
        parse_sliced_file(b'this is not a slicer file', 'notes.txt')
    with pytest.raises(SlicerError):
        parse_sliced_file(b'PK\x03\x04garbage', 'broken.3mf')
    with pytest.raises(SlicerError):
        parse_sliced_file(b'', 'empty.3mf')
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaa">]><config><plate/></config>'
    with pytest.raises(SlicerError):
        parse_sliced_file(sliced_3mf(slice_info=bomb), 'evil.3mf')


def test_oversized_metadata_is_refused(monkeypatch):
    import app.slicer as slicer
    monkeypatch.setattr(slicer, 'MAX_CONFIG_PART_BYTES', 100)
    with pytest.raises(SlicerError, match='large'):
        parse_sliced_file(sliced_3mf(), 'x.3mf')


def test_parses_bambu_gcode_header():
    sliced = parse_sliced_file(GCODE.encode(), 'part.gcode')
    plate = sliced.plates[0]
    assert sliced.kind == 'gcode'
    assert plate.seconds == 70 * 60
    assert [(f.type, f.color_hex, f.grams, f.settings_id) for f in plate.filaments] == [
        ('PETG', '#e02020', 22.4, 'Generic PETG @BBL X2D')]


def test_parses_orca_style_gcode_with_two_filaments():
    gcode = ("G28\n; filament used [g] = 12.5, 0.00, 3.25\n"
             "; total filament used [g] = 15.75\n"
             "; estimated printing time (normal mode) = 1d 2h 3m 4s\n"
             "; filament_type = PLA;PLA;TPU\n; filament_colour = #FFFFFF;#000000;#FF0000\n")
    plate = parse_sliced_file(gcode.encode(), 'a.gcode').plates[0]
    assert plate.seconds == 86400 + 7200 + 180 + 4
    assert [(f.slot, f.type, f.grams) for f in plate.filaments] == [(1, 'PLA', 12.5), (3, 'TPU', 3.25)]


def test_gcode_without_usage_is_an_error():
    with pytest.raises(SlicerError):
        parse_sliced_file(b'G28\n; just a comment\nG1 X1\n', 'a.gcode')


def test_helpers():
    assert parse_duration('2h 30m') == 9000
    assert parse_duration('3043') == 3043
    assert normalize_hex('#AABBCCFF') == '#aabbcc'
    assert normalize_hex('abc') == '#aabbcc'
    assert normalize_hex('red') == ''


# --- matching --------------------------------------------------------------------

def test_matching_prefers_profile_then_exact_type_then_colour(app):
    with app.app_context():
        fils = Filament.query.all()
        # Profile says PLA Matte → matte colours only, nearest to black is Charcoal.
        f, q = match_filament(FilamentUse(1, 'PLA', '#000000', 10, 'Bambu PLA Matte @BBL X2D'), fils)
        assert (f.material_type.name, f.color, q) == ('PLA Matte', 'Charcoal', 'exact')
        # Plain PLA → exact type wins over "PLA Matte".
        f, q = match_filament(FilamentUse(1, 'PLA', '#f2f2f2', 10), fils)
        assert (f.material_type.name, f.color, q) == ('PLA', 'White', 'exact')
        # "PETG-CF" isn't stocked → similar material (PETG), nearest colour.
        f, q = match_filament(FilamentUse(1, 'PETG-CF', '#0000ff', 10), fils)
        assert (f.material_type.name, f.color, q) == ('PETG', 'Blue', 'similar')
        # Unknown type → nearest colour of anything, flagged.
        f, q = match_filament(FilamentUse(1, 'TPU', '#dd2020', 10), fils)
        assert (f.color, q) == ('Red', 'colour')
    assert match_filament(FilamentUse(1, 'PLA', '#000000', 10), []) == (None, None)


# --- routes ----------------------------------------------------------------------

def _upload(staff, url, data, name):
    return staff.post(url, data={'sliced_file': (io.BytesIO(data), name)},
                      content_type='multipart/form-data', follow_redirects=True)


def _form_from_preview(html):
    form = {}
    form['payload'] = re.search(r'name="payload" value="([^"]+)"', html).group(1)
    for m in re.finditer(r'name="(include_\d+)" value="1" checked', html):
        form[m.group(1)] = '1'
    for m in re.finditer(r'name="(description_\d+)" value="([^"]*)"', html):
        form[m.group(1)] = m.group(2)
    for m in re.finditer(r'<select name="(filament_\d+_\d+)">(.*?)</select>', html, re.S):
        sel = re.search(r'<option value="(\d+)" selected', m.group(2))
        form[m.group(1)] = sel.group(1) if sel else ''
    return form


def test_detail_pages_offer_import(staff):
    assert b'Import from sliced file' in staff.get('/dash/quotes/1').data
    assert b'Import from sliced file' in staff.get('/dash/invoices/1').data
    mobile = {'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile'}
    assert b'Import from sliced file' in staff.get('/dash/quotes/1', headers=mobile).data


def test_requires_login(app):
    c = app.test_client()
    r = c.post('/dash/quotes/1/import-sliced', data={})
    assert r.status_code in (302, 401)


def test_preview_then_confirm_creates_quote_items(app, staff):
    r = _upload(staff, '/dash/quotes/1/import-sliced', sliced_3mf(), 'bracket.gcode.3mf')
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'bracket — plate 1' in html and 'bracket — plate 2' in html
    assert '40.50 g' in html and '1.50 h' in html
    with app.app_context():
        assert QuoteItem.query.count() == 0  # nothing saved by the preview

    form = _form_from_preview(html)
    charcoal = _fil(app, 'PLA Matte', 'Charcoal')
    white = _fil(app, 'PLA', 'White')
    red = _fil(app, 'PETG', 'Red')
    assert form['filament_0_0'] == str(charcoal)
    assert form['filament_1_0'] == str(white)
    assert form['filament_1_1'] == str(red)
    form['description_1'] = 'Lids'
    form['csrf_token'] = ''
    r = staff.post('/dash/quotes/1/import-sliced/confirm', data=form, follow_redirects=True)
    assert r.status_code == 200
    assert b'Imported 3 line items' in r.data

    with app.app_context():
        items = QuoteItem.query.order_by(QuoteItem.id).all()
        got = [(i.description, i.item_type, i.weight_g, i.print_time_hours, i.filament_id, i.unit_price)
               for i in items]
        assert got == [
            # 40.5 g × $50/kg + 1.5 h × $4
            ('bracket — plate 1', 'print', 40.5, 1.5, charcoal, 8.03),
            # multi-colour: time only on the first line
            ('Lids (White)', 'print', 25.0, 2.5, white, 11.0),
            ('Lids (Red)', 'print', 10.0, 0.0, red, 0.6),
        ]
        quote = Quote.query.get(1)
        assert quote.total == pytest.approx(8.03 + 11.0 + 0.6)
        assert AuditLog.query.filter_by(action='sliced_file_imported', target_id=1).count() == 1


def test_confirm_respects_unticked_plates_and_changed_colour(app, staff):
    html = _upload(staff, '/dash/invoices/1/import-sliced', sliced_3mf(), 'x.3mf').get_data(as_text=True)
    form = _form_from_preview(html)
    del form['include_1']
    blue = _fil(app, 'PETG', 'Blue')
    form['filament_0_0'] = str(blue)
    r = staff.post('/dash/invoices/1/import-sliced/confirm', data=form, follow_redirects=True)
    assert b'Imported 1 line item ' in r.data
    with app.app_context():
        (item,) = InvoiceItem.query.all()
        assert (item.weight_g, item.print_time_hours, item.filament_id) == (40.5, 1.5, blue)
        assert item.unit_price == round(40.5 / 1000 * 60 + 1.5 * 4, 2)
        assert Invoice.query.get(1).total == item.unit_price


def test_tampered_or_mismatched_payload_is_rejected(app, staff):
    html = _upload(staff, '/dash/quotes/1/import-sliced', sliced_3mf(), 'x.3mf').get_data(as_text=True)
    form = _form_from_preview(html)
    bad = dict(form, payload=form['payload'][:-3] + 'abc')
    assert staff.post('/dash/quotes/1/import-sliced/confirm', data=bad).status_code == 400
    # A quote's payload can't be replayed onto an invoice.
    assert staff.post('/dash/invoices/1/import-sliced/confirm', data=form).status_code == 400
    with app.app_context():
        assert QuoteItem.query.count() == 0 and InvoiceItem.query.count() == 0


def test_gcode_upload_previews_single_plate(staff):
    r = _upload(staff, '/dash/quotes/1/import-sliced', GCODE.encode(), 'part.gcode')
    html = r.get_data(as_text=True)
    assert 'value="part"' in html
    assert '22.40 g' in html and '1.17 h' in html


def test_unsliced_and_junk_uploads_show_message(app, staff):
    r = _upload(staff, '/dash/quotes/1/import-sliced', sliced_3mf(slice_info=None), 'raw.3mf')
    assert b'hasn&#39;t been sliced' in r.data or b"hasn't been sliced" in r.data
    r = _upload(staff, '/dash/quotes/1/import-sliced', b'\x00\x01junk', 'junk.bin')
    assert b'Upload a sliced Bambu Studio project' in r.data
    with app.app_context():
        assert QuoteItem.query.count() == 0
