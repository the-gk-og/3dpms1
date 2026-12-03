"""Customer sign-in with the 6-digit code sent alongside the link, plus the friendlier
handling of expired sign-in forms."""
import re

from app.models import PortalLoginToken
from tests.test_portal import app_ctx, sent_mail, _link_from  # noqa: F401 (fixtures)
from tests.test_csrf_https import https_client, BASE, _csrf  # noqa: F401 (fixtures)


def _code_from(mail):
    m = re.search(r'Sign-in code: (\d{6})', mail['text'])
    assert m, mail['text']
    return m.group(1)


def _request_email(c, email='ava@example.com'):
    r = c.post('/account/sign-in', data={'email': email})
    assert r.status_code == 200
    assert b'Sign-in code' in r.data  # the code box is on the "check your email" page
    return r


def test_email_contains_code_and_code_signs_in(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        _request_email(c)
        mail = sent_mail[-1]
        code = _code_from(mail)
        assert code in mail['html']
        r = c.post('/account/sign-in/code', data={'code': f'{code[:3]} {code[3:]}'})
        assert r.status_code == 302 and r.headers['Location'].endswith('/account/')
        assert b'Ava' in c.get('/account/').data


def test_code_is_single_use_and_uses_up_the_link(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        _request_email(c)
        code, link = _code_from(sent_mail[-1]), _link_from(sent_mail[-1])
        assert c.post('/account/sign-in/code', data={'code': code}).status_code == 302
        c.post('/account/sign-out')
    with app_ctx.test_client() as c:
        _request_email(c, 'nobody-else@example.com')  # pending email for a fresh browser
        with c.session_transaction() as s:
            s['portal_pending_email'] = 'ava@example.com'
        r = c.post('/account/sign-in/code', data={'code': code})
        assert r.status_code == 200 and b"code didn" in r.data
        r = c.post(link)
        assert r.status_code == 302 and r.headers['Location'].endswith('/account/sign-in')


def test_wrong_codes_lock_out_the_code(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        _request_email(c)
        code = _code_from(sent_mail[-1])
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            r = c.post('/account/sign-in/code', data={'code': wrong})
            assert r.status_code == 200 and b"code didn" in r.data
        r = c.post('/account/sign-in/code', data={'code': code})
        assert r.status_code == 200 and b"code didn" in r.data
    with app_ctx.app_context():
        assert PortalLoginToken.query.one().code_attempts >= 5


def test_code_needs_an_email_first(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        r = c.post('/account/sign-in/code', data={'code': '123456'})
        assert r.status_code == 302 and r.headers['Location'].endswith('/account/sign-in')


def test_unknown_email_looks_the_same_and_code_fails_quietly(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        r = _request_email(c, 'stranger@example.com')
        assert not sent_mail
        r = c.post('/account/sign-in/code', data={'code': '123456'})
        assert r.status_code == 200 and b"code didn" in r.data


def test_codes_are_stored_hashed(app_ctx, sent_mail):
    with app_ctx.test_client() as c:
        _request_email(c)
        code = _code_from(sent_mail[-1])
    with app_ctx.app_context():
        token = PortalLoginToken.query.one()
        assert token.code_hash and code not in token.code_hash


def test_expired_verify_form_reloads_instead_of_error_page(https_client):
    c = https_client
    page = c.get('/account/sign-in', base_url=BASE)
    c.post('/account/sign-in', base_url=BASE, headers={'Referer': BASE + '/account/sign-in'},
           data={'email': 'ava@example.com', 'csrf_token': _csrf(page.get_data(as_text=True))})
    link = re.search(r'/account/verify/[A-Za-z0-9_\-]+', c.sent[-1]).group(0)
    # A stale form: wrong CSRF token. The customer is sent back to the same link...
    r = c.post(link, base_url=BASE, headers={'Referer': BASE + '/'}, data={'csrf_token': 'stale'})
    assert r.status_code == 302 and r.headers['Location'].endswith(link)
    # ...which still works, because a failed POST doesn't use it up.
    page = c.get(link, base_url=BASE)
    assert b'needed a refresh' in page.data
    r = c.post(link, base_url=BASE, headers={'Referer': BASE + '/'},
               data={'csrf_token': _csrf(page.get_data(as_text=True))})
    assert r.status_code == 302 and r.headers['Location'].endswith('/account/')


def test_code_form_works_with_csrf_on(https_client):
    c = https_client
    page = c.get('/account/sign-in', base_url=BASE)
    sent_page = c.post('/account/sign-in', base_url=BASE, headers={'Referer': BASE + '/account/sign-in'},
                       data={'email': 'ava@example.com', 'csrf_token': _csrf(page.get_data(as_text=True))})
    code = re.search(r'Sign-in code: (\d{6})', c.sent[-1]).group(1)
    r = c.post('/account/sign-in/code', base_url=BASE, headers={'Referer': BASE + '/account/sign-in'},
               data={'code': code, 'csrf_token': _csrf(sent_page.get_data(as_text=True))})
    assert r.status_code == 302 and r.headers['Location'].endswith('/account/')
