"""CSRF tokens and HTMX groundwork (services/csrf.py, blueprints/auth.py, 2026-11-27).

Every POST carries the session's token, as a form field (no JavaScript needed) or
the X-CSRF-Token header (HTMX, from base.html's body hx-headers); without it the
request is refused before the view runs. A failed HTMX request says why in the
page (#htmx-error); one that hits the login page takes the whole page there.
"""

import re

from flask import Flask
from flask.testing import FlaskClient

from tests.conftest import Strata, raw_client

HX = {"HX-Request": "true"}
NEW = {"path": "test/csrf", "build_script": ""}


def _token(client: FlaskClient) -> str:
    """Open a page, as a browser does first, and read the token it carries."""
    page = client.get("/datamodules/new").get_data(as_text=True)
    match = re.search(r'<meta name="csrf-token" content="([^"]+)">', page)
    assert match, page[:500]
    return match.group(1)


def _made(strata: Strata) -> bool:
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        return Datamodule.get_by_path("test/csrf") is not None


def test_a_post_without_the_token_is_refused_and_changes_nothing(
    app: Flask, strata: Strata
) -> None:
    client = raw_client(app)
    _token(client)
    resp = client.post("/datamodules/new", data=NEW)
    assert resp.status_code == 400
    page = resp.get_data(as_text=True)
    assert "<h1>Not sent</h1>" in page and "Reload the page and try again." in page
    assert not _made(strata)


def test_a_wrong_token_or_no_session_is_refused(app: Flask, strata: Strata) -> None:
    fresh = raw_client(app)  # never opened a page: no token in its session
    assert fresh.post("/datamodules/new", data={**NEW, "csrf_token": "x"}).status_code == 400
    client = raw_client(app)
    _token(client)
    wrong = client.post("/datamodules/new", data=NEW, headers={"X-CSRF-Token": "not it"})
    assert wrong.status_code == 400
    assert not _made(strata)


def test_the_pages_token_works_as_a_field_or_a_header(app: Flask, strata: Strata) -> None:
    client = raw_client(app)
    token = _token(client)
    resp = client.post("/datamodules/new", data={**NEW, "csrf_token": token})
    assert resp.status_code == 302 and _made(strata)
    dm_uuid = resp.headers["Location"].split("/")[-2]
    by_header = client.post(f"/datamodules/{dm_uuid}/build", headers={"X-CSRF-Token": token})
    assert by_header.status_code == 302


def test_another_app_on_the_host_removing_its_session_cookie_changes_nothing(
    app: Flask, strata: Strata
) -> None:
    # The host's apps share the `session` name (webreports, the catch-all that answers
    # /favicon.ico, deleted it on every response until 2026-12-07).
    client = raw_client(app)
    token = _token(client)
    client.delete_cookie("session")
    resp = client.post("/datamodules/new", data={**NEW, "csrf_token": token})
    assert resp.status_code == 302 and _made(strata)


def test_every_page_sends_the_same_token_both_ways(app: Flask, strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    client = raw_client(app)
    token = _token(client)
    page = client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert f"""<body hx-headers='{{"X-CSRF-Token": "{token}"}}'>""" in page
    fields = re.findall(r'<input type="hidden" name="csrf_token" value="([^"]+)">', page)
    assert len(fields) > 5 and set(fields) == {token}


def test_gets_need_no_token(app: Flask, strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    assert raw_client(app).get(f"/datamodules/{dm_uuid}/edit").status_code == 200


def test_an_htmx_refusal_is_text_for_the_error_box(app: Flask, strata: Strata) -> None:
    client = raw_client(app)
    _token(client)
    resp = client.post("/datamodules/new", data=NEW, headers=HX)
    assert resp.status_code == 400
    assert resp.get_data(as_text=True).startswith("This page is out of date")
    dm_uuid = strata.new_datamodule()
    forbidden = strata.client.get(
        f"/datamodules/{dm_uuid}/status", headers={**HX, "X-User": "viewer"}
    )
    assert forbidden.status_code == 403
    assert forbidden.get_data(as_text=True) == (
        "Only this datamodule's owners and the Strata admins can do that."
    )
    page = strata.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert '<div id="htmx-error" class="error-box" role="alert" hidden></div>' in page


def test_an_htmx_request_sent_to_the_login_page_takes_the_whole_page(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    resp = strata.client.get(f"/datamodules/{dm_uuid}/status", headers={**HX, "X-Anon": "1"})
    assert resp.status_code == 200 and resp.get_data(as_text=True) == ""
    assert resp.headers["HX-Redirect"].startswith("/auth/login?next=")
    # Without HTMX it is the plain redirect it always was.
    plain = strata.client.get(f"/datamodules/{dm_uuid}/status", headers={"X-Anon": "1"})
    assert plain.status_code == 302 and "HX-Redirect" not in plain.headers


def test_a_fragment_can_carry_the_flash_messages(app: Flask) -> None:
    from flask import flash, render_template

    with app.test_request_context("/"):
        flash("Saved.", "success")
        html = render_template("_flash_oob.html")
    assert '<div id="flash-messages" hx-swap-oob="true">' in html
    assert '<article class="flash flash-success">' in html and "Saved." in html
    with app.test_request_context("/"):
        assert "hx-swap-oob" not in render_template("_flash.html")
