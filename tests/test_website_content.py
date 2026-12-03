import os
import tempfile
from datetime import date, datetime, timedelta

import pytest

from app import create_app, db
from app.models import BusinessSettings, User, FeedbackSurvey, Review, FaqItem, HomePageContent


@pytest.fixture()
def app():
    db_fd, db_path = tempfile.mkstemp()
    os.close(db_fd)
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}'})
    with app.app_context():
        db.create_all()
        db.session.add(BusinessSettings(name='Acme 3D'))
        user = User(username='admin', email='admin@example.com')
        user.set_password('password123')
        db.session.add(user)
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()
    os.remove(db_path)


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        c.post('/dash/auth/login', data={'username': 'admin', 'password': 'password123'})
        yield c


@pytest.fixture()
def public(app):
    # Not used as a context manager: two nested `with test_client()` blocks
    # would fight over the preserved request context.
    return app.test_client()


def _review(**kw):
    defaults = dict(author_name='Jordan Lee', text='Great service', rating=5, source='Google',
                    review_date=date(2026, 3, 14), published=True)
    defaults.update(kw)
    r = Review(**defaults)
    db.session.add(r)
    db.session.commit()
    return r.id


def _survey(name='Mia Louise Chen', rating=5, comments='Lovely prints', ok=True, featured=True, when=None):
    s = FeedbackSurvey(respondent_name=name, rating=rating, comments=comments, testimonial_ok=ok,
                       featured=featured, responded_at=when or datetime.utcnow())
    db.session.add(s)
    db.session.commit()
    return s.id


# --- Manual reviews: dashboard CRUD ------------------------------------------------

def test_add_edit_publish_feature_delete_review(client, public):
    resp = client.post('/dash/website/reviews/new', data={
        'author_name': 'Priya Natarajan', 'text': 'Printed my <b>bracket</b> overnight',
        'rating': '4', 'source': 'Facebook', 'review_date': '2026-05-02'})
    assert resp.status_code == 302
    with client.application.app_context():
        r = Review.query.one()
        rid = r.id
        assert (r.author_name, r.rating, r.source, r.review_date) == ('Priya Natarajan', 4, 'Facebook', date(2026, 5, 2))
        assert not r.published and not r.featured  # checkboxes unticked

    assert b'overnight' not in public.get('/').data
    client.post(f'/dash/website/reviews/{rid}/publish')
    home = public.get('/').get_data(as_text=True)
    # Manual reviews show the name exactly as typed, with source and date; text is escaped.
    assert 'Priya Natarajan' in home and 'via Facebook' in home and '2 May 2026' in home
    assert '&lt;b&gt;bracket&lt;/b&gt;' in home and '<b>bracket</b>' not in home

    client.post(f'/dash/website/reviews/{rid}/edit', data={
        'author_name': 'Priya N.', 'text': 'Updated text', 'rating': '5', 'source': '', 'review_date': ''})
    with client.application.app_context():
        r = db.session.get(Review, rid)
        assert (r.author_name, r.text, r.rating, r.source, r.review_date) == ('Priya N.', 'Updated text', 5, None, None)

    client.post(f'/dash/website/reviews/{rid}/feature')
    with client.application.app_context():
        assert db.session.get(Review, rid).featured
    client.post(f'/dash/website/reviews/{rid}/publish')
    assert b'Updated text' not in public.get('/').data

    client.post(f'/dash/website/reviews/{rid}/delete')
    with client.application.app_context():
        assert Review.query.count() == 0


def test_review_validation(client):
    client.post('/dash/website/reviews/new', data={'author_name': '', 'text': 'x'})
    client.post('/dash/website/reviews/new', data={'author_name': 'A', 'text': 'x', 'review_date': 'nope'})
    client.post('/dash/website/reviews/new', data={'author_name': 'A', 'text': 'x', 'rating': '9'})
    with client.application.app_context():
        assert [r.rating for r in Review.query.all()] == [None]  # only the last one saved, rating dropped


def test_website_dashboard_requires_login(public):
    assert public.get('/dash/website/').status_code == 302
    assert public.post('/dash/website/reviews/new', data={'author_name': 'A', 'text': 'b'}).status_code in (302, 400)
    with public.application.app_context():
        assert Review.query.count() == 0


def test_review_reorder_and_reset(client):
    with client.application.app_context():
        old = _review(author_name='Old', review_date=date(2025, 1, 1))
        new = _review(author_name='New', review_date=date(2026, 1, 1))
    from app.testimonials import all_public_reviews
    with client.application.app_context():
        assert [r.name for r in all_public_reviews()] == ['New', 'Old']
    client.post(f'/dash/website/reviews/{old}/move/up')
    with client.application.app_context():
        assert [r.name for r in all_public_reviews()] == ['Old', 'New']
    client.post('/dash/website/reviews/reset-order')
    with client.application.app_context():
        assert [r.name for r in all_public_reviews()] == ['New', 'Old']
    assert new


# --- Merged public list, privacy, average ------------------------------------------

def test_merged_list_newest_first_and_survey_privacy(client, public):
    with client.application.app_context():
        _survey(name='Mia Louise Chen', comments='Survey words', when=datetime(2026, 6, 1))
        _review(author_name='Jordan Lee', text='Manual words', review_date=date(2026, 7, 1))
        _review(author_name='Older Person', text='Older words', review_date=date(2025, 7, 1))
        _survey(name='No Consent', comments='Secret', ok=False)
        _review(author_name='Hidden', text='Unpublished words', published=False)
    page = public.get('/reviews').get_data(as_text=True)
    assert page.index('Manual words') < page.index('Survey words') < page.index('Older words')
    assert 'Mia C.' in page and 'Mia Louise Chen' not in page and 'Verified customer' in page
    assert 'Jordan Lee' in page and 'via Google' in page
    assert 'Secret' not in page and 'Unpublished words' not in page


def test_home_shows_featured_first_and_see_all_link(client, public):
    with client.application.app_context():
        for i in range(8):
            _review(author_name=f'Person {i}', text=f'Review number {i}', review_date=date(2026, 1, 1) + timedelta(days=i))
        _review(author_name='Star', text='Featured oldie', featured=True, review_date=date(2020, 1, 1))
    home = public.get('/').get_data(as_text=True)
    assert 'Featured oldie' in home
    assert home.count('class="pub-testimonial"') == 6
    assert 'See all reviews (9)' in home
    about = public.get('/about').get_data(as_text=True)
    assert about.count('class="pub-testimonial"') == 3 and 'See all reviews (9)' in about


def test_average_uses_both_sources(client, public):
    with client.application.app_context():
        _survey(rating=5)
        _review(rating=3)
    assert b'average from' not in public.get('/').data
    with client.application.app_context():
        _review(rating=1, published=False)  # unpublished doesn't count
    assert b'average from' not in public.get('/').data
    with client.application.app_context():
        _review(rating=4)
    assert b'<strong>4.0</strong> average from 3 customer reviews' in public.get('/').data


def test_reviews_pagination(client, public):
    with client.application.app_context():
        for i in range(30):
            _review(author_name=f'P{i}', text=f'Text {i:02d}', review_date=date(2026, 1, 1) + timedelta(days=i))
    p1 = public.get('/reviews').get_data(as_text=True)
    assert p1.count('class="pub-testimonial"') == 24 and 'Page 1 of 2' in p1 and 'Text 29' in p1
    p2 = public.get('/reviews?page=2').get_data(as_text=True)
    assert p2.count('class="pub-testimonial"') == 6 and 'Text 00' in p2
    assert public.get('/reviews?page=3').status_code == 404


def test_reviews_page_empty(public):
    resp = public.get('/reviews')
    assert resp.status_code == 200 and b'No reviews yet' in resp.data


# --- FAQ ---------------------------------------------------------------------------

def test_faq_crud_and_public_page(client, public):
    client.post('/dash/website/faq/new', data={'question': 'What files?', 'answer': 'STL and **3MF**', 'published': 'on'})
    client.post('/dash/website/faq/new', data={'question': 'How long?', 'answer': 'A few days', 'published': 'on'})
    client.post('/dash/website/faq/new', data={'question': 'Draft q', 'answer': 'Not yet'})
    with client.application.app_context():
        ids = [f.id for f in FaqItem.query.order_by(FaqItem.sort_order).all()]
    page = public.get('/faq').get_data(as_text=True)
    assert '<details' in page and '<strong>3MF</strong>' in page
    assert page.index('What files?') < page.index('How long?') and 'Draft q' not in page

    client.post(f'/dash/website/faq/{ids[1]}/move/up')
    page = public.get('/faq').get_data(as_text=True)
    assert page.index('How long?') < page.index('What files?')

    client.post(f'/dash/website/faq/{ids[0]}/edit', data={'question': 'Which files?', 'answer': '<script>x</script>'})
    page = public.get('/faq').get_data(as_text=True)
    assert 'Which files?' in page and '<script>x</script>' not in page

    client.post(f'/dash/website/faq/{ids[2]}/publish')
    assert b'Draft q' in public.get('/faq').data
    client.post(f'/dash/website/faq/{ids[2]}/delete')
    with client.application.app_context():
        assert FaqItem.query.count() == 2


def test_home_faq_block_limited_and_toggle(client, public):
    with client.application.app_context():
        for i in range(6):
            db.session.add(FaqItem(question=f'Question {i}?', answer='Yes', sort_order=i, published=True))
        db.session.commit()
    home = public.get('/').get_data(as_text=True)
    assert 'Common questions' in home and 'Question 3?' in home and 'Question 4?' not in home
    client.post('/dash/website/home', data={'show_reviews': 'on'})
    assert b'Common questions' not in public.get('/').data


# --- Home page wording ---------------------------------------------------------------

DEFAULT_SNIPPETS = [
    'Taking new orders', 'Custom 3D printing, <em>done right.</em>',
    'Send us your model — or tell us what you need designed',
    'Quote before we print', 'Design help available', 'Notified when it&#39;s done',
    'Submit your order', 'We quote it', 'We print &amp; let you know',
    'no surprises', 'moment it&#39;s finished',
]


def test_home_defaults_unchanged_when_blank(client, public):
    home = public.get('/').get_data(as_text=True)
    for s in DEFAULT_SNIPPETS:
        assert s in home, s
    # Saving an all-blank form keeps the built-in wording.
    client.post('/dash/website/home', data={'show_reviews': 'on', 'show_faq': 'on'})
    home = public.get('/').get_data(as_text=True)
    for s in DEFAULT_SNIPPETS:
        assert s in home, s


def test_home_custom_text(client, public):
    client.post('/dash/website/home', data={
        'hero_eyebrow': 'Back from holidays', 'hero_headline': 'Prints for <makers>', 'hero_highlight': 'fast',
        'hero_intro': 'We print things.', 'trust_2': 'Local pickup',
        'step_1_title': 'Send a file', 'step_3_text': 'We email you.', 'show_reviews': 'on', 'show_faq': 'on'})
    home = public.get('/').get_data(as_text=True)
    assert 'Back from holidays' in home and 'Prints for &lt;makers&gt; <em>fast</em>' in home
    assert 'We print things.' in home and 'Local pickup' in home and 'Send a file' in home and 'We email you.' in home
    # Untouched fields keep their defaults.
    assert 'Quote before we print' in home and 'We quote it' in home
    with client.application.app_context():
        assert HomePageContent.query.count() == 1

    # A custom headline with no highlight shows no highlight at all.
    client.post('/dash/website/home', data={'hero_headline': 'Just a headline'})
    home = public.get('/').get_data(as_text=True)
    assert '<h1>Just a headline</h1>' in home and 'done right.' not in home


def test_home_reviews_toggle(client, public):
    with client.application.app_context():
        _review(text='Toggle me')
    assert b'Toggle me' in public.get('/').data
    client.post('/dash/website/home', data={'show_faq': 'on'})
    assert b'Toggle me' not in public.get('/').data
    assert b'Toggle me' in public.get('/reviews').data


# --- Nav / footer links ------------------------------------------------------------

def test_nav_links_only_when_content_exists(client, public):
    home = public.get('/').get_data(as_text=True)
    assert 'href="/reviews"' not in home and 'href="/faq"' not in home
    with client.application.app_context():
        _review(published=False)
        db.session.add(FaqItem(question='Q?', answer='A', published=False))
        db.session.commit()
    home = public.get('/').get_data(as_text=True)
    assert 'href="/reviews"' not in home and 'href="/faq"' not in home
    with client.application.app_context():
        _review()
        db.session.add(FaqItem(question='Q2?', answer='A', published=True))
        db.session.commit()
    home = public.get('/about').get_data(as_text=True)
    assert 'href="/reviews"' in home and 'href="/faq"' in home


def test_reviews_link_appears_for_survey_only(client, public):
    with client.application.app_context():
        _survey(ok=False)
    assert b'href="/reviews"' not in public.get('/').data
    with client.application.app_context():
        _survey(ok=True)
    assert b'href="/reviews"' in public.get('/').data


# --- Dashboard pages render ----------------------------------------------------------

@pytest.mark.parametrize('mobile', ['0', '1'])
def test_dashboard_tabs_render(client, mobile):
    with client.application.app_context():
        _review(author_name='Shown <i>Name</i>')
        db.session.add(FaqItem(question='Rendered?', answer='**Yes**', published=True))
        db.session.commit()
    for tab in ('home', 'reviews', 'faq'):
        resp = client.get(f'/dash/website/?tab={tab}&mobile={mobile}')
        assert resp.status_code == 200, tab
        html = resp.get_data(as_text=True)
        assert ('m-subtabs' in html) == (mobile == '1')
        if tab == 'reviews':
            assert 'Shown &lt;i&gt;Name&lt;/i&gt;' in html
        if tab == 'faq':
            assert '<strong>Yes</strong>' in html
        if tab == 'home':
            assert 'placeholder="Taking new orders"' in html
    nav = client.get('/dash/website/?mobile=' + mobile).get_data(as_text=True)
    assert 'href="/dash/website/"' in nav
