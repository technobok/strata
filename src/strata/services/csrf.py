"""CSRF tokens (2026-11-27): every POST, PUT, PATCH and DELETE carries the session's
token, or it is refused before any view runs.

One random token per browser session (the Flask session cookie). Pages send it two
ways: ``{{ csrf_field() }}`` in every ``<form method="post">`` (and the
``post_button`` macro), and the body's ``hx-headers`` for HTMX requests
(``X-CSRF-Token``). Gatekeeper's ``SameSite=Lax`` cookie already stops other sites'
posts; the token also stops a page on another ``*.demant.com`` site.

Nothing that posts comes from outside a page: keyed (Excel) requests and the auth
routes are GETs.
"""

from __future__ import annotations

import hmac
import secrets

from flask import Flask, Response, render_template, request, session
from markupsafe import Markup, escape
from werkzeug.exceptions import BadRequest

SESSION_KEY = "csrf_token"
HEADER = "X-CSRF-Token"
FIELD = "csrf_token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
REFUSED = (
    "This page is out of date: it was opened before you signed in again, or in another "
    "browser session. Reload the page and try again."
)


class CsrfRefused(BadRequest):
    description = REFUSED


def token() -> str:
    """The session's token, made on first use."""
    value = session.get(SESSION_KEY)
    if not isinstance(value, str) or not value:
        value = secrets.token_urlsafe(32)
        session[SESSION_KEY] = value
    return value


def field() -> Markup:
    """The hidden input every POST form carries."""
    return Markup(f'<input type="hidden" name="{FIELD}" value="{escape(token())}">')


def check() -> None:
    """before_request: refuse an unsafe method without the session's token."""
    if request.method in SAFE_METHODS:
        return
    expected = session.get(SESSION_KEY)
    sent = request.headers.get(HEADER) or request.form.get(FIELD) or ""
    if not isinstance(expected, str) or not expected or not hmac.compare_digest(sent, expected):
        raise CsrfRefused()


def _refused(exc: CsrfRefused) -> tuple[str | Response, int]:
    if request.headers.get("HX-Request"):
        return REFUSED, 400  # shown by app.js in the page's swap-error box
    return render_template("forbidden.html", heading="Not sent", message=REFUSED), 400


def init_app(app: Flask) -> None:
    app.before_request(check)
    app.register_error_handler(CsrfRefused, _refused)
    app.jinja_env.globals.update(csrf_token=token, csrf_field=field)
