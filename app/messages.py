"""Order message threads between the shop and a customer.

A thread belongs to one order pipeline (Request → Quote → Job / Invoice). Each
OrderMessage stores the ids of whichever of those records existed when it was
written; reading a thread ORs them together, so a message sent while the order was
still a request stays visible once it becomes a job, and vice versa.

Where it appears:
- Staff: job, request, quote and invoice detail pages (reply form), plus the
  /dash/messages inbox and an unread badge in the sidebar.
- Customer: the portal order page (/account/orders/<id>) and the public /track page
  after the customer has verified the reference number + email/phone there. That
  verification is remembered in the signed session for TRACK_ACCESS_TTL so the reply
  form can post back without asking again.

Emails: the owner is emailed about new customer messages (owner event
'customer_message', switchable in Settings → Email). The customer is emailed about
owner replies only when the reply box's "Email the customer" is ticked, which
defaults to on only when they opted into order updates (notify_me).
"""
import time
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_

from app import db, limiter
from app.models import Invoice, Job, OrderMessage, Quote, Request

messages_bp = Blueprint('messages', __name__)

MAX_BODY = 4000
TRACK_ACCESS_KEY = 'track_access'
TRACK_ACCESS_TTL = 2 * 60 * 60  # seconds


# --- Pipelines ---------------------------------------------------------------------

class Pipeline:
    """Every record in one order's chain, resolved from any one of them."""

    def __init__(self, request=None, quote=None, job=None, invoice=None):
        if job is not None and quote is None:
            quote = job.quote or (job.invoice.quote if job.invoice else None)
        if invoice is not None and quote is None:
            quote = invoice.quote
        if quote is not None and request is None:
            request = Request.query.filter_by(quote_id=quote.id).first()
        if request is not None and quote is None:
            quote = request.quote

        jobs, invoices = [], []

        def _add(lst, rec):
            if rec is not None and rec not in lst:
                lst.append(rec)

        if quote is not None:
            for j in quote.jobs:
                _add(jobs, j)
            for inv in quote.invoices:
                _add(invoices, inv)
        _add(jobs, job)
        _add(invoices, invoice)
        if job is not None:
            _add(invoices, job.invoice)
        for inv in list(invoices):
            for j in inv.jobs:
                _add(jobs, j)

        self.request, self.quote, self.jobs, self.invoices = request, quote, jobs, invoices

    @property
    def records(self):
        return [r for r in [self.request, self.quote, *self.jobs, *self.invoices] if r is not None]

    @property
    def client(self):
        for rec in self.records:
            if rec.client is not None:
                return rec.client
        return None

    @property
    def reference(self):
        for rec in self.records:
            if getattr(rec, 'client_number', None):
                return rec.client_number
        return ''

    @property
    def title(self):
        if self.jobs:
            return self.jobs[0].title
        if self.request is not None:
            return self.request.title
        return f'Order {self.reference}'

    @property
    def customer_wants_email(self):
        """True if the customer opted into order updates anywhere in the chain."""
        return any(getattr(rec, 'notify_me', False) for rec in self.records)

    def _filter(self):
        clauses = []
        if self.request is not None:
            clauses.append(OrderMessage.request_id == self.request.id)
        if self.quote is not None:
            clauses.append(OrderMessage.quote_id == self.quote.id)
        if self.jobs:
            clauses.append(OrderMessage.job_id.in_([j.id for j in self.jobs]))
        if self.invoices:
            clauses.append(OrderMessage.invoice_id.in_([i.id for i in self.invoices]))
        return or_(*clauses) if clauses else None

    def messages(self):
        flt = self._filter()
        if flt is None:
            return []
        return OrderMessage.query.filter(flt).order_by(OrderMessage.created_at, OrderMessage.id).all()

    def owner_url(self):
        if self.jobs:
            return url_for('main.job_detail', job_id=self.jobs[0].id)
        if self.request is not None:
            return url_for('main.request_detail', request_id=self.request.id)
        if self.quote is not None:
            return url_for('main.quote_detail', quote_id=self.quote.id)
        if self.invoices:
            return url_for('main.invoice_detail', invoice_id=self.invoices[0].id)
        return url_for('messages.inbox')

    def post(self, author, body, via, author_name=None):
        client = self.client
        msg = OrderMessage(
            request_id=self.request.id if self.request is not None else None,
            quote_id=self.quote.id if self.quote is not None else None,
            job_id=self.jobs[0].id if self.jobs else None,
            invoice_id=self.invoices[0].id if self.invoices else None,
            client_id=client.id if client else None,
            author=author, author_name=author_name, body=body, via=via,
        )
        now = datetime.utcnow()
        # Your own message counts as read on your side.
        if author == 'owner':
            msg.read_by_owner_at = now
        else:
            msg.read_by_customer_at = now
        db.session.add(msg)
        db.session.commit()
        return msg


def pipeline_for_message(msg):
    return Pipeline(
        request=Request.query.get(msg.request_id) if msg.request_id else None,
        quote=Quote.query.get(msg.quote_id) if msg.quote_id else None,
        job=Job.query.get(msg.job_id) if msg.job_id else None,
        invoice=Invoice.query.get(msg.invoice_id) if msg.invoice_id else None,
    )


def _mark_read(messages, side):
    """Stamp the other side's unread messages as read by `side` ('owner'|'customer')."""
    now = datetime.utcnow()
    changed = False
    for m in messages:
        if side == 'owner' and m.from_customer and not m.read_by_owner_at:
            m.read_by_owner_at = now
            changed = True
        elif side == 'customer' and not m.from_customer and not m.read_by_customer_at:
            m.read_by_customer_at = now
            changed = True
    if changed:
        db.session.commit()


def _clean_body(raw):
    body = (raw or '').replace('\r\n', '\n').strip()
    return body[:MAX_BODY]


def unread_owner_count():
    return OrderMessage.query.filter(
        OrderMessage.author == 'customer', OrderMessage.read_by_owner_at.is_(None)).count()


# --- Emails ------------------------------------------------------------------------

def _notify_owner(business, pipeline, msg):
    from app.helpers import notify_admin_new_submission, _email_shell, _esc, _email_button, html_to_text
    name = msg.author_name or (pipeline.client.name if pipeline.client else 'A customer')
    link = url_for('messages.open_thread', message_id=msg.id, _external=True)
    body = (
        f'<h2 style="margin:0 0 16px;color:#111827;">New message about {_esc(pipeline.reference)}</h2>'
        f'<p><strong>{_esc(name)}</strong> wrote:</p>'
        '<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;'
        f'white-space:pre-wrap;">{_esc(msg.body)}</div>'
        f'{_email_button(link, "Reply in dashboard")}'
    )
    html_body = _email_shell(business, f'New message from {name}', body)
    try:
        notify_admin_new_submission(
            business, f'New message from {name} — {pipeline.reference}',
            html_to_text(html_body), html_body=html_body, event='customer_message')
    except Exception:
        pass  # best effort: never lose the customer's message over SMTP


def _customer_link(pipeline, business):
    if business.portal_enabled and pipeline.request is not None:
        return url_for('portal.order_detail', order_id=pipeline.request.id, _external=True)
    return url_for('public.track_order', _external=True)


def send_customer_reply_email(business, pipeline, msg):
    """Email the customer the owner's reply. Raises like send_plain_email."""
    from app.helpers import send_plain_email, _email_shell, _esc, _email_button, html_to_text
    client = pipeline.client
    if not client or not client.email:
        return False
    body = (
        f'<h2 style="margin:0 0 16px;color:#111827;">New message about your order</h2>'
        f'<p>Hi {_esc(client.name or "there")},</p>'
        f'<p>{_esc(business.name or "We")} replied about order <strong>{_esc(pipeline.reference)}</strong>:</p>'
        '<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:14px 16px;'
        f'white-space:pre-wrap;">{_esc(msg.body)}</div>'
        f'{_email_button(_customer_link(pipeline, business), "View and reply")}'
    )
    html_body = _email_shell(business, f'New message about order {pipeline.reference}', body)
    subject = f'Re: your order {pipeline.reference} — {business.name or ""}'.strip(' —')
    send_plain_email(business, client.email, subject, html_to_text(html_body), html_body=html_body)
    return True


# --- Owner side --------------------------------------------------------------------

_OWNER_KINDS = {'request': Request, 'quote': Quote, 'job': Job, 'invoice': Invoice}


@messages_bp.route('/dash/messages')
@login_required
def inbox():
    from app.helpers import render_template
    recent = OrderMessage.query.order_by(OrderMessage.created_at.desc()).limit(300).all()
    threads, seen = [], {}
    for m in recent:
        key = (('r', m.request_id) if m.request_id else ('q', m.quote_id) if m.quote_id
               else ('j', m.job_id) if m.job_id else ('i', m.invoice_id))
        if key in seen:
            t = seen[key]
        else:
            t = {'latest': m, 'unread': 0, 'count': 0, 'pipeline': pipeline_for_message(m)}
            seen[key] = t
            threads.append(t)
        t['count'] += 1
        if m.from_customer and not m.read_by_owner_at:
            t['unread'] += 1
    return render_template('messages_inbox.html', threads=threads)


@messages_bp.route('/dash/messages/<int:message_id>')
@login_required
def open_thread(message_id):
    msg = OrderMessage.query.get_or_404(message_id)
    return redirect(pipeline_for_message(msg).owner_url() + '#messages')


@messages_bp.route('/dash/messages/reply/<kind>/<int:record_id>', methods=['POST'])
@login_required
def owner_reply(kind, record_id):
    from app.helpers import get_business_settings, EmailNotConfiguredError
    model = _OWNER_KINDS.get(kind)
    if model is None:
        abort(404)
    record = model.query.get_or_404(record_id)
    pipeline = Pipeline(**{kind: record})
    back = request.form.get('next') or pipeline.owner_url()
    if not back.startswith('/') or back.startswith('//'):
        back = pipeline.owner_url()
    body = _clean_body(request.form.get('body'))
    if not body:
        flash('Write a message first.')
        return redirect(back + '#messages')
    msg = pipeline.post('owner', body, 'dashboard', author_name=getattr(current_user, 'username', None))
    _mark_read(pipeline.messages(), 'owner')
    if request.form.get('email_customer'):
        business = get_business_settings()
        try:
            if send_customer_reply_email(business, pipeline, msg):
                flash('Message sent and emailed to the customer.')
            else:
                flash('Message saved — the customer has no email address on file.')
        except EmailNotConfiguredError:
            flash('Message saved — but email is not configured, so the customer was not emailed.')
        except Exception as e:
            flash(f'Message saved — but the email failed to send: {e}')
    else:
        flash('Message saved — the customer will see it on their order page.')
    return redirect(back + '#messages')


@messages_bp.route('/dash/messages/mark-all-read', methods=['POST'])
@login_required
def mark_all_read():
    now = datetime.utcnow()
    OrderMessage.query.filter(OrderMessage.author == 'customer',
                              OrderMessage.read_by_owner_at.is_(None)).update(
        {OrderMessage.read_by_owner_at: now}, synchronize_session=False)
    db.session.commit()
    flash('All messages marked as read')
    return redirect(url_for('messages.inbox'))


# --- Customer side: portal ---------------------------------------------------------

def _customer_post(pipeline, via):
    """Shared by the portal and track-page reply forms. Returns True if posted."""
    from app.helpers import get_business_settings
    body = _clean_body(request.form.get('body'))
    if not body:
        flash('Please write a message first.')
        return False
    client = pipeline.client
    msg = pipeline.post('customer', body, via, author_name=client.name if client else None)
    _mark_read(pipeline.messages(), 'customer')
    _notify_owner(get_business_settings(), pipeline, msg)
    flash('Message sent — we’ll get back to you soon.')
    return True


@messages_bp.route('/account/orders/<int:order_id>/messages', methods=['POST'])
@limiter.limit('5 per minute;40 per hour')
def portal_post(order_id):
    from app.helpers import get_business_settings
    from app.portal import current_portal_client, _scope_client_ids, _visible_requests
    if not get_business_settings().portal_enabled:
        abort(404)
    client = current_portal_client()
    if client is None:
        return redirect(url_for('portal.sign_in'))
    order = _visible_requests(_scope_client_ids(client)).filter(Request.id == order_id).first_or_404()
    _customer_post(Pipeline(request=order), 'portal')
    return redirect(url_for('portal.order_detail', order_id=order.id) + '#messages')


# --- Customer side: public tracking page -------------------------------------------

def grant_track_access(order):
    """Remember (in the signed session) that this browser verified `order` on /track."""
    src = getattr(order, 'source', None)
    if src is None:
        return
    kind = 'request' if isinstance(src, Request) else 'quote'
    session[TRACK_ACCESS_KEY] = {
        'kind': kind, 'id': src.id, 'ref': (order.client_number or '').upper(),
        'exp': int(time.time()) + TRACK_ACCESS_TTL,
    }


def tracked_source(ref=None):
    """The Request/Quote this browser verified on /track (optionally matching `ref`),
    or None when there's no verification or it has expired."""
    access = session.get(TRACK_ACCESS_KEY)
    if not isinstance(access, dict) or access.get('exp', 0) < time.time():
        return None
    if ref is not None and (ref or '').strip().upper() != access.get('ref'):
        return None
    model = Request if access.get('kind') == 'request' else Quote
    return model.query.get(access.get('id'))


def tracked_order(ref):
    """Rebuild the TrackableOrder for a verified reference (GET /track?ref=...)."""
    from app.helpers import TrackableOrder, _tracking_status_for_quote
    src = tracked_source(ref)
    if src is None:
        return None
    if isinstance(src, Request):
        return TrackableOrder(src.client_number, src.title, src.tracking_status, src.created_at, source=src)
    title = f'Order for {src.client.name}' if src.client else 'Order'
    return TrackableOrder(src.client_number, title, _tracking_status_for_quote(src), src.created_at, source=src)


def _pipeline_for_source(src):
    return Pipeline(request=src) if isinstance(src, Request) else Pipeline(quote=src)


@messages_bp.route('/track/messages', methods=['POST'])
@limiter.limit('5 per minute;30 per hour')
def track_post():
    from app.helpers import get_business_settings, verify_turnstile
    src = tracked_source()
    if src is None:
        flash('Your session has expired — please look up your order again.')
        return redirect(url_for('public.track_order'))
    ref = src.client_number
    business = get_business_settings()
    if business.turnstile_secret_key and not verify_turnstile(
            business.turnstile_secret_key, request.form.get('cf-turnstile-response', ''), request.remote_addr):
        flash('Please complete the verification challenge and try again.')
        return redirect(url_for('public.track_order', ref=ref) + '#messages')
    _customer_post(_pipeline_for_source(src), 'track')
    return redirect(url_for('public.track_order', ref=ref) + '#messages')


# --- Template helpers --------------------------------------------------------------

class ThreadView:
    def __init__(self, pipeline, messages):
        self.pipeline = pipeline
        self.messages = messages

    @property
    def unread_for_owner(self):
        return sum(1 for m in self.messages if m.from_customer and not m.read_by_owner_at)


@messages_bp.record_once
def _register_template_globals(state):
    state.app.jinja_env.globals.update(_template_globals())


def _template_globals():
    def owner_thread(**kw):
        """Thread for a dashboard detail page — marks customer messages read."""
        kind, record = next(((k, v) for k, v in kw.items() if v is not None), (None, None))
        if record is None or kind not in _OWNER_KINDS:
            return None
        pipeline = Pipeline(**{kind: record})
        msgs = pipeline.messages()
        view = ThreadView(pipeline, msgs)
        view.reply_url = url_for('messages.owner_reply', kind=kind, record_id=record.id)
        view.kind = kind
        _mark_read(msgs, 'owner')
        return view

    def customer_thread(order=None, tracked=None):
        """Thread for the portal order page (order=Request) or /track (tracked=
        TrackableOrder) — marks the shop's messages read by the customer."""
        if order is not None:
            pipeline = Pipeline(request=order)
        elif tracked is not None and getattr(tracked, 'source', None) is not None:
            pipeline = _pipeline_for_source(tracked.source)
        else:
            return None
        msgs = pipeline.messages()
        _mark_read(msgs, 'customer')
        return ThreadView(pipeline, msgs)

    def unread_messages_badge():
        try:
            if current_user and current_user.is_authenticated:
                return unread_owner_count()
        except Exception:
            pass
        return 0

    return {'owner_thread': owner_thread, 'customer_thread': customer_thread,
            'unread_messages_badge': unread_messages_badge}
