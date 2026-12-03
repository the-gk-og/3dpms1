"""Customer reviews for the public site.

Two sources are merged into one list:

* Feedback survey responses. One only appears publicly when the customer ticked
  "OK to quote this publicly" (testimonial_ok) AND staff chose to feature it — and
  it's dropped again automatically if either of those is ever turned off. The name
  is always shortened to "First L." (FeedbackSurvey.public_name).
* Reviews staff typed in by hand (models.Review), e.g. copied from Google. Shown
  once published, with the name exactly as entered.

Ordering: manually ordered reviews (Review.sort_order set) first, then everything
else newest first. Lists for the home/About strips put featured reviews first.
"""
from dataclasses import dataclass
from datetime import date as _date, datetime
from typing import Optional

from app.models import FeedbackSurvey, Review

# Don't advertise an average until there are enough responses for it to mean something.
MIN_REVIEWS_FOR_AVERAGE = 3


@dataclass
class PublicReview:
    kind: str                 # 'survey' | 'manual'
    id: int
    name: str
    text: str
    rating: Optional[int]
    source: Optional[str]     # "Google" etc.; None for survey responses
    date: Optional[_date]
    featured: bool
    sort_order: Optional[int]

    @property
    def verified(self):
        return self.kind == 'survey'

    @property
    def date_label(self):
        return f'{self.date.day} {self.date:%b %Y}' if self.date else ''


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value


def _survey_reviews():
    rows = (FeedbackSurvey.query
            .filter(FeedbackSurvey.featured.is_(True),
                    FeedbackSurvey.testimonial_ok.is_(True),
                    FeedbackSurvey.responded_at.isnot(None),
                    FeedbackSurvey.comments.isnot(None))
            .all())
    return [PublicReview('survey', s.id, s.public_name, s.comments.strip(), s.rating, None,
                         _as_date(s.responded_at), True, None)
            for s in rows if (s.comments or '').strip()]


def _manual_reviews():
    rows = Review.query.filter(Review.published.is_(True)).all()
    return [PublicReview('manual', r.id, (r.author_name or '').strip() or 'Customer', r.text.strip(),
                         r.rating, (r.source or '').strip() or None,
                         r.review_date or _as_date(r.created_at), bool(r.featured), r.sort_order)
            for r in rows if (r.text or '').strip()]


def _sort_key(r):
    manual = r.sort_order is not None
    # Manually ordered first (by position), then newest first.
    return (0 if manual else 1, r.sort_order if manual else 0,
            -(r.date.toordinal() if r.date else 0), -r.id)


def all_public_reviews():
    """Every review that may be shown publicly, in display order."""
    return sorted(_survey_reviews() + _manual_reviews(), key=_sort_key)


def public_testimonials(limit=6):
    """Up to `limit` reviews for a home/About strip — featured ones first."""
    reviews = all_public_reviews()
    featured = [r for r in reviews if r.featured]
    rest = [r for r in reviews if not r.featured]
    return (featured + rest)[:limit]


def public_review_count():
    return len(all_public_reviews())


def rating_summary():
    """(average, count) over every rated survey response plus every published,
    rated manual review — or None if there are too few to mean anything."""
    ratings = [r for (r,) in FeedbackSurvey.query
               .with_entities(FeedbackSurvey.rating)
               .filter(FeedbackSurvey.rating.isnot(None)).all()]
    ratings += [r for (r,) in Review.query.with_entities(Review.rating)
                .filter(Review.published.is_(True), Review.rating.isnot(None)).all()]
    if len(ratings) < MIN_REVIEWS_FOR_AVERAGE:
        return None
    return round(sum(ratings) / len(ratings), 1), len(ratings)
