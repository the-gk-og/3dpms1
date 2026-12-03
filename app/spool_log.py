"""Spool quick log — what the QR label on a spool opens on a phone.

Three ways to change a spool's remaining filament, each logged as a SpoolUsage row:
log grams used (optionally against a job), set remaining from a scale reading
(gross weight minus the empty-spool weight), or mark it empty.
"""
from app import db
from app.models import SpoolUsage

DEFAULT_EMPTY_SPOOL_G = 250.0


def default_tare_g(settings=None):
    """The business-wide empty-spool weight (BusinessSettings.empty_spool_weight_g)."""
    default = getattr(settings, 'empty_spool_weight_g', None) if settings is not None else None
    return default if default is not None and default >= 0 else DEFAULT_EMPTY_SPOOL_G


def spool_tare_g(spool, settings=None):
    """Empty-spool weight for a spool: its own tare if set, else the business default."""
    if spool.tare_weight_g is not None and spool.tare_weight_g >= 0:
        return spool.tare_weight_g
    return default_tare_g(settings)


def _record(spool, kind, grams, job=None, note=None):
    entry = SpoolUsage(spool_id=spool.id, kind=kind, grams=round(grams, 2),
                       job_id=job.id if job is not None else None,
                       remaining_after_g=spool.weight_remaining_g, note=(note or '')[:300] or None)
    db.session.add(entry)
    return entry


def log_usage(spool, grams, job=None, note=None):
    """Take ``grams`` off this spool (never below zero). Returns the SpoolUsage, or
    None when grams isn't positive. Caller commits."""
    grams = float(grams or 0)
    if grams <= 0:
        return None
    take = round(min(spool.weight_remaining_g, grams), 2)
    spool.weight_remaining_g = round(spool.weight_remaining_g - take, 2)
    if take < grams:
        extra = f'only {take:g}g was left on the spool'
        note = f'{note} ({extra})' if note else extra.capitalize()
    return _record(spool, 'usage', take, job=job, note=note)


def set_remaining_from_weight(spool, gross_g, tare_g):
    """Set remaining filament from a scale reading of the whole spool. Returns the
    SpoolUsage (grams = how much came off since the last figure; negative if the
    scale found more). Caller commits."""
    remaining = round(max(0.0, float(gross_g) - float(tare_g)), 2)
    before = spool.weight_remaining_g
    spool.weight_remaining_g = remaining
    return _record(spool, 'weigh', before - remaining,
                   note=f'Weighed {float(gross_g):g}g − {float(tare_g):g}g empty spool')


def mark_empty(spool):
    """Mark the spool used up. Caller commits."""
    before = spool.weight_remaining_g
    spool.weight_remaining_g = 0.0
    return _record(spool, 'empty', before)
