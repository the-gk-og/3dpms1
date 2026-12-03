"""Import from sliced file" on quotes and invoices.

Upload → preview (plates × filaments, matched inventory colours, editable
descriptions) → confirm creates print line items. The file is parsed in memory and
never stored; the parsed result travels from preview to confirm in a signed,
time-limited payload and is re-validated on confirm. See app/slicer.py.
"""
from flask import Blueprint, request, redirect, url_for, flash, abort, current_app
from flask_login import login_required
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from app import db
from app.models import Quote, QuoteItem, Invoice, InvoiceItem, Filament
from app.helpers import (
    calculate_line_price, recalculate_quote_total, recalculate_invoice_total,
    get_business_settings, log_audit, render_template,
)
from app.slicer import (
    parse_sliced_file, match_filament, plan_lines, default_description,
    SlicedFile, SlicerError, MAX_SLICED_FILE_BYTES,
)

slicer_import_bp = Blueprint('slicer_import', __name__, url_prefix='/dash')

PAYLOAD_SALT = 'sliced-file-import'
PAYLOAD_MAX_AGE = 2 * 60 * 60  # seconds a preview stays confirmable

_DOCS = {
    'quote': {
        'model': Quote, 'item': QuoteItem, 'fk': 'quote_id',
        'recalc': recalculate_quote_total, 'detail': 'main.quote_detail', 'id_arg': 'quote_id',
    },
    'invoice': {
        'model': Invoice, 'item': InvoiceItem, 'fk': 'invoice_id',
        'recalc': recalculate_invoice_total, 'detail': 'main.invoice_detail', 'id_arg': 'invoice_id',
    },
}


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=PAYLOAD_SALT)


def _filaments():
    fils = Filament.query.all()
    return sorted(fils, key=lambda f: (
        (f.material_type.name if f.material_type else f.material or 'zzz').lower(),
        (f.color or f.name or '').lower(),
    ))


def _doc_number(doc):
    return getattr(doc, 'display_number', None) or f'#{doc.id}'


def _detail_url(kind, doc):
    cfg = _DOCS[kind]
    return url_for(cfg['detail'], **{cfg['id_arg']: doc.id})


def _upload(kind, doc_id):
    cfg = _DOCS[kind]
    doc = cfg['model'].query.get_or_404(doc_id)
    upload = request.files.get('sliced_file')
    if not upload or not upload.filename:
        flash('Choose a sliced file to import.')
        return redirect(_detail_url(kind, doc))
    data = upload.read(MAX_SLICED_FILE_BYTES + 1)
    filename = upload.filename.replace('\\', '/').rsplit('/', 1)[-1][:150]
    try:
        sliced = parse_sliced_file(data, filename)
    except SlicerError as e:
        flash(str(e))
        return redirect(_detail_url(kind, doc))

    filaments = _filaments()
    plates = []
    for p in sliced.plates:
        rows = []
        for use in p.filaments:
            fil, quality = match_filament(use, filaments)
            rows.append({'use': use, 'match': fil, 'quality': quality})
        plates.append({
            'plate': p, 'rows': rows,
            'description': default_description(filename, p, len(sliced.plates)),
        })
    payload = _serializer().dumps({
        'kind': kind, 'doc_id': doc.id, 'filename': filename, 'sliced': sliced.to_dict(),
    })
    return render_template(
        'slicer_import_preview.html', kind=kind, doc=doc, doc_number=_doc_number(doc),
        detail_url=_detail_url(kind, doc),
        confirm_url=url_for(f'slicer_import.confirm_{kind}', doc_id=doc.id),
        filename=filename, plates=plates, filaments=filaments, payload=payload,
        business=get_business_settings(),
    )


def _confirm(kind, doc_id):
    cfg = _DOCS[kind]
    doc = cfg['model'].query.get_or_404(doc_id)
    try:
        data = _serializer().loads(request.form.get('payload', ''), max_age=PAYLOAD_MAX_AGE)
    except SignatureExpired:
        flash('That import preview expired — please upload the file again.')
        return redirect(_detail_url(kind, doc))
    except BadSignature:
        abort(400)
    if not isinstance(data, dict) or data.get('kind') != kind or data.get('doc_id') != doc.id:
        abort(400)
    try:
        sliced = SlicedFile.from_dict(data.get('sliced') or {})
    except SlicerError as e:
        flash(str(e))
        return redirect(_detail_url(kind, doc))

    filename = str(data.get('filename') or '')[:150]
    business = get_business_settings()
    by_id = {f.id: f for f in Filament.query.all()}
    created = 0
    plates_used = 0
    for pi, plate in enumerate(sliced.plates):
        if not request.form.get(f'include_{pi}'):
            continue
        description = (request.form.get(f'description_{pi}') or '').strip()[:180] \
            or default_description(filename, plate, len(sliced.plates))

        slot_index = {id(u): fi for fi, u in enumerate(plate.filaments)}

        def chosen(use, pi=pi, slot_index=slot_index):
            fi = slot_index.get(id(use))
            raw = request.form.get(f'filament_{pi}_{fi}', '')
            try:
                return by_id.get(int(raw))
            except (TypeError, ValueError):
                return None

        lines = plan_lines(plate, description, chosen)
        if lines:
            plates_used += 1
        for line in lines:
            fil = line['filament']
            unit_price = calculate_line_price(
                'print', fil, line['weight_g'], 0.0, line['print_time_hours'],
                business.hourly_rate or 0, 1.0, 0.0,
            )
            db.session.add(cfg['item'](**{
                cfg['fk']: doc.id,
                'description': line['description'],
                'item_type': 'print',
                'weight_g': line['weight_g'],
                'filament_id': fil.id if fil else None,
                'hardware_cost': 0.0,
                'print_time_hours': line['print_time_hours'],
                'quantity': 1.0,
                'rate': 0.0,
                'unit_price': unit_price,
            }))
            created += 1

    if not created:
        flash('Nothing imported — no plates were selected.')
        return redirect(_detail_url(kind, doc))
    db.session.flush()
    db.session.refresh(doc)
    cfg['recalc'](doc)
    db.session.commit()
    log_audit('sliced_file_imported', target_type=kind, target_id=doc.id,
              detail=f'{filename}: {plates_used} plate(s), {created} line item(s)')
    flash(f'Imported {created} line item{"s" if created != 1 else ""} from {filename or "the sliced file"}.')
    return redirect(_detail_url(kind, doc))


@slicer_import_bp.route('/quotes/<int:doc_id>/import-sliced', methods=['POST'])
@login_required
def upload_quote(doc_id):
    return _upload('quote', doc_id)


@slicer_import_bp.route('/quotes/<int:doc_id>/import-sliced/confirm', methods=['POST'])
@login_required
def confirm_quote(doc_id):
    return _confirm('quote', doc_id)


@slicer_import_bp.route('/invoices/<int:doc_id>/import-sliced', methods=['POST'])
@login_required
def upload_invoice(doc_id):
    return _upload('invoice', doc_id)


@slicer_import_bp.route('/invoices/<int:doc_id>/import-sliced/confirm', methods=['POST'])
@login_required
def confirm_invoice(doc_id):
    return _confirm('invoice', doc_id)
