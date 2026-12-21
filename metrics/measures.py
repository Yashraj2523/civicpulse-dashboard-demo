"""The five measures. Each is defined here once; no other file calculates them.

Input contract (DuckDB). The warehouse tables provide these:

  complaints(complaint_no, comp_type, zone, registered_at, stopped_at)
      One accepted complaint per row, times in IST. stopped_at is when the clock
      stopped (Q2, Q19); NULL while open.
  targets(comp_type, valid_from, valid_to, hours, clock)
      Time allowed by registration date (Q18). valid_to is exclusive, NULL means
      still valid. clock is '24X7' or 'WORKING'.

Incidents use the same functions: pass a table with one row per incident
(registered_at = first complaint, stopped_at = when 90% were resolved, Q5).

A period is [start, end): start is included, end is not. Complaints belong to the
period they were REGISTERED in (business rule 1), so loading later months does not
change an earlier month.

A row whose stopped_at is before registered_at is a data error (Q20, Q21): it
counts in volume, is left out of every time figure and is counted by bad_dates().
"""
from dataclasses import dataclass

# Open client points: named settings, not decisions.
# Q3: what "% within time" is divided by.
DENOMINATORS = ("all_registered", "resolved")
DENOMINATOR = "all_registered"
# Q17: the BRD is the reference until confirmed, so working hours.
CONTAMINATED_WATER_CLOCK = "WORKING"

HOURS = "date_diff('second', registered_at, stopped_at) / 3600.0"
USABLE = "stopped_at >= registered_at"


def _where(start, end, comp_type, zone):
    """The period and the dashboard filters, as SQL plus its parameters."""
    sql = "registered_at >= ? AND registered_at < ?"
    params = [start, end]
    if comp_type is not None:
        sql += " AND comp_type = ?"
        params.append(comp_type)
    if zone is not None:
        sql += " AND zone = ?"
        params.append(zone)
    return sql, params


def _one(con, select, table, where, params):
    if not table.isidentifier():
        raise ValueError(f"Not a table name: {table}")
    return con.execute(f"SELECT {select} FROM {table} WHERE {where}", params).fetchone()[0]


def volume(con, start, end, comp_type=None, zone=None, table="complaints"):
    """Number of complaints registered in the period."""
    where, params = _where(start, end, comp_type, zone)
    return _one(con, "count(*)", table, where, params)


def bad_dates(con, start, end, comp_type=None, zone=None, table="complaints"):
    """Number stopped before they were registered. Show it next to time figures."""
    where, params = _where(start, end, comp_type, zone)
    return _one(con, f"count(*) FILTER (WHERE NOT ({USABLE}))", table, where, params)


def median_hours(con, start, end, comp_type=None, zone=None, table="complaints"):
    """Median elapsed hours from registration to clock stop. None if no usable row."""
    where, params = _where(start, end, comp_type, zone)
    return _one(con, f"quantile_cont({HOURS}, 0.5) FILTER (WHERE {USABLE})",
                table, where, params)


def p90_hours(con, start, end, comp_type=None, zone=None, table="complaints"):
    """90th percentile (interpolated) of elapsed hours. None if no usable row."""
    where, params = _where(start, end, comp_type, zone)
    return _one(con, f"quantile_cont({HOURS}, 0.9) FILTER (WHERE {USABLE})",
                table, where, params)


def open_backlog(con, at, comp_type=None, zone=None, table="complaints"):
    """Number registered before the moment `at` and not stopped by then.

    For the end of a day, pass midnight at the start of the next day.
    """
    where, params = _where("0001-01-01", at, comp_type, zone)
    where += " AND (stopped_at IS NULL OR stopped_at >= ?)"
    return _one(con, "count(*)", table, where, params + [at])


@dataclass
class Share:
    within: int       # resolved within the time allowed
    of: int           # the denominator
    percent: float    # one decimal (business rule 8), None if of == 0
    bad_dates: int    # left out: data error
    no_clock: int     # left out: working-hours clock or no target


def share_within_time(con, start, end, comp_type=None, zone=None, table="complaints",
                      denominator=DENOMINATOR,
                      contaminated_water_clock=CONTAMINATED_WATER_CLOCK):
    """Share of complaints resolved within the time allowed for their type.

    Only the 24x7 clock is computed. The working-hours clock is not agreed
    (Q7, Q22, Q23), so those rows are left out and reported in `no_clock`.
    """
    if denominator not in DENOMINATORS:
        raise ValueError(f"Unknown denominator: {denominator}")
    if not table.isidentifier():
        raise ValueError(f"Not a table name: {table}")
    where, params = _where(start, end, comp_type, zone)

    within, of, bad, no_clock = con.execute(f"""
        WITH rows AS (
            SELECT c.registered_at, c.stopped_at, t.hours,
                   CASE WHEN c.comp_type = 'CONTAMINATED WATER' THEN ?
                        ELSE t.clock END AS clock
            FROM (SELECT * FROM {table} WHERE {where}) c
            LEFT JOIN targets t
              ON t.comp_type = c.comp_type
             AND c.registered_at >= t.valid_from
             AND (t.valid_to IS NULL OR c.registered_at < t.valid_to)
        ), marked AS (
            SELECT *,
                   coalesce(stopped_at < registered_at, false) AS is_bad,
                   coalesce(clock = '24X7', false) AS has_clock
            FROM rows
        )
        SELECT
            count(*) FILTER (WHERE has_clock AND NOT is_bad AND {HOURS} <= hours),
            count(*) FILTER (WHERE has_clock AND NOT is_bad
                             AND (? = 'all_registered' OR stopped_at IS NOT NULL)),
            count(*) FILTER (WHERE is_bad),
            count(*) FILTER (WHERE NOT is_bad AND NOT has_clock)
        FROM marked
    """, [contaminated_water_clock, *params, denominator]).fetchone()

    percent = round(100 * within / of, 1) if of else None
    return Share(within, of, percent, bad, no_clock)
