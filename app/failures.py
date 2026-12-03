"""Failed prints: logging one takes the wasted filament off the spools and records
what it cost (grams × the colour's cost per kg, so per-colour pricing applies).
Aggregation for the reports page lives in app/reports.py (failure_report)."""
import json
from datetime import datetime

from app import db
from app.inventory import draw_from_spools, restore_usage
from app.models import FailedPrint, FilamentSpool, SpoolUsage

REASONS = [
    ('adhesion', 'Bed adhesion'),
    ('spaghetti', 'Spaghetti'),
    ('clog', 'Clog / under-extrusion'),
    ('layer_shift', 'Layer shift'),
    ('power_loss', 'Power loss'),
    ('other', 'Other'),
]
REASON_LABELS = dict(REASONS)


def waste_cost(grams, cost_per_kg):
    """Cost of wasted filament in dollars, to the cent."""
    return round(max(0.0, grams or 0.0) * max(0.0, cost_per_kg or 0.0) / 1000.0, 2)


def log_failed_print(grams=0.0, reason='other', notes=None, minutes_lost=0, job=None, printer=None,
                     filament=None, spool=None, failed_at=None):
    """Record a failed print and deduct its wasted filament. ``spool`` (if given)
    sets the colour and is drawn from first. The printer defaults to the job's.
    Returns (failed_print, shortfall_g). Caller commits."""
    if spool is not None:
        filament = spool.filament
    if printer is None and job is not None:
        printer = job.printer
    grams = round(max(0.0, float(grams or 0)), 2)
    cost_per_kg = (filament.cost_per_kg or 0.0) if filament is not None else 0.0
    usage, shortfall = draw_from_spools(filament, grams, spool=spool) if filament is not None else ([], 0.0)
    fp = FailedPrint(
        job_id=job.id if job is not None else None,
        printer_id=printer.id if printer is not None else None,
        filament_id=filament.id if filament is not None else None,
        filament_name=filament.name if filament is not None else None,
        reason=reason if reason in REASON_LABELS else 'other',
        notes=(notes or '').strip() or None,
        grams_wasted=grams, cost_per_kg=cost_per_kg, waste_cost=waste_cost(grams, cost_per_kg),
        minutes_lost=max(0, int(minutes_lost or 0)),
        usage=json.dumps(usage), failed_at=failed_at or datetime.utcnow(),
    )
    db.session.add(fp)
    db.session.flush()
    label = f'Failed print #{fp.id} ({REASON_LABELS[fp.reason].lower()})'
    for u in usage:
        s = FilamentSpool.query.get(u['spool_id'])
        db.session.add(SpoolUsage(spool_id=u['spool_id'], kind='failure', grams=u['grams'], job_id=fp.job_id,
                                  remaining_after_g=s.weight_remaining_g if s else None, note=label))
    return fp, shortfall


def delete_failed_print(fp):
    """Remove a failed-print entry and put its filament back on the spools.
    Returns grams restored. Caller commits."""
    usage = fp.usage_list
    restored = restore_usage(usage)
    for u in usage:
        s = FilamentSpool.query.get(u.get('spool_id'))
        if s is not None:
            db.session.add(SpoolUsage(spool_id=s.id, kind='restore', grams=-(u.get('grams') or 0),
                                      remaining_after_g=s.weight_remaining_g,
                                      note=f'Failed print #{fp.id} removed — filament put back'))
    db.session.delete(fp)
    return restored
