"""Unweighted ticket-day frequencies within an explicitly selected history period."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Literal, Annotated
from pydantic import BeforeValidator

from .config import TIMEZONE, DEFAULT_HISTORY_DAYS, PUBLIC_TICKET_TIMEZONE
from .streets import matched_key, street_index

NY = ZoneInfo(TIMEZONE)
HistoryDays = Annotated[Literal[0, 7, 30, 90, 180, 365], BeforeValidator(int)]


def activity_level(score):
    if score is None:
        return "insufficient"
    return "high" if score >= 0.6 else "moderate" if score >= 0.25 else "low"


def activity(tickets, selected_date, hour, history_days=DEFAULT_HISTORY_DAYS):
    if history_days not in (0, 7, 30, 90, 180, 365):
        raise ValueError("Choose a supported history period.")
    start = selected_date - timedelta(days=history_days - 1) if history_days else None
    grouped = defaultdict(list)
    hourly = [0] * 24
    undated = unmapped = unverified = eligible = 0
    earliest = None
    for ticket in tickets:
        if not ticket["issued_at"]:
            undated += 1
            continue
        if ticket.get("time_source") != "ticket_issue_date":
            unverified += 1
            continue
        issued = datetime.fromisoformat(ticket["issued_at"]).astimezone(NY)
        # Exploring the past never includes later days, including in all-history mode.
        if issued.date() > selected_date:
            continue
        earliest = min(earliest, issued.date()) if earliest else issued.date()
        included = start is None or issued.date() >= start
        if included:
            hourly[issued.hour] += 1
            eligible += 1
        key = matched_key(ticket["street_key"])
        if not key and included:
            unmapped += 1
        grouped[key or ticket["street_key"]].append((ticket, issued, included))
    summaries, features = [], []
    for key, records in grouped.items():
        current = [(ticket, issued) for ticket, issued, included in records if included]
        samples = [(ticket, issued) for ticket, issued in current if issued.hour == hour]
        sample_days = len({issued.date() for _, issued in samples})
        observed_days = len({issued.date() for _, issued in current})
        frequency = sample_days / observed_days if observed_days else None
        enough = len(samples) >= 3 and sample_days >= 2
        score = frequency if enough else None
        summary = {
            "street_key": key,
            "name": records[0][0]["location_name"],
            "total_tickets": len(records),
            "period_tickets": len(current),
            "sample_tickets": len(samples),
            "distinct_days": sample_days,
            "observed_days": observed_days,
            "observed_day_fraction": round(frequency, 3) if frequency is not None else None,
            "tickets_per_observed_day": round(len(samples) / observed_days, 3)
            if observed_days
            else None,
            "score": round(score, 3) if score is not None else None,
            "level": activity_level(score),
            "confidence": "moderate" if enough else "limited",
            "basis": "Exact hour, all weekdays; every ticket counts equally",
            "last_ticket_at": max(issued for _, issued, _ in records).isoformat(),
            "mapped": key in street_index(),
            "precision": "street",
        }
        summaries.append(summary)
        for feature in street_index().get(key, []):
            features.append({**feature, "properties": {**feature["properties"], **summary}})
    summaries.sort(
        key=lambda value: (
            value["score"] if value["score"] is not None else -1,
            value["sample_tickets"],
            value["period_tickets"],
            value["total_tickets"],
        ),
        reverse=True,
    )
    period_start = start or earliest or selected_date
    return {
        "type": "FeatureCollection",
        "source": "monitored_plates",
        "features": features,
        "streets": summaries,
        "hourly_counts": hourly,
        "undated_tickets": undated,
        "unmapped_tickets": unmapped,
        "unverified_tickets": unverified,
        "date": selected_date.isoformat(),
        "hour": hour,
        "timezone": TIMEZONE,
        "period": {
            "history_days": history_days,
            "start": period_start.isoformat(),
            "end": selected_date.isoformat(),
            "ticket_count": eligible,
            "all_history": history_days == 0,
        },
        "model": "Unweighted fraction of a street’s ticketed days with a ticket in the exact selected hour. "
        "Only the selected history period is used. Not officer-presence probability.",
    }


def public_activity(db, selected_date, hour, history_days):
    state = db.execute("SELECT * FROM public_ticket_sync WHERE id=1").fetchone()
    if not state or not state["imported_at"]:
        return None
    first = date.fromisoformat(state["first_issue_date"])
    latest = date.fromisoformat(state["latest_issue_date"])
    start = (
        selected_date - timedelta(days=history_days - 1)
        if history_days
        else min(first, selected_date)
    )
    coverage_start = max(start, first)
    # The selected day and the newest issue day may be partial. Use earlier dates for the estimate.
    coverage_end = min(selected_date, latest) - timedelta(days=1)
    offset = (selected_date.weekday() - coverage_start.weekday()) % 7
    first_comparable = coverage_start + timedelta(days=offset)
    comparable_days = max(0, (coverage_end - first_comparable).days // 7 + 1)
    params = {
        "start": start.isoformat(),
        "end": selected_date.isoformat(),
        "coverage_start": coverage_start.isoformat(),
        "coverage_end": coverage_end.isoformat(),
        "weekday": str(selected_date.isoweekday() % 7),
        "hour": hour,
    }
    index = street_index()
    # Read only grouped data. Playback requests never materialize citywide ticket rows in Python.
    rows = db.execute(
        """
        WITH street_totals AS (
            SELECT street_key, min(location) AS location, max(issued_at) AS last_ticket_at,
                   count(*) AS total_tickets, sum(local_date >= :start) AS period_tickets
            FROM public_tickets
            WHERE local_date <= :end AND excluded=0 AND street_key IS NOT NULL
            GROUP BY street_key
        ), samples AS (
            SELECT street_key, count(*) AS sample_tickets, count(DISTINCT local_date) AS distinct_days
            FROM public_tickets
            WHERE local_date BETWEEN :coverage_start AND :coverage_end AND excluded=0
              AND local_hour=:hour AND strftime('%w', local_date)=:weekday
              AND street_key IS NOT NULL
            GROUP BY street_key
        )
        SELECT street_totals.*, coalesce(samples.sample_tickets,0) AS sample_tickets,
               coalesce(samples.distinct_days,0) AS distinct_days
        FROM street_totals LEFT JOIN samples USING(street_key)
        """,
        params,
    )
    summaries, features = [], []
    for row in rows:
        key = row["street_key"]
        mapped = key in index
        frequency = row["distinct_days"] / comparable_days if comparable_days else None
        enough = mapped and comparable_days >= 4 and row["period_tickets"] > 0
        score = frequency if enough else None
        summary = {
            **{
                field: row[field]
                for field in (
                    "street_key",
                    "total_tickets",
                    "period_tickets",
                    "sample_tickets",
                    "distinct_days",
                    "last_ticket_at",
                )
            },
            "name": index[key][0]["properties"]["name"] if mapped else row["location"],
            "observed_days": comparable_days,
            "observed_day_fraction": round(frequency, 3) if frequency is not None else None,
            "tickets_per_observed_day": round(row["sample_tickets"] / comparable_days, 3)
            if comparable_days
            else None,
            "score": round(score, 3) if score is not None else None,
            "level": activity_level(score),
            "confidence": "moderate" if enough else "limited",
            "basis": f"Historical ticket frequency on {selected_date.strftime('%A')}s at this hour",
            "mapped": mapped,
            "precision": "street",
        }
        summaries.append(summary)
        for feature in index.get(key, []):
            features.append({**feature, "properties": {**feature["properties"], **summary}})
    summaries.sort(
        key=lambda item: (
            item["score"] if item["score"] is not None else -1,
            item["sample_tickets"],
            item["period_tickets"],
            item["total_tickets"],
        ),
        reverse=True,
    )
    hourly = [0] * 24
    unmapped = 0
    for row in db.execute(
        """SELECT local_hour, street_key, count(*) AS n FROM public_tickets
           WHERE local_date BETWEEN :start AND :end AND excluded=0
           GROUP BY local_hour, street_key""",
        params,
    ):
        hourly[row["local_hour"]] += row["n"]
        if row["street_key"] not in index:
            unmapped += row["n"]
    return {
        "type": "FeatureCollection",
        "source": "syracuse_public",
        "features": features,
        "streets": summaries,
        "hourly_counts": hourly,
        "undated_tickets": db.execute(
            "SELECT count(*) FROM public_tickets WHERE local_date IS NULL"
        ).fetchone()[0],
        "unmapped_tickets": unmapped,
        "unverified_tickets": 0,
        "date": selected_date.isoformat(),
        "hour": hour,
        "timezone": PUBLIC_TICKET_TIMEZONE.key,
        "period": {
            "history_days": history_days,
            "start": start.isoformat(),
            "end": selected_date.isoformat(),
            "ticket_count": sum(hourly),
            "all_history": history_days == 0,
        },
        "dataset": {
            **{
                field: state[field]
                for field in (
                    "first_issue_date",
                    "latest_issue_date",
                    "checked_at",
                    "imported_at",
                    "row_count",
                    "excluded_count",
                )
            },
            "sync_failed": bool(state["error"]),
        },
        "model": "Share of earlier covered dates on the same weekday with a published ticket "
        "on this street at this hour. This describes recorded street activity.",
    }
