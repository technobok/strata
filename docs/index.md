# How Strata fits together

Strata turns SQL into reports. An author writes a **build script** that pulls data
from source systems into a **datamodule** (a DuckDB database). **Reports** are
SELECT queries over a datamodule, served as web pages and as data files that Excel
can refresh.

```
  Connections ──┐  SQL Server (ODBC), PostgreSQL, SQLite
  Source files ─┼─▶ Build script ──▶ Version ──▶ live
  Dependencies ─┘   (DuckDB SQL)     v1 v2 v3     (the version reports read)
                                                   │
                                     Reports: SELECT queries with $arguments
                                                   │
                  ┌────────────────────────────────┼─────────────────────────┐
                  ▼                                ▼                         ▼
          /r/<id>.html                 /r/<id>.parquet .csv          Excel / PowerQuery
          browser, logged in           .json .xlsx                   ?key=<API key>

  strata-worker  runs every build (queued by the Build button, a schedule, or a
                 report read of stale data) and fires schedules.
  strata-web     serves pages and data; it never builds.
```

## The pieces

**Datamodule.** A named DuckDB database such as `finance/monthly`. It has a build
script, optional inputs, a TTL and a retention policy. See
[Build scripts](build-scripts.md). **Tags** (set in its form, from the tags an admin
makes under Admin, Tags) group datamodules: click one on the Datamodules page to see
only those with it.

**Build and version.** Each successful build writes a new, immutable **version**
and then makes it **live** in one step. Readers already using the old version keep
it, so a build never disturbs a report that is running. Old versions stay
available until retention removes them. See [Freshness and builds](freshness.md).

**Inputs.** A build script can read:

- uploaded **source files** (Excel, CSV, Parquet, …);
- other datamodules, as **dependencies**;
- external databases, through **connections** that an admin sets up.

**Report.** A single SELECT over the datamodule, with typed `$arguments` the
reader fills in. Editing a report needs no rebuild. See [Reports](reports.md).

**Check.** A report that looks for problems: rows it finds are exceptions. A
**gate** check also runs inside every build and stops bad data from going live.
See [Checks and runs](checks.md).

**Run.** One execution of a report or check, with its rows saved so the result can
be looked at later. See [Checks and runs](checks.md#runs).

**Report URL.** Every report is served at `/r/<id>.<format>`. The URL also carries
filters, sorting, search and paging. See [Report URLs](urls.md).

**API key.** A token that lets Excel or PowerQuery fetch a report's data without
logging in. See [API keys and Excel](api-keys.md).

**Schedule.** A recurrence rule that rebuilds a datamodule ahead of time, for
example every weekday at 06:00. See [Schedules](schedules.md).

## Freshness in one paragraph

A datamodule's **TTL** is how old its data may get. When a report is read and the
data is older than the TTL, Strata asks the worker for a rebuild. The report waits a
short while for it, and otherwise serves the previous version marked as stale. A
build that fails leaves the previous version live, and the datamodule's alert list
hears about it. See [Freshness and builds](freshness.md#alerts).

## Finding datamodules

The **Datamodules** page lists the datamodules you own (an admin: all of them).

- **Search** finds a datamodule by any part of its path, description, tags or build
  script, or of one of its reports' names, descriptions and SQL. It matches any
  piece of text of 3 or more characters, ignoring case: `item` finds
  `checks/baditemadm` and a script reading `[Item]`. Several words must all be found.
  Under each path a line shows where the first word was found. The list follows as
  you type.
- **Tag** shows only the datamodules with that tag.
- **Folders:** each part of a path before the last is a link. `checks` in
  `checks/baditemadm` shows only the datamodules whose path starts `checks/`.

The page's address keeps the search, tag and folder, so it can be bookmarked or
sent.

## Paths

A datamodule's **path**, such as `finance/monthly`, names it on every page. It is
parts of letters, digits, `_`, `-` and `.`, separated by single `/`: no spaces, no
empty part, no `/` at the start or the end, and no part that is `.` or `..`. Two
datamodules cannot have the same path, ignoring case (`Finance/Monthly` and
`finance/monthly` clash).

A path is only a name: renaming a datamodule moves nothing on disk, and its reports'
links and Excel links keep working (they use ids). The rules keep folder views,
exported files and `--only 'checks/*'` patterns unambiguous. A path saved before the
rules keeps working; its owners see **Rename this datamodule** on its page, and
`strata-admin init-db` lists it, until it is changed.

## Deleting a datamodule

**Delete** on a datamodule's page removes all of it at once: its reports and their
formatting, schedules, saved runs, API keys (their Excel links stop working), tags,
uploaded files, every version and its folder on disk, and its read-audit rows. A
new datamodule made later at the same path starts empty and inherits nothing.

Before it deletes, Strata writes the datamodule's definition file to
`DATA_ROOT/_deleted/<UTC time>/` (for example
`_deleted/20261127T101500Z/checks/baditem.toml`). It stays there until someone
removes it by hand. `strata-admin import` of that file brings the setup back, and
the data rebuilds (see [Import and export](import-export.md#deleting)).

A delete is refused, and nothing is deleted, when:

- **another datamodule depends on it.** The page names each one, for example
  `checks/x uses ref/companies as companies`. Remove that dependency on its
  datamodule's page, or delete that datamodule too;
- **it is building or saving a run.** Try again when that has finished.

Its owners and the admins may delete it. **Delete…** on its page first shows what
goes: its reports, schedules, saved runs and the Excel links that stop working.

To **delete several**, tick them on the Datamodules page (the box in the heading ticks
every one shown, for example after a search or a tag) and press **Delete
selected…**. The same page lists what goes, and the delete is refused, with nothing
deleted, when any of them cannot go. Datamodules that depend on each other may be
deleted together. You must own every one you tick.

## The Reports, Datamodules and Checks pages

**Reports** (the home page) lists every report you can open, **Datamodules** every
datamodule you own, and **Checks** every check you can open. All three are tables
that work the same way:

- **Search** finds rows by any of their text, in any case: on Reports and Checks a
  report's name, description, SQL, datamodule and tags; on Datamodules a path,
  description, tags, build script and its reports. Every word of three or more
  characters must be found. A match outside the name shows where it was found.
- **Any tag** keeps the rows with that tag. Click a tag in the table for the same.
- **A folder:** click a part of a datamodule's path (`finance` in
  `finance/monthly`) to see only what is under it; **all folders** goes back.
- **Sort** by clicking a column heading; click it again for the other direction.
  ▲ or ▼ marks the sorted column. Rows without a value come last.
- **Export xlsx** downloads the rows shown, in the order shown, as an Excel
  workbook. It also has columns the table leaves out, such as each report's
  description and address.

Checks also filters by severity, and **Flagged only** shows the checks whose latest
run found rows. Each search, filter and sort is part of the page's address, so a
bookmark or a shared link opens the same list.

## Where the files are

A datamodule's files are in its own folder under the data folder (`DATA_ROOT`):
`<first two characters of its uuid>/<its uuid>/`, shown under **Files** at the end of
its page. It holds `versions/` (one DuckDB file per kept version), `sources/` (the
uploaded files) and `runs/` (the saved runs' rows). The folder is named by the uuid,
never the path, so renaming a datamodule moves nothing. Admins also see where the
data folder is.

## Who does what

- **Owners** of a datamodule write its build script and reports in SQL. **Writers**
  (the `strata-writers` group) create datamodules and own what they create.
- **Viewers** of a datamodule open its reports in the browser or refresh them in
  Excel. The home page lists every report you can open.
- **Admins** can do everything, and also manage connections and settings. See
  [Access](access.md) and [Settings](settings.md).
