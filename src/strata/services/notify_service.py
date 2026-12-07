"""Mail for scheduled runs. It never raises: a mail problem is recorded on the run.

Who gets what (the 2026-11-21 decisions):

- a **check** run that finds rows mails its schedule's recipients; a check with
  no rows sends nothing;
- a plain **report** run always mails its recipients;
- a run whose **query failed** mails the alert list (Strata admins) only.

Recipients are Gatekeeper usernames, ``@group`` names, or plain email
addresses. A name that cannot be resolved (unknown, disabled, no email) is
skipped and noted on the run.

The mail carries the count, "data as of" (with any refresh problem on the same
line), the first rows inline, and a link to the saved run: no attachment. Mail about
a restricted datamodule carries neither rows nor error texts (``error_html``). Mail
goes through Outbox; tests replace the sender with ``app.config["NOTIFY_SINK"]``
(a callable taking a ``Mail``).
"""

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import duckdb
from flask import current_app
from markupsafe import Markup, escape

from strata.config import live_int, live_list, live_str
from strata.models.datamodule import Datamodule
from strata.models.report import Report
from strata.models.report_check import ReportCheck
from strata.models.report_run import ReportRun
from strata.models.schedule import Schedule
from strata.services import presentation, styles, table_view, text_format

log = logging.getLogger(__name__)

INLINE_ROWS = 20


@dataclass
class Mail:
    to: list[str]
    subject: str
    html: str


class MailNotConfigured(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# What mail may quote
# ---------------------------------------------------------------------------


def quotes_errors(dm: Datamodule) -> bool:
    """Whether mail about ``dm`` may quote an error text.

    An error can be data: a failed gate check's error lists its first rows, and
    DuckDB quotes the values it cannot convert. Mail bodies sit in Outbox's shared
    database, so mail about a restricted datamodule (viewers not everyone) quotes no
    error, as it carries no rows (user decision 2026-11-23)."""
    from strata.services import access

    return not access.is_restricted(dm)


def _not_quoted(dm: Datamodule) -> str:
    return f"not quoted here, as who may read {dm.path} is restricted: open Strata to read it"


def error_html(dm: Datamodule, error: str, lead: str = "Error: ") -> Markup:
    """One paragraph giving an error in mail about ``dm``: the text itself, or for a
    restricted datamodule only that it is in Strata."""
    if quotes_errors(dm):
        return Markup("<p>{}<code>{}</code></p>").format(lead, error)
    return Markup("<p>{}{}.</p>").format(lead, _not_quoted(dm))


def data_note_text(dm: Datamodule, note: str) -> str:
    """A run's ``data_note`` for its mail: a failed refresh keeps its words but, for a
    restricted datamodule, not its error."""
    from strata.services.run_service import REFRESH_FAILED

    if note.startswith(REFRESH_FAILED) and not quotes_errors(dm):
        return f"{REFRESH_FAILED}{_not_quoted(dm)}"
    return note


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _outbox_send(mail: Mail) -> None:
    from outbox import Message, OutboxClient

    db_path = live_str("outbox.db_path")
    url, api_key = live_str("outbox.url"), live_str("outbox.api_key")
    if db_path:
        client = OutboxClient(db_path=db_path)
    elif url and api_key:
        client = OutboxClient(server_url=url, api_key=api_key)
    else:
        raise MailNotConfigured(
            "Outbox is not configured: set outbox.db_path, or outbox.url and outbox.api_key"
        )
    client.submit_message(
        Message(
            from_address=live_str("mail.sender"),
            to=mail.to,
            subject=mail.subject,
            body=mail.html,
            body_type="html",
            source_app="strata",
        )
    )


def _sender() -> Callable[[Mail], None]:
    return current_app.config.get("NOTIFY_SINK") or _outbox_send


def send(mail: Mail) -> str:
    """Send ``mail`` (Outbox, or the test sink); returns when. Raises on failure."""
    _sender()(mail)
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------

# A recipient line: an @group, an email address, or a Gatekeeper username.
# A username may carry its domain: Gatekeeper's look like asiap\pawe.
RECIPIENT_RE = re.compile(r"^(@[\w.\- ]+|[^@\s]+@[^@\s]+\.[^@\s]+|(?:[\w.\-]+\\)?[\w.\-]+)$")


def recipient_lines(text: str) -> list[str]:
    """The non-blank lines of a recipients textarea."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def check_recipients(entries: list[str]) -> str | None:
    """Why the first malformed entry is refused, or None."""
    for entry in entries:
        if not RECIPIENT_RE.match(entry):
            return f"'{entry}' is not a username, an @group or an email address."
    return None


def unknown_recipients(entries: Iterable[str]) -> str | None:
    """Why a recipient list is refused: a username or @group Gatekeeper does not know
    (email addresses are not looked up), or Gatekeeper could not be asked."""
    from strata.services import access

    named = [e for e in entries if e.startswith("@") or "@" not in e]
    try:
        unknown = access.Directory().unknown(named)
    except access.DirectoryUnavailable as exc:
        return f"the names could not be checked: {exc}."
    if unknown:
        return f"Gatekeeper has no user or group {', '.join(unknown)}."
    return None


def resolve_recipients(entries: Iterable[str]) -> tuple[list[str], list[str]]:
    """(email addresses, problems). Duplicates are dropped, ignoring case."""
    gk = current_app.config.get("GATEKEEPER_CLIENT")
    emails: list[str] = []
    problems: list[str] = []
    seen: set[str] = set()

    def add(email: str) -> None:
        if email.lower() not in seen:
            seen.add(email.lower())
            emails.append(email)

    def user_email(username: str, via: str = "") -> str | None:
        label = f"{username} (in {via})" if via else username
        try:
            user = gk.get_user(username) if gk is not None else None
        except Exception as exc:  # noqa: BLE001 -- a lookup failure is a note, not a crash
            problems.append(f"{label}: lookup failed ({exc})")
            return None
        if user is None:
            problems.append(f"{label}: no such user")
        elif not user.enabled:
            problems.append(f"{label}: disabled")
        elif not user.email:
            problems.append(f"{label}: no email address")
        else:
            return str(user.email)
        return None

    for raw in entries:
        entry = raw.strip()
        if not entry:
            continue
        if "@" in entry and not entry.startswith("@"):
            add(entry)
            continue
        if gk is None:
            problems.append(f"{entry}: Gatekeeper is not configured, so names cannot be looked up")
            continue
        if entry.startswith("@"):
            try:
                members = gk.get_group_members(entry[1:])
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{entry}: lookup failed ({exc})")
                continue
            if not members:
                problems.append(f"{entry}: no such group, or it has no members")
            for username in members:
                email = user_email(username, via=entry)
                if email:
                    add(email)
        else:
            email = user_email(entry)
            if email:
                add(email)
    return emails, problems


# ---------------------------------------------------------------------------
# The mail
# ---------------------------------------------------------------------------


def _local(iso: str | None, timezone: str) -> str:
    if not iso:
        return "unknown"
    when = datetime.fromisoformat(iso)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(ZoneInfo(timezone)).strftime("%a %d %b %Y %H:%M %Z")


def run_link(run: ReportRun) -> str | None:
    base = live_str("server.public_url").rstrip("/")
    return f"{base}/runs/{run.uuid}" if base else None


def _first_rows(run: ReportRun, dm: Datamodule, report: Report) -> table_view.TableView:
    """The run's first INLINE_ROWS rows as the mail shows them: the report's formats,
    alignment, hidden columns and styles; never links (user decision 2026-11-25).
    Subtotals and the total row only when every row is in the mail; otherwise one
    "Total of all N rows" row (when the report has totals)."""
    from strata.services import duck, query_filter, report_service, run_service, totals

    path = run_service.snapshot_file(dm.uuid, run)
    if path is None or not path.exists():
        return table_view.TableView()
    look = presentation.of(report)
    conn = duck.snapshot_conn(path)
    try:
        sql = "SELECT * FROM snapshot"
        columns = [(str(r[0]), str(r[1])) for r in conn.execute(f"DESCRIBE {sql}").fetchall()]
        names = [n for n, _ in columns]
        sums = totals.shape(look, names)
        _, spec = query_filter.parse_params([], set())
        clauses = query_filter.build_clauses(spec, columns, lead=sums.groups if sums.active else ())
        rows, flags, _ = report_service.rows_with_rules(
            conn, sql, [], clauses, look, limit=INLINE_ROWS + 1, offset=0
        )
        every = len(rows) <= INLINE_ROWS
        rows = rows[:INLINE_ROWS]
        flags = flags[:INLINE_ROWS] if flags is not None else None
        sum_rows: list[totals.TotalRow] = []
        if sums.active and rows:
            if every:
                groups = [names.index(g) for g in sums.groups]
                sum_rows = totals.plan(rows, None, groups, sums.total_row)
            else:
                count = run.row_count or 0
                label = f"Total of all {_rows_word(count)}"
                sum_rows = [totals.TotalRow(after=len(rows) - 1, level=0, key=(), label=label)]
            try:
                totals.fill(conn, sql, [], clauses, sums, sum_rows)
            except duckdb.Error:
                sum_rows = []  # the rows still go out; the run page says why
    finally:
        conn.close()
    return table_view.render(columns, rows, look, links=None, flags=flags, total_rows=sum_rows)


def _table(view: table_view.TableView) -> Markup:
    cell = "border:1px solid #ccc;padding:3px 6px;"
    head = "".join(
        f'<th style="{cell}text-align:{c.align};background:#f3f3f3;">{escape(c.name)}</th>'
        for c in view.columns
    )
    body = "".join(
        "<tr>"
        + "".join(
            f'<td style="{cell}text-align:{c.align};{styles.mail_css(c.words)}'
            f'{"" if row.kind == "data" else "font-weight:700;"}">{escape(c.text)}</td>'
            for c in row.cells
        )
        + "</tr>"
        for row in view.rows
    )
    return Markup(
        f'<table style="border-collapse:collapse;font-size:13px;"><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table>"
    )


def _rows_word(n: int) -> str:
    return f"{n:,} row{'' if n == 1 else 's'}"


def build_run_mail(
    run: ReportRun, report: Report, dm: Datamodule, schedule: Schedule | None, to: list[str]
) -> Mail:
    """The mail for a run that found rows (or any run of a plain report)."""
    check = ReportCheck.get(report.id)
    count = run.row_count or 0
    prefix = f"[{check.severity.upper()}] " if check else ""
    # The subject stays the same from run to run, so a mail client sorting by subject
    # keeps one report's mail together (user, 2026-12-07); the count is in the body.
    subject = f"{prefix}{report.name}"

    timezone = _schedule_timezone(schedule)
    first = f"Data as of {_local(run.data_as_of, timezone)}"
    if run.data_note:
        first += f"; {data_note_text(dm, run.data_note)}"
    from strata.services import access

    if access.is_restricted(dm):
        # Mail bodies sit in Outbox's shared database: rows of restricted data stay in
        # Strata, behind its viewers list (user decision 2026-11-23).
        view = table_view.TableView()
        shown = Markup(
            "<p><strong>{}</strong></p><p>Access to {} is restricted; the rows are not included in this mail.</p>"
        ).format(_rows_word(count), dm.path)
    else:
        view = _first_rows(run, dm, report)
        shown = Markup("<p><strong>{}</strong>{}</p>").format(
            _rows_word(count),
            f" (first {view.data_count} shown)" if count > view.data_count else "",
        )
    link = run_link(run)
    days = live_int("runs.retention_days")
    if link:
        more = Markup('<p><a href="{}">Full result ({})</a>, available for {} days.</p>').format(
            link, _rows_word(count), days
        )
    else:
        more = Markup(
            "<p>Full result: run <code>{}</code> in Strata, available for {} days.</p>"
        ).format(run.uuid, days)
    footer = _footer(report, dm, schedule, run)
    html = Markup(
        '<div style="font-family:sans-serif;font-size:14px;">'
        "{about}<p>{first}.</p>{shown}{table}{more}{footer}</div>"
    ).format(
        about=text_format.markdown(report.description),
        first=first,
        shown=shown,
        table=_table(view) if view.rows else "",
        more=more,
        footer=footer,
    )
    return Mail(to=to, subject=subject, html=str(html))


def build_failure_mail(
    run: ReportRun, report: Report, dm: Datamodule, schedule: Schedule | None, to: list[str]
) -> Mail:
    link = run_link(run)
    html = Markup(
        '<div style="font-family:sans-serif;font-size:14px;">'
        "<p>The scheduled run of <strong>{name}</strong> failed; its recipients were not "
        "notified.</p>{error}{link}{footer}</div>"
    ).format(
        name=report.name,
        error=error_html(dm, run.error or "unknown error"),
        link=Markup('<p><a href="{}">Run details</a></p>').format(link) if link else "",
        footer=_footer(report, dm, schedule, run),
    )
    return Mail(to=to, subject=f"[FAILED] {report.name}", html=str(html))


def _schedule_timezone(schedule: Schedule | None) -> str:
    """Times in a mail are shown in the schedule's own timezone (else the default)."""
    from strata.services.schedule_service import Definition

    if schedule is not None:
        try:
            return Definition.from_json(schedule.schedule_definition).timezone or "UTC"
        except ValueError, KeyError:
            pass
    return default_timezone()


def default_timezone() -> str:
    """The site's timezone for mail with no schedule of its own (alerts): the first of
    ``schedule.timezones``, the schedules' default."""
    zones = live_list("schedule.timezones")
    return zones[0] if zones else "UTC"


def _footer(report: Report, dm: Datamodule, schedule: Schedule | None, run: ReportRun) -> Markup:
    args = ", ".join(f"{k}={','.join(v)}" for k, v in sorted(run.args.items())) or "defaults"
    where = f"schedule “{schedule.name}”" if schedule else f"run by {run.triggered_by}"
    return Markup(
        '<p style="color:#666;font-size:12px;">{report} on {dm} · {where} · arguments: {args}</p>'
    ).format(report=report.name, dm=dm.path, where=where, args=args)


# ---------------------------------------------------------------------------
# Deciding and recording
# ---------------------------------------------------------------------------


def notify_run(run: ReportRun, report: Report, dm: Datamodule, schedule: Schedule | None) -> None:
    """Mail a scheduled run as the rules above say, and record what happened on
    the run (``notified_at``, ``notify_note``). Never raises."""
    try:
        notified_at, note = _notify(run, report, dm, schedule)
    except Exception as exc:  # noqa: BLE001 -- the webreports lesson: mail never breaks a run
        log.exception("mail for run %s of %s failed", run.uuid, report.name)
        notified_at, note = None, f"mail not sent: {exc}"
    try:
        run.set_notified(notified_at, note)
    except Exception:  # noqa: BLE001
        log.exception("could not record the mail outcome of run %s", run.uuid)


def _notify(
    run: ReportRun, report: Report, dm: Datamodule, schedule: Schedule | None
) -> tuple[str | None, str]:
    if run.status == "error":
        from strata.services.alert_service import alert_list

        to, problems = resolve_recipients(alert_list(dm))
        if not to:
            return None, "query failed; the alert list could not be resolved: " + "; ".join(
                problems
            )
        sent = send(build_failure_mail(run, report, dm, schedule, to))
        return sent, f"query failed: mailed the alert list only ({', '.join(to)})"

    if ReportCheck.get(report.id) is not None and not run.row_count:
        return None, "no rows: a check that finds nothing sends no mail"

    entries = schedule.recipients if schedule else []
    if not entries:
        return None, "no mail: the schedule has no recipients"
    to, problems = resolve_recipients(entries)
    skipped = f"; not resolved: {'; '.join(problems)}" if problems else ""
    if problems:
        log.warning("run %s of %s: unresolved recipients: %s", run.uuid, report.name, problems)
    if not to:
        return None, f"no mail: no recipient could be resolved{skipped}"
    sent = send(build_run_mail(run, report, dm, schedule, to))
    return sent, f"mailed {', '.join(to)}{skipped}"
