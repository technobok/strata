"""Optional columns (user decisions 1, 2, 28, 2026-11-27): a column is shown Always
(the default), Optional (hidden until a viewer shows it; never in mail) or Never
(``hidden``: only in downloads and for links). Search covers every column a viewer
can show; a subtotal's label moves to a shown column when its group's is not."""

import re
from typing import Any

from strata.services.presentation import ColumnSetting, Presentation, validate
from tests.conftest import Strata
from tests.test_format_page import _url
from tests.test_notify import _fire, _schedule
from tests.test_presentation import _import, _report
from tests.test_totals import SCRIPT, _page

FILE = """
path = "test/totals"

[[report]]
name = "Sales"
body = "SELECT * FROM sales"
subtotals_by = {groups}
total_row = true

[[report.column]]
name = "Amount"
total = "sum"
{amount}

[[report.column]]
name = "Item"
hidden = true

{extra}
"""
COLUMNS = [
    ("Company", "VARCHAR"),
    ("Branch", "VARCHAR"),
    ("Item", "VARCHAR"),
    ("Amount", "DECIMAL(18,2)"),
    ("Qty", "INTEGER"),
    ("Day", "DATE"),
]


def _setup(strata: Strata, groups: str = "[]", amount: str = "", extra: str = "") -> str:
    dm_uuid = strata.new_datamodule(path="test/totals", script=SCRIPT)
    strata.build(dm_uuid)
    out = _import(
        strata,
        FILE.replace("{groups}", groups).replace("{amount}", amount).replace("{extra}", extra),
    )
    assert out.refused is None, out.refused
    return _report(strata, "Sales", "test/totals").uuid


def _headers(html: str) -> list[str]:
    head = html.split('<div class="results-container">', 1)[1].split("</thead>", 1)[0]
    return [
        re.sub(r"<[^>]+>|[▲▼]", "", h).strip()
        for h in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)
    ]


def test_hidden_and_optional_together_are_refused() -> None:
    look = Presentation([ColumnSetting("Amount", hidden=True, optional=True)])
    problems = validate(look, COLUMNS)
    assert [(p.field, p.message) for p in problems] == [
        ("column:Amount:show", "Amount: shown always, optionally or never, not hidden and optional")
    ]


def test_an_optional_column_may_have_a_total_a_link_a_style_and_group_subtotals() -> None:
    look = Presentation(
        [
            ColumnSetting("Amount", optional=True, total="sum"),
            ColumnSetting("Branch", optional=True, link="https://x.example/{Branch}"),
            ColumnSetting("Company", optional=True),
        ],
        subtotals_by=["Company"],
        total_row=True,
    )
    look.styles = []
    assert validate(look, COLUMNS) == []
    never = Presentation([ColumnSetting("Amount", hidden=True, total="sum")])
    assert [p.field for p in validate(never, COLUMNS)] == ["column:Amount:total"]


def test_the_page_shows_always_columns_and_downloads_keep_every_one(strata: Strata) -> None:
    rpt = _setup(strata, amount="optional = true")
    page = strata.client.get(f"/r/{rpt}.html").get_data(as_text=True)
    assert _headers(page) == ["Company", "Branch", "Qty", "Day"]  # Amount optional, Item never
    csv = strata.client.get(f"/r/{rpt}.csv").get_data(as_text=True)
    assert csv.splitlines()[0] == "Company,Branch,Item,Amount,Qty,Day"


def test_search_covers_optional_columns_never_never_ones(strata: Strata) -> None:
    rpt = _setup(strata, amount="optional = true")
    page = strata.client.get(f"/r/{rpt}.html?q=30.00").get_data(as_text=True)
    assert "1 row" in page  # found in Amount, an optional column the page does not show
    none = strata.client.get(f"/r/{rpt}.html?q=a3").get_data(as_text=True)
    assert "0 rows" in none  # 'a3' is only in Item, a Never column


def test_mail_leaves_optional_columns_out(strata: Strata, mail: list[Any]) -> None:
    rpt = _setup(strata, amount="optional = true")
    assert _schedule(strata, rpt, "jsmith").status_code == 302
    _fire(strata)
    [sent] = mail
    assert ">Qty</th>" in sent.html and ">Amount</th>" not in sent.html
    assert ">Item</th>" not in sent.html


def test_a_subtotal_label_moves_when_its_group_column_is_not_shown(strata: Strata) -> None:
    # Company (the group) optional: "AU total" goes in the first shown column without
    # a total, Branch.
    rpt = _setup(
        strata, '["Company"]', extra='[[report.column]]\nname = "Company"\noptional = true\n'
    )
    rows = [r for r in _page(strata, rpt, "?sort=Day") if r[0] != "data"]
    assert [r[1][0] for r in rows] == ["AU total", "NZ total", "(blank) total", "Total"]
    # Company shown, Branch (the inner group) optional: its label joins Company's value.
    strata.client.post(f"/datamodules/{_dm_uuid(strata)}/delete")
    rpt2 = _setup(
        strata,
        '["Company", "Branch"]',
        extra='[[report.column]]\nname = "Branch"\noptional = true\n',
    )
    rpt2_rows = [r[1][0] for r in _page(strata, rpt2, "?sort=Day") if r[0] != "data"]
    assert rpt2_rows[:3] == ["AU · North total", "AU · South total", "AU total"]


def _dm_uuid(strata: Strata) -> str:
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        dm = Datamodule.get_by_path("test/totals")
        assert dm is not None
        return dm.uuid


def test_the_format_page_sets_show(strata: Strata) -> None:
    rpt = _setup(strata)
    page = strata.client.get(_url(rpt)).get_data(as_text=True)
    select = re.search(r'<select name="c-2-show".*?</select>', page, re.S)
    assert select and '<option value="never" selected' in select.group(0)  # Item
    form: dict[str, str] = {}
    for n, (name, _type) in enumerate(COLUMNS):  # the whole form, as a browser posts it
        form |= {f"c-{n}-name": name, f"c-{n}-align": "auto", f"c-{n}-show": "always"}
    form |= {"c-3-show": "optional", "c-3-total": "sum", "c-2-show": "never"}
    resp = strata.client.post(_url(rpt), data=form)
    assert resp.status_code == 302, resp.get_data(as_text=True)
    with strata.app.app_context():
        from strata.models.report import Report
        from strata.services import presentation

        report = Report.get_by_uuid(rpt)
        assert report is not None
        look = presentation.of(report)
    assert look.setting("Amount").optional and not look.setting("Amount").hidden
    assert look.setting("Item").hidden and not look.setting("Item").optional


def test_optional_round_trips_through_a_definition_file(strata: Strata) -> None:
    from strata.services import definitions

    _setup(strata, amount="optional = true")
    with strata.app.app_context():
        from strata.models.datamodule import Datamodule

        dm = Datamodule.get_by_path("test/totals")
        assert dm is not None
        text = definitions.export_datamodule(dm)
    assert "name = 'Amount'\ntotal = 'sum'\noptional = true" in text
    again = _import(strata, text)
    assert (again.action, again.changes) == ("unchanged", [])
