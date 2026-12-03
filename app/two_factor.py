"""Second-factor checks for dashboard sign-in: TOTP codes and one-time recovery codes.

Recovery codes are 10 random base32 characters (50 bits), shown once as ``xxxxx-xxxxx``.
Only a SHA-256 hash is stored — with that much entropy a slow password hash isn't
needed, and lookups stay fast. Each code works once (``used_at`` is set).
"""
import hashlib
import secrets
from datetime import datetime

import pyotp

from app import db
from app.models import TwoFactorRecoveryCode

RECOVERY_CODE_COUNT = 8
_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'  # no 0/o, 1/l/i look-alikes


def _normalise(code):
    return ''.join(ch for ch in (code or '').lower() if ch.isalnum())


def _hash(code):
    return hashlib.sha256(_normalise(code).encode('utf-8')).hexdigest()


def generate_recovery_codes(user):
    """Replace the user's recovery codes with a fresh set; returns the plain codes
    (caller commits)."""
    TwoFactorRecoveryCode.query.filter_by(user_id=user.id).delete()
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = ''.join(secrets.choice(_ALPHABET) for _ in range(10))
        codes.append(f'{raw[:5]}-{raw[5:]}')
        db.session.add(TwoFactorRecoveryCode(user_id=user.id, code_hash=_hash(raw)))
    return codes


def remaining_recovery_codes(user):
    return TwoFactorRecoveryCode.query.filter_by(user_id=user.id, used_at=None).count()


def delete_recovery_codes(user_id):
    TwoFactorRecoveryCode.query.filter_by(user_id=user_id).delete()


def use_recovery_code(user, code):
    """True (and marks the code used) if ``code`` is one of the user's unused codes."""
    if len(_normalise(code)) != 10:
        return False
    row = TwoFactorRecoveryCode.query.filter_by(user_id=user.id, code_hash=_hash(code), used_at=None).first()
    if not row:
        return False
    row.used_at = datetime.utcnow()
    db.session.commit()
    return True


def verify_totp(user, code):
    code = (code or '').strip().replace(' ', '')
    if not user.totp_secret or not code.isdigit() or len(code) != 6:
        return False
    return pyotp.TOTP(user.totp_secret).verify(code, valid_window=1)


def verify_second_factor(user, code):
    """Returns 'totp', 'recovery', or None."""
    if verify_totp(user, code):
        return 'totp'
    if use_recovery_code(user, code):
        return 'recovery'
    return None
