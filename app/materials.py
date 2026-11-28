"""Material types and their colours.

A Material (e.g. "PLA Matte" by Bambu) is the template for its colours: brand,
prices, density and the short description customers see. Each colour is a Filament
row with its own spools and stock. A colour uses its material's prices unless it has
custom_pricing switched on.

Older code reads Filament.name / material / brand / cost_per_kg / price_per_kg
directly (quotes, reports, restock, estimates), so sync_color() copies the
material's values onto each colour whenever either changes.
"""
from app import db
from app.models import Filament, Material

# Starting points for a new material type. Prices are left to the business; the
# density feeds the instant estimate. Descriptions are general material traits.
MATERIAL_TEMPLATES = [
    {'key': 'pla', 'name': 'PLA', 'density': 1.24,
     'description': 'Easy to print and rigid — a great all-rounder for most parts.'},
    {'key': 'pla-matte', 'name': 'PLA Matte', 'density': 1.24,
     'description': 'Smooth, non-shiny finish that hides layer lines.'},
    {'key': 'pla-silk', 'name': 'Silk PLA', 'density': 1.24,
     'description': 'Glossy, metallic-look finish for decorative prints.'},
    {'key': 'pla-cf', 'name': 'PLA-CF', 'density': 1.29,
     'description': 'PLA with carbon fibre — stiff, light and matte.'},
    {'key': 'petg', 'name': 'PETG', 'density': 1.27,
     'description': 'Tougher and more heat-resistant than PLA — good for functional parts.'},
    {'key': 'petg-cf', 'name': 'PETG-CF', 'density': 1.30,
     'description': 'PETG with carbon fibre — stiff and strong with a matte finish.'},
    {'key': 'abs', 'name': 'ABS', 'density': 1.04,
     'description': 'Strong and heat-resistant — for parts that get warm.'},
    {'key': 'asa', 'name': 'ASA', 'density': 1.07,
     'description': 'Like ABS but UV-resistant — suits outdoor parts.'},
    {'key': 'tpu', 'name': 'TPU 95A', 'density': 1.21,
     'description': 'Flexible and rubbery — for grips, bumpers and seals.'},
    {'key': 'nylon', 'name': 'Nylon (PA)', 'density': 1.14,
     'description': 'Very tough and wear-resistant for mechanical parts.'},
    {'key': 'pc', 'name': 'Polycarbonate (PC)', 'density': 1.20,
     'description': 'Very strong and heat-resistant.'},
    {'key': 'other', 'name': 'Other', 'density': None, 'is_other': True,
     'description': 'Speciality and one-off filaments.'},
]

# Keyword → swatch colour, for colours added without picking one (mirrors the
# 3D viewer's palette in static/js/model-viewer.js).
_NAMED_HEX = [
    (('black', 'onyx', 'charcoal'), '#2a2a2e'), (('white', 'ivory', 'bone'), '#ecebe7'),
    (('silver',), '#b8bcc2'), (('grey', 'gray', 'ash', 'slate'), '#8a8d93'), (('gold', 'brass'), '#c9a227'),
    (('orange',), '#f07c2a'), (('yellow', 'lemon'), '#f2c933'), (('red', 'crimson', 'scarlet'), '#d33b33'),
    (('pink', 'magenta', 'rose'), '#e5649b'), (('purple', 'violet', 'lilac'), '#8b5cc7'), (('navy',), '#27407a'),
    (('blue', 'cyan', 'teal', 'sky'), '#3a7bd5'), (('green', 'olive', 'lime', 'mint'), '#3fa35b'),
    (('brown', 'wood', 'walnut', 'bronze', 'copper'), '#8a5a3b'), (('beige', 'tan', 'sand', 'natural', 'cream'), '#d8c7a3'),
    (('clear', 'transparent', 'translucent'), '#cfe3ea'),
]


def guess_hex(name):
    s = (name or '').lower()
    for words, hex_ in _NAMED_HEX:
        if any(w in s for w in words):
            return hex_
    return '#9a9ba3'


def clean_hex(value):
    """'#RRGGBB', 'RRGGBB' or '#RGB' → '#rrggbb'; anything else → None."""
    v = (value or '').strip().lstrip('#')
    if len(v) == 3:
        v = ''.join(ch * 2 for ch in v)
    if len(v) == 6:
        try:
            int(v, 16)
            return '#' + v.lower()
        except ValueError:
            pass
    return None


def template(key):
    return next((t for t in MATERIAL_TEMPLATES if t['key'] == key), None)


def sync_color(color, rename=True):
    """Copy the material's details onto one colour (name, material, brand and —
    unless the colour has custom pricing — cost and sell price)."""
    m = color.material_type
    if m is None:
        return
    color.material = m.name[:50]
    color.brand = m.brand
    if rename:
        color.name = f'{m.name} {color.color}'.strip()[:100] if color.color else m.name[:100]
    if not color.custom_pricing:
        color.cost_per_kg = m.cost_per_kg or 0.0
        color.price_per_kg = m.price_per_kg or 0.0
        color.charge_per_gram = 0.0


def sync_material(material):
    for c in material.colors:
        sync_color(c)


def other_material():
    """The catch-all "Other" category, created on first use."""
    m = Material.query.filter_by(is_other=True).first()
    if m is None:
        t = template('other')
        m = Material(name=t['name'], description=t['description'], is_other=True, sort_order=999)
        db.session.add(m)
        db.session.flush()
    return m


def group_legacy_filaments():
    """One-time conversion: give every filament without a material type one.

    Filaments are grouped by (material, brand); filaments with no material go into
    "Other". The group's material takes its prices from the first filament; any
    filament priced differently keeps its own prices as custom pricing. Existing
    names are left alone so quotes and history read the same. Safe to run on every
    start — it only touches filaments that have no material type yet.
    """
    loose = Filament.query.filter(Filament.material_id.is_(None)).order_by(Filament.id).all()
    if not loose:
        return
    for f in loose:
        mat_name = (f.material or '').strip()
        brand = (f.brand or '').strip() or None
        if not mat_name:
            m = other_material()
        else:
            m = Material.query.filter(Material.name == mat_name, Material.brand.is_(brand) if brand is None
                                      else Material.brand == brand).first()
            if m is None:
                t = next((t for t in MATERIAL_TEMPLATES if t['name'].lower() == mat_name.lower()), None)
                m = Material(name=mat_name, brand=brand, cost_per_kg=f.cost_per_kg or 0.0,
                             price_per_kg=f.sell_price_per_kg or 0.0,
                             density=t['density'] if t else None,
                             description=t['description'] if t else None)
                db.session.add(m)
                db.session.flush()
        f.material_id = m.id
        if not f.color:
            rest = f.name
            if mat_name and rest.lower().startswith(mat_name.lower()):
                rest = rest[len(mat_name):]
            f.color = rest.strip(' -–·') or f.name
        f.color_hex = f.color_hex or guess_hex(f.color)
        f.custom_pricing = (abs((f.cost_per_kg or 0) - (m.cost_per_kg or 0)) > 0.005
                            or abs((f.sell_price_per_kg or 0) - (m.price_per_kg or 0)) > 0.005)
        if not f.custom_pricing:
            f.price_per_kg = m.price_per_kg
            f.charge_per_gram = 0.0
    db.session.commit()


def offered_materials():
    """Material types to show customers: active ones with at least one colour,
    in-stock colours first. "Other" is handled separately on the form."""
    mats = (Material.query.filter(Material.active.isnot(False), Material.is_other.isnot(True))
            .order_by(Material.sort_order, Material.name).all())
    return [m for m in mats if m.colors]
