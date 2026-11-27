"""app.js removes every .flash element 5 seconds after a page loads, so only flash
messages may use it: an error the reader must be able to read stays (.error-box)."""

import re
from pathlib import Path

from strata.blueprints import help as help_bp
from tests.conftest import Strata

TEMPLATES = Path(help_bp.__file__).parent.parent / "templates"


def test_only_flash_messages_use_the_flash_class() -> None:
    users = sorted(
        str(path.relative_to(TEMPLATES))
        for path in TEMPLATES.rglob("*.html")
        if re.search(r'class="[^"]*\bflash\b', path.read_text())
    )
    assert users == ["_flash.html"]  # base.html includes it; fragments include it OOB


def test_every_post_form_carries_the_csrf_token() -> None:
    """A POST form without {{ csrf_field() }} is refused (services/csrf.py) when the
    browser has no JavaScript to add the header."""
    missing = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        text = path.read_text()
        for match in re.finditer(r"<form\b[^>]*>", text, re.S | re.I):
            if re.search(r'method\s*=\s*"?post', match.group(0), re.I):
                body = text[match.end() : text.find("</form>", match.end())]
                if "csrf_field()" not in body:
                    line = text[: match.start()].count("\n") + 1
                    missing.append(f"{path.relative_to(TEMPLATES)}:{line}")
    assert missing == []


def test_a_build_error_stays_on_the_page(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule(script="CREATE TABLE t AS SELECT * FROM nowhere_xyz")
    strata.build(dm_uuid)
    with strata.client.session_transaction() as sess:
        sess.pop("_flashes", None)
    page = strata.client.get(f"/datamodules/{dm_uuid}/edit").get_data(as_text=True)
    assert '<article class="error-box">Last build error:' in page and "nowhere_xyz" in page


# Buttons and links (S3, 2026-11-23): <a> goes somewhere, <button> does something,
# and both get their size from one place (app.css), so a row of them lines up.


def _templates_matching(pattern: str) -> list[str]:
    return sorted(
        str(path.relative_to(TEMPLATES))
        for path in TEMPLATES.rglob("*.html")
        if re.search(pattern, path.read_text())
    )


def test_navigation_is_a_link_not_a_script_button() -> None:
    """A button that runs location.href= cannot be opened in a new tab, copied or
    followed without JS: navigation is an <a role="button">."""
    assert _templates_matching(r"location\.href") == []


def test_layout_lives_in_classes_not_inline_flex() -> None:
    """Rows of controls use .actions / .inline-form / .section-header; an inline flex
    on a <td> also stops it being a table cell (its border leaves the row)."""
    assert _templates_matching(r'style="[^"]*display:\s*flex') == []


def test_confirms_are_data_confirm() -> None:
    """One way to ask first: data-confirm on the form (post_button), handled by app.js.
    An inline confirm('…{{ name }}…') breaks on a name with a quote."""
    assert _templates_matching(r"onsubmit=|return confirm\(") == []


def test_post_button_asks_with_data_confirm(strata: Strata) -> None:
    dm_uuid = strata.new_datamodule()
    rpt = strata.new_report(dm_uuid)
    page = strata.client.get(f"/datamodules/reports/{rpt}/edit").get_data(as_text=True)
    with strata.client.session_transaction() as sess:
        token = sess["csrf_token"]
    assert (
        f'<form method="post" action="/datamodules/reports/{rpt}/delete" '
        'data-confirm="Delete this report?">'
        f'<input type="hidden" name="csrf_token" value="{token}">'
        '<button type="submit" class="outline secondary small">Delete</button></form>'
    ) in page
