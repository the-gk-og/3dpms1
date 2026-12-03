"""Read print time and filament usage out of a sliced file (stdlib only).

Staff slice a job in Bambu Studio (or OrcaSlicer), then upload the result on a quote
or invoice so line items get the slicer's exact grams and print time instead of a
guess. Everything is parsed from bytes in memory; nothing is written to disk.

Supported inputs:

* Bambu Studio sliced project — a ``.gcode.3mf`` export, or a ``.3mf`` saved after
  slicing. Fields relied on (all optional; missing ones are tolerated):
    - ``Metadata/slice_info.config`` (XML): one ``<plate>`` per sliced plate with
      ``<metadata key="index">``, ``prediction`` (seconds), ``weight`` (grams) and
      ``<filament id type color used_g used_m>`` children.
    - ``Metadata/project_settings.config`` (JSON): ``filament_type``,
      ``filament_colour`` and ``filament_settings_id`` lists, indexed by
      filament slot - 1 — used to fill gaps and to tell "PLA Matte" from "PLA".
    - ``Metadata/model_settings.config`` (XML): ``plater_name`` per plate, if set.
  A project that was never sliced has no plate usage → NotSlicedError.

* Plain ``.gcode`` from Bambu Studio / OrcaSlicer / PrusaSlicer — header/footer
  comments: ``; filament used [g] =`` (per filament) or ``; total filament used [g] =``
  / ``; total filament weight [g] :``, ``; estimated printing time (normal mode) =`` or
  ``; total estimated time:``, ``; filament_type =``, ``; filament_colour =``,
  ``; filament_settings_id =``. Treated as a single plate.
"""
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

# Uploads are already capped by MAX_CONTENT_LENGTH; these guard what we unpack.
MAX_SLICED_FILE_BYTES = 32 * 1024 * 1024
MAX_CONFIG_PART_BYTES = 8 * 1024 * 1024   # slice_info / project / model settings
MAX_PLATES = 64
MAX_FILAMENTS_PER_PLATE = 32

SUPPORTED_EXTENSIONS = ('3mf', 'gcode')

NOT_SLICED_MESSAGE = (
    "This 3MF hasn't been sliced, so it has no print time or filament usage yet. "
    "Open it in Bambu Studio, slice the plate(s), then use File → Export → "
    "Export plate sliced file (.gcode.3mf) — or save the project after slicing — "
    "and upload that."
)


class SlicerError(ValueError):
    """The file couldn't be read. The message is safe to show staff."""


class NotSlicedError(SlicerError):
    pass


@dataclass
class FilamentUse:
    slot: int               # slicer filament slot (1-based)
    type: str               # e.g. "PLA"
    color_hex: str          # '#rrggbb' or ''
    grams: float
    settings_id: str = ''   # slicer profile name, e.g. "Bambu PLA Matte @BBL X1C"


@dataclass
class Plate:
    index: int
    seconds: float
    filaments: list = field(default_factory=list)  # [FilamentUse], grams > 0 only
    name: str = ''

    @property
    def print_hours(self):
        return self.seconds / 3600.0

    @property
    def total_grams(self):
        return sum(f.grams for f in self.filaments)


@dataclass
class SlicedFile:
    kind: str                # '3mf' or 'gcode'
    plates: list             # [Plate]

    def to_dict(self):
        return {
            'kind': self.kind,
            'plates': [{
                'index': p.index, 'seconds': round(p.seconds, 1), 'name': p.name,
                'filaments': [{
                    'slot': f.slot, 'type': f.type, 'color': f.color_hex,
                    'grams': round(f.grams, 2), 'settings_id': f.settings_id,
                } for f in p.filaments],
            } for p in self.plates],
        }

    @classmethod
    def from_dict(cls, data):
        """Rebuild from to_dict() output (e.g. a signed payload), re-validating types
        and bounds so a payload can never produce absurd line items."""
        try:
            plates = []
            for p in (data.get('plates') or [])[:MAX_PLATES]:
                fils = []
                for f in (p.get('filaments') or [])[:MAX_FILAMENTS_PER_PLATE]:
                    grams = _clamp(_to_float(f.get('grams')), 0, 100000)
                    if grams <= 0:
                        continue
                    fils.append(FilamentUse(
                        slot=int(f.get('slot') or 0), type=str(f.get('type') or '')[:50],
                        color_hex=normalize_hex(f.get('color')), grams=grams,
                        settings_id=str(f.get('settings_id') or '')[:120],
                    ))
                plates.append(Plate(
                    index=int(p.get('index') or 0),
                    seconds=_clamp(_to_float(p.get('seconds')), 0, 60 * 60 * 24 * 60),
                    filaments=fils, name=str(p.get('name') or '')[:100],
                ))
            return cls(kind=str(data.get('kind') or ''), plates=plates)
        except (AttributeError, TypeError, ValueError):
            raise SlicerError('The import data was invalid — please upload the file again.')


# ---------------------------------------------------------------------------
# small helpers

def _to_float(value, default=0.0):
    try:
        v = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    if v != v or v in (float('inf'), float('-inf')):
        return default
    return v


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def normalize_hex(value):
    """'#RRGGBB', '#RRGGBBAA', 'RRGGBB' or '#RGB' → '#rrggbb'; anything else → ''."""
    s = str(value or '').strip().lstrip('#')
    if re.fullmatch(r'[0-9a-fA-F]{3}', s):
        s = ''.join(c * 2 for c in s)
    if re.fullmatch(r'[0-9a-fA-F]{6}([0-9a-fA-F]{2})?', s):
        return '#' + s[:6].lower()
    return ''


def parse_duration(text):
    """'1d 2h 3m 4s' / '56m 2s' / '3043' (seconds) → seconds as float."""
    s = str(text or '').strip()
    if not s:
        return 0.0
    if re.fullmatch(r'\d+(\.\d+)?', s):
        return float(s)
    parts = re.findall(r'(\d+(?:\.\d+)?)\s*([dhms])', s.lower())
    mult = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}
    return float(sum(float(n) * mult[u] for n, u in parts))


def _split_list(value):
    """Slicer list values are ';'- or ','-separated (gcode) or JSON lists (3MF)."""
    if isinstance(value, list):
        return [str(v).strip() for v in value]
    s = str(value or '').strip().strip('"')
    if not s:
        return []
    sep = ';' if ';' in s else ','
    return [v.strip().strip('"') for v in s.split(sep)]


def _pick(lst, i, default=''):
    return lst[i] if 0 <= i < len(lst) and lst[i] else default


def _safe_xml(data):
    # ElementTree doesn't fetch external entities, but entity expansion ("billion
    # laughs") is still possible; slicer configs never use a DTD, so refuse one.
    if b'<!DOCTYPE' in data[:4096].upper() or b'<!ENTITY' in data.upper():
        raise SlicerError('That file contains XML we refuse to read.')
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise SlicerError("The slicer data inside that 3MF couldn't be read.")


# ---------------------------------------------------------------------------
# entry point

def parse_sliced_file(data, filename=''):
    """Parse an uploaded sliced file → SlicedFile. Raises SlicerError /
    NotSlicedError with a staff-facing message."""
    if not data:
        raise SlicerError('That file is empty.')
    if len(data) > MAX_SLICED_FILE_BYTES:
        raise SlicerError('That file is too large to import.')
    name = (filename or '').lower()
    if data[:4] == b'PK\x03\x04':
        return _parse_3mf(data)
    if data[:4] == b'GCDE':
        raise SlicerError('Binary G-code (.bgcode) isn’t supported — export plain .gcode or the .gcode.3mf instead.')
    if name.endswith('.gcode') or _looks_like_gcode(data):
        return _parse_gcode(data)
    if name.endswith('.3mf'):
        raise SlicerError("That doesn't look like a valid 3MF file.")
    raise SlicerError('Upload a sliced Bambu Studio project (.gcode.3mf / .3mf) or a .gcode file.')


def _looks_like_gcode(data):
    head = data[:65536]
    if b'\x00' in head:
        return False
    text = head.decode('utf-8', 'replace')
    return bool(re.search(r'^\s*;', text, re.M) and re.search(r'^\s*(G[0-9]|M[0-9])', text, re.M))


# ---------------------------------------------------------------------------
# 3MF

def _read_part(zf, name):
    """Read one member with a hard cap on its uncompressed size (zip-bomb guard)."""
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_CONFIG_PART_BYTES:
        raise SlicerError('That 3MF has unusually large metadata — refusing to read it.')
    with zf.open(info) as fh:
        data = fh.read(MAX_CONFIG_PART_BYTES + 1)
    if len(data) > MAX_CONFIG_PART_BYTES:
        raise SlicerError('That 3MF has unusually large metadata — refusing to read it.')
    return data


def _find_member(zf, wanted):
    """Case-insensitive member lookup (some tools change path case)."""
    wanted = wanted.lower()
    for n in zf.namelist():
        if n.lower().lstrip('/') == wanted:
            return n
    return None


def _parse_3mf(data):
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        raise SlicerError("That doesn't look like a valid 3MF file.")
    with zf:
        try:
            slice_name = _find_member(zf, 'Metadata/slice_info.config')
            project = {}
            proj_name = _find_member(zf, 'Metadata/project_settings.config')
            if proj_name:
                try:
                    project = json.loads(_read_part(zf, proj_name).decode('utf-8', 'replace'))
                    if not isinstance(project, dict):
                        project = {}
                except ValueError:
                    project = {}
            plate_names = {}
            model_name = _find_member(zf, 'Metadata/model_settings.config')
            if model_name:
                try:
                    plate_names = _plate_names(_safe_xml(_read_part(zf, model_name)))
                except SlicerError:
                    plate_names = {}
            if not slice_name:
                # A sliced single-plate export without slice_info but with gcode inside.
                gcode_name = next((n for n in zf.namelist()
                                   if re.fullmatch(r'(?i)metadata/plate_\d+\.gcode', n)), None)
                if gcode_name:
                    info = zf.getinfo(gcode_name)
                    if info.file_size > MAX_SLICED_FILE_BYTES * 4:
                        raise SlicerError('The G-code inside that 3MF is too large to read.')
                    with zf.open(info) as fh:
                        result = _parse_gcode(fh.read(MAX_SLICED_FILE_BYTES * 4))
                    result.kind = '3mf'
                    return result
                raise NotSlicedError(NOT_SLICED_MESSAGE)
            root = _safe_xml(_read_part(zf, slice_name))
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError):
            raise SlicerError("That 3MF couldn't be unpacked.")

    plates = _plates_from_slice_info(root, project, plate_names)
    if not plates:
        raise NotSlicedError(NOT_SLICED_MESSAGE)
    return SlicedFile(kind='3mf', plates=plates)


def _local(tag):
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


def _plate_names(root):
    names = {}
    for plate in root.iter():
        if _local(plate.tag) != 'plate':
            continue
        meta = {m.get('key'): m.get('value') for m in plate if _local(m.tag) == 'metadata'}
        try:
            idx = int(meta.get('plater_id') or meta.get('index') or 0)
        except ValueError:
            continue
        if idx and meta.get('plater_name'):
            names[idx] = meta['plater_name'].strip()[:100]
    return names


def _plates_from_slice_info(root, project, plate_names):
    types = _split_list(project.get('filament_type'))
    colours = _split_list(project.get('filament_colour'))
    settings = _split_list(project.get('filament_settings_id'))
    plates = []
    for n, plate_el in enumerate((el for el in root.iter() if _local(el.tag) == 'plate'), start=1):
        if len(plates) >= MAX_PLATES:
            break
        meta = {m.get('key'): m.get('value') for m in plate_el if _local(m.tag) == 'metadata'}
        try:
            index = int(meta.get('index') or n)
        except ValueError:
            index = n
        seconds = max(0.0, _to_float(meta.get('prediction')))
        fils = []
        for f in plate_el:
            if _local(f.tag) != 'filament' or len(fils) >= MAX_FILAMENTS_PER_PLATE:
                continue
            try:
                slot = int(f.get('id') or 0)
            except ValueError:
                slot = 0
            grams = _to_float(f.get('used_g'))
            if grams <= 0:
                continue
            fils.append(FilamentUse(
                slot=slot,
                type=(f.get('type') or _pick(types, slot - 1) or '').strip()[:50],
                color_hex=normalize_hex(f.get('color') or _pick(colours, slot - 1)),
                grams=round(min(grams, 100000.0), 2),
                settings_id=_pick(settings, slot - 1)[:120],
            ))
        plate_weight = _to_float(meta.get('weight'))
        if not fils and plate_weight > 0:
            # Weight but no per-filament breakdown — attribute it to slot 1.
            fils.append(FilamentUse(slot=1, type=_pick(types, 0)[:50],
                                    color_hex=normalize_hex(_pick(colours, 0)),
                                    grams=round(min(plate_weight, 100000.0), 2),
                                    settings_id=_pick(settings, 0)[:120]))
        if not fils and seconds <= 0:
            continue  # unsliced plate
        plates.append(Plate(index=index, seconds=min(seconds, 60 * 60 * 24 * 60),
                            filaments=fils, name=plate_names.get(index, '')))
    plates.sort(key=lambda p: p.index)
    return plates


# ---------------------------------------------------------------------------
# G-code

_COMMENT_RE = re.compile(r'^;\s*([A-Za-z_][^=:\n]*?)\s*[=:]\s*(.*?)\s*$')


def _gcode_comments(text):
    """All '; key = value' / '; key: value' comments, first occurrence wins. Bambu
    packs several on one line ('; model printing time: 1m; total estimated time: 2m'),
    so each ';'-separated chunk of a comment line is tried."""
    found = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(';'):
            continue
        chunks = [line]
        if line.count(':') > 1 and '=' not in line:
            chunks = ['; ' + c for c in line.lstrip(';').split(';')]
        for chunk in chunks:
            m = _COMMENT_RE.match(chunk.strip())
            if m:
                key = m.group(1).strip().lower()
                found.setdefault(key, m.group(2))
    return found


def _parse_gcode(data):
    text = data.decode('utf-8', 'replace')
    c = _gcode_comments(text)

    seconds = 0.0
    for key in ('estimated printing time (normal mode)', 'total estimated time',
                'estimated printing time', 'model printing time'):
        if c.get(key):
            seconds = parse_duration(c[key])
            if seconds:
                break

    types = _split_list(c.get('filament_type'))
    colours = _split_list(c.get('filament_colour') or c.get('extruder_colour'))
    settings = _split_list(c.get('filament_settings_id'))
    per = [_to_float(v) for v in _split_list(c.get('filament used [g]'))]
    total = _to_float(c.get('total filament used [g]') or c.get('total filament weight [g]'))

    fils = []
    if any(g > 0 for g in per):
        for i, g in enumerate(per[:MAX_FILAMENTS_PER_PLATE]):
            if g > 0:
                fils.append(FilamentUse(slot=i + 1, type=_pick(types, i)[:50],
                                        color_hex=normalize_hex(_pick(colours, i)),
                                        grams=round(min(g, 100000.0), 2),
                                        settings_id=_pick(settings, i)[:120]))
    elif total > 0:
        fils.append(FilamentUse(slot=1, type=_pick(types, 0)[:50],
                                color_hex=normalize_hex(_pick(colours, 0)),
                                grams=round(min(total, 100000.0), 2),
                                settings_id=_pick(settings, 0)[:120]))

    if not fils and seconds <= 0:
        raise SlicerError(
            "Couldn't find filament usage or print time in that G-code. Export it from "
            "Bambu Studio or OrcaSlicer (comments enabled) and try again.")
    return SlicedFile(kind='gcode', plates=[Plate(index=1, seconds=seconds, filaments=fils)])


# ---------------------------------------------------------------------------
# matching to inventory

def _norm(s):
    return re.sub(r'\s+', ' ', str(s or '').lower().replace('_', ' ')).strip()


def _material_name(f):
    m = getattr(f, 'material_type', None)
    return _norm(m.name if m is not None and m.name else (f.material or ''))


def _rgb(hex_):
    h = normalize_hex(hex_)
    if not h:
        return None
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def colour_distance(a, b):
    ra, rb = _rgb(a), _rgb(b)
    if ra is None or rb is None:
        return float('inf')
    return sum((x - y) ** 2 for x, y in zip(ra, rb)) ** 0.5


def match_filament(use, filaments):
    """Best inventory colour for a FilamentUse → (Filament or None, quality) where
    quality is 'exact' (material type matches), 'similar' (one name contains the
    other, e.g. "PLA" vs "PLA Matte"), 'colour' (no type match — nearest colour of
    anything) or None (no inventory)."""
    filaments = list(filaments)
    if not filaments:
        return None, None
    t = _norm(use.type)
    s = _norm(use.settings_id)
    candidates, quality = None, None

    if s:
        # The profile name often says more than the type ("Bambu PLA Matte @BBL X2D"
        # has type "PLA"); prefer the longest material name found in it as a word.
        hits = []
        for f in filaments:
            name = _material_name(f)
            if name and re.search(r'(?<![a-z0-9])' + re.escape(name) + r'(?![a-z0-9])', s):
                hits.append(f)
        if hits and t:
            hits = [f for f in hits if t in _material_name(f) or _material_name(f) in t] or hits
        if hits:
            longest = max(len(_material_name(f)) for f in hits)
            candidates = [f for f in hits if len(_material_name(f)) == longest]
            quality = 'exact'
    if candidates is None and t:
        exact = [f for f in filaments if _material_name(f) == t]
        if exact:
            candidates, quality = exact, 'exact'
        else:
            similar = [f for f in filaments
                       if _material_name(f) and (t in _material_name(f) or _material_name(f) in t)]
            if similar:
                candidates, quality = similar, 'similar'
    if candidates is None:
        candidates, quality = filaments, 'colour'

    if use.color_hex:
        best = min(candidates, key=lambda f: (colour_distance(use.color_hex, f.swatch), f.id or 0))
    else:
        best = min(candidates, key=lambda f: f.id or 0)
    return best, quality


# ---------------------------------------------------------------------------
# turning plates into line items

def default_description(filename, plate, plate_count=1):
    base = re.sub(r'(?i)(\.gcode)?\.3mf$|\.gcode$', '', (filename or '').strip()) or 'Sliced print'
    base = base[:120]
    label = plate.name or (f'plate {plate.index}' if plate_count > 1 or plate.index > 1 else '')
    return f'{base} — {label}' if label else base


def plan_lines(plate, description, filament_for_slot):
    """Line items for one plate: one per filament used. The plate's print time goes
    on the first line only so a multi-colour plate isn't billed for time twice.

    filament_for_slot(FilamentUse) → Filament or None. Returns a list of dicts with
    description / weight_g / print_time_hours / filament.
    """
    lines = []
    multi = len(plate.filaments) > 1
    hours = round(plate.print_hours, 2)
    for i, use in enumerate(plate.filaments):
        fil = filament_for_slot(use)
        desc = description
        if multi:
            colour = (fil.color or fil.name) if fil else (use.type or f'filament {use.slot}')
            desc = f'{description} ({colour})'
        lines.append({
            'description': desc[:200],
            'weight_g': round(use.grams, 2),
            'print_time_hours': hours if i == 0 else 0.0,
            'filament': fil,
        })
    if not lines and hours > 0:
        lines.append({'description': description[:200], 'weight_g': 0.0,
                      'print_time_hours': hours, 'filament': None})
    return lines
