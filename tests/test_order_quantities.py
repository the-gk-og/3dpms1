"""Per-part quantities on the public order form: estimate maths, server-side clamping,
the stored estimate, emails and the request page."""
import json

import pytest

from app import db
from app.estimate import MAX_QUANTITY, clamp_quantity, combined_estimate, describe_combined
from app.models import BusinessSettings, Request, User
from tests.test_multi_material import (  # noqa: F401  (client fixture)
    PARTS, PETG, PLA, _B, _BFee, _setup, _submit, client,
)


def _with_qty(*qtys):
    return [dict(p, quantity=q) for p, q in zip(PARTS, qtys)]


# --- maths -----------------------------------------------------------------------------

def test_quantity_scales_grams_and_hours():
    one = combined_estimate(PARTS, [PLA, PETG], _B())
    many = combined_estimate(_with_qty(3, 1), [PLA, PETG], _B())
    assert [l['quantity'] for l in one['lines']] == [1, 1]
    assert [l['quantity'] for l in many['lines']] == [3, 1]
    assert many['lines'][0]['grams'] == pytest.approx(one['lines'][0]['grams'] * 3, abs=0.2)
    assert many['lines'][0]['hours'] == pytest.approx(one['lines'][0]['hours'] * 3, abs=0.2)
    assert many['lines'][1]['grams'] == one['lines'][1]['grams']
    assert many['grams'] == pytest.approx(one['grams'] + 2 * one['lines'][0]['grams'], abs=0.3)
    assert many['pieces'] == 4 and one['pieces'] == 2
    assert many['high'] > one['high']


def test_per_part_fee_is_charged_per_physical_part():
    est = combined_estimate(_with_qty(3, 2), [PLA, PETG], _BFee())
    assert est['part_fee'] == {'count': 5, 'each': 2.5, 'total': 12.5}
    assert '5 × $2.50 per-part fee' in describe_combined(est)


def test_multi_material_allowances_follow_quantity():
    one = combined_estimate(PARTS, [PLA, PETG], _B(), multi_material=True)
    many = combined_estimate(_with_qty(4, 4), [PLA, PETG], _B(), multi_material=True,
                             clean_supports=True, support_filament=PETG)
    assert many['waste_grams'] > one['waste_grams'] * 3.9
    model = sum(l['grams'] for l in many['lines'])
    assert many['support']['grams'] == pytest.approx(model * 0.05, abs=0.1)


def test_describe_mentions_quantities_only_when_more_than_one():
    assert ' × Body' not in describe_combined(combined_estimate(PARTS, [PLA, PETG], _B()))
    text = describe_combined(combined_estimate(_with_qty(3, 1), [PLA, PETG], _B()))
    assert '3 × Body' in text and '1 × Lid' in text and '4 pieces' in text


@pytest.mark.parametrize('raw, expected', [
    (None, 1), ('', 1), ('abc', 1), (0, 1), (-5, 1), ('2', 2), (2.9, 2), ('7', 7),
    (10 ** 9, MAX_QUANTITY), ('1e400', 1), (float('nan'), 1), (True, 1), ([3], 1),
])
def test_clamp_quantity(raw, expected):
    assert clamp_quantity(raw) == expected


def test_estimate_clamps_quantities_itself():
    est = combined_estimate(_with_qty(10 ** 6, 'junk'), [PLA, PETG], _B())
    assert [l['quantity'] for l in est['lines']] == [MAX_QUANTITY, 1]


# --- routes ----------------------------------------------------------------------------

def test_total_endpoint_accepts_and_clamps_quantity(client):
    pla, petg = _setup(client)
    with client.application.app_context():
        BusinessSettings.query.first().estimate_per_part_fee = 1.0
        db.session.commit()
    est = client.post('/order/estimate/total', json={'parts': [
        {'name': 'Body', 'volume_cm3': 1, 'filament_id': pla, 'quantity': 3},
        {'name': 'Lid', 'volume_cm3': 8, 'filament_id': petg, 'quantity': 99999},
        {'name': 'Peg', 'volume_cm3': 2, 'filament_id': petg, 'quantity': 'x'},
    ]}).get_json()
    assert [l['quantity'] for l in est['lines']] == [3, MAX_QUANTITY, 1]
    assert est['part_fee']['count'] == 3 + MAX_QUANTITY + 1
    # no quantity → 1 (older clients)
    est = client.post('/order/estimate/total', json={'parts': [{'name': 'Body', 'volume_cm3': 1}]}).get_json()
    assert est['lines'][0]['quantity'] == 1


def test_order_stores_server_side_quantities(client, monkeypatch):
    pla, petg = _setup(client)
    with client.application.app_context():
        BusinessSettings.query.first().estimate_per_part_fee = 2.0
        db.session.commit()
    sent = _submit(client, pla, petg, monkeypatch,
                   part_qty_0_0='3', part_qty_0_1='-4', part_qty_1_0='100000')
    with client.application.app_context():
        est = json.loads(Request.query.one().order_details)['estimate']
    assert [(l['name'], l['quantity']) for l in est['lines']] == [('Body', 3), ('Lid', 1), ('peg', MAX_QUANTITY)]
    assert est['part_fee']['count'] == 3 + 1 + MAX_QUANTITY
    customer_html = [s for s in sent if s[0] == 'ava@example.test'][0][2]
    admin_html = [s for s in sent if s[0] == 'admin'][0][2]
    assert '3 × Body' in customer_html
    assert '3 × Body' in admin_html


def test_order_without_quantity_fields_defaults_to_one(client, monkeypatch):
    pla, petg = _setup(client)
    _submit(client, pla, petg, monkeypatch)
    with client.application.app_context():
        est = json.loads(Request.query.one().order_details)['estimate']
    assert [l['quantity'] for l in est['lines']] == [1, 1, 1]


def test_request_page_shows_quantities(client, monkeypatch):
    pla, petg = _setup(client)
    _submit(client, pla, petg, monkeypatch, part_qty_0_0='7')
    with client.application.app_context():
        u = User(username='admin', email='admin@example.test')
        u.set_password('password123')
        db.session.add(u)
        db.session.commit()
        req_id = Request.query.one().id
    client.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
    html = client.get(f'/dash/requests/{req_id}').get_data(as_text=True)
    assert '<th style="text-align: right;">Qty</th>' in html
    assert '<td style="text-align: right;">7</td>' in html
