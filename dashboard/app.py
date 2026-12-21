"""CivicPulse operations dashboard (Streamlit).

Run from the repository root:
    streamlit run dashboard/app.py

Reads the warehouse tables complaints, targets and daily_summary. Every figure on
this page is calculated by metrics/measures.py, so there is one definition of each.
Data comes from data/civicpulse.duckdb, or dashboard/snapshot.duckdb when deployed
(see dashboard/make_snapshot.py), or the file named in the CIVICPULSE_DB variable.
"""
import os
import sys
from datetime import timedelta
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from metrics import measures  # noqa: E402

RANK_OPTIONS = {
    "Within time % (lowest first)": ("Within time %", True),
    "90th percentile hours (highest first)": ("90th pct hours", False),
    "Median hours (highest first)": ("Median hours", False),
    "Complaints (most first)": ("Complaints", False),
    "Open backlog (most first)": ("Open at end", False),
}


def find_database():
    candidates = [
        os.environ.get("CIVICPULSE_DB"),
        ROOT / "data" / "civicpulse.duckdb",
        ROOT / "dashboard" / "snapshot.duckdb",
    ]
    for path in candidates:
        if path and Path(path).exists():
            return Path(path)
    return None


@st.cache_data(show_spinner="Loading data...")
def load_frames(db_path: str, modified: float):
    con = duckdb.connect(db_path, read_only=True)
    try:
        complaints = con.execute(
            "SELECT complaint_no, comp_type, zone, registered_at, stopped_at FROM complaints"
        ).fetchdf()
        targets = con.execute(
            "SELECT comp_type, valid_from, valid_to, hours, clock FROM targets"
        ).fetchdf()
        has_daily = con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'daily_summary'"
        ).fetchone()[0]
        daily = (
            con.execute("SELECT day, zone, comp_type, received, resolved, open_count FROM daily_summary").fetchdf()
            if has_daily else pd.DataFrame(columns=["day", "zone", "comp_type", "received", "resolved", "open_count"])
        )
    finally:
        con.close()
    return complaints, targets, daily


def session_connection(complaints, targets, types, zones):
    """A private in-memory database for this run, holding only the selected complaints."""
    con = duckdb.connect()
    con.register("complaints_df", complaints)
    con.register("targets_df", targets)
    con.execute("CREATE TABLE complaints AS SELECT * FROM complaints_df")
    con.execute("CREATE TABLE targets AS SELECT * FROM targets_df")
    con.execute(
        "CREATE TABLE selected AS SELECT * FROM complaints "
        "WHERE list_contains(?, comp_type) AND list_contains(?, zone)",
        [list(types), list(zones)],
    )
    return con


def fmt(value, digits=1):
    return "n/a" if value is None or pd.isna(value) else f"{value:,.{digits}f}"


def zone_table(con, zones, start, end):
    rows = []
    for zone in zones:
        volume = measures.volume(con, start, end, zone=zone, table="selected")
        if volume == 0:
            continue
        share = measures.share_within_time(con, start, end, zone=zone, table="selected")
        rows.append({
            "Zone": zone,
            "Complaints": volume,
            "Median hours": measures.median_hours(con, start, end, zone=zone, table="selected"),
            "90th pct hours": measures.p90_hours(con, start, end, zone=zone, table="selected"),
            "Within time %": share.percent,
            "Open at end": measures.open_backlog(con, end, zone=zone, table="selected"),
            "Bad dates": share.bad_dates,
            "Working-hours rows left out": share.no_clock,
        })
    return pd.DataFrame(rows)


def main():
    st.set_page_config(page_title="CivicPulse – KJSL", layout="wide")
    st.title("CivicPulse – service analytics for Kshipra Jal Seva Limited")
    st.caption("Phase 1 operations dashboard. Figures come from metrics/measures.py.")

    db = find_database()
    if db is None:
        st.error("No data found. Run the pipeline (loader, build_warehouse.py, build_daily.py) "
                 "or create dashboard/snapshot.duckdb with dashboard/make_snapshot.py.")
        st.stop()

    complaints, targets, daily = load_frames(str(db), db.stat().st_mtime)
    if complaints.empty:
        st.error("The complaints table is empty.")
        st.stop()

    first = complaints["registered_at"].min().date()
    last = complaints["registered_at"].max().date()
    all_types = sorted(complaints["comp_type"].dropna().unique())
    all_zones = sorted(complaints["zone"].dropna().unique())

    st.sidebar.header("Filters")
    chosen = st.sidebar.date_input("Registered between", value=(first, last), min_value=first, max_value=last)
    types = st.sidebar.multiselect("Category (complaint type)", all_types, default=all_types)
    zones = st.sidebar.multiselect("Area (zone)", all_zones, default=all_zones)
    rank_label = st.sidebar.selectbox("Rank zones by", list(RANK_OPTIONS))

    if not isinstance(chosen, (tuple, list)) or len(chosen) != 2:
        st.info("Pick an end date to complete the date range.")
        st.stop()
    if not types or not zones:
        st.warning("Select at least one category and one area.")
        st.stop()

    start_day, end_day = chosen
    start = pd.Timestamp(start_day).to_pydatetime()
    end = pd.Timestamp(end_day + timedelta(days=1)).to_pydatetime()   # end is exclusive

    con = session_connection(complaints, targets, types, zones)
    try:
        share = measures.share_within_time(con, start, end, table="selected")
        columns = st.columns(5)
        columns[0].metric("Complaints", f"{measures.volume(con, start, end, table='selected'):,}")
        columns[1].metric("Median hours to close", fmt(measures.median_hours(con, start, end, table="selected")))
        columns[2].metric("90th percentile hours", fmt(measures.p90_hours(con, start, end, table="selected")))
        columns[3].metric("Closed within time allowed", "n/a" if share.percent is None else f"{share.percent}%")
        columns[4].metric("Open at end of period", f"{measures.open_backlog(con, end, table='selected'):,}")

        st.subheader("Zones ranked")
        table = zone_table(con, zones, start, end)
        if table.empty:
            st.info("No complaints match these filters.")
        else:
            column, ascending = RANK_OPTIONS[rank_label]
            table = table.sort_values(column, ascending=ascending, na_position="last").reset_index(drop=True)
            table.insert(0, "Rank", range(1, len(table) + 1))
            st.dataframe(table, hide_index=True, width="stretch")
    finally:
        con.close()

    st.subheader("Trend by day")
    if daily.empty:
        st.info("The daily table is not available. Run pipeline/build_daily.py.")
    else:
        day = pd.to_datetime(daily["day"])
        mask = (
            (day >= pd.Timestamp(start_day)) & (day <= pd.Timestamp(end_day))
            & daily["comp_type"].isin(types) & daily["zone"].isin(zones)
        )
        trend = daily[mask].assign(day=day[mask]).groupby("day")[["received", "resolved", "open_count"]].sum()
        if trend.empty:
            st.info("No daily figures for these filters.")
        else:
            left, right = st.columns(2)
            left.caption("Complaints received and resolved per day")
            left.line_chart(trend[["received", "resolved"]])
            right.caption("Open backlog at the end of each day")
            right.line_chart(trend[["open_count"]])

    with st.expander("How to read these figures"):
        st.markdown(
            "- Every figure counts complaints registered in the chosen period; a later month never changes an earlier one.\n"
            "- Hours are elapsed hours. Types on the working-hours clock are **not** shown in the within-time figure "
            "until the client confirms that clock (shown as *Working-hours rows left out*).\n"
            "- *Bad dates* are complaints whose clock stopped before they were registered. They are left out of every "
            "time figure and counted here.\n"
            "- Tanker requests are not complaints and are not included.\n"
            "- The incident view (one burst main = one incident) is not available yet; this page shows complaints."
        )


main()
