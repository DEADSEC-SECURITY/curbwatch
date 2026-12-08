"""Reconcile Syracuse's public ArcGIS export without touching monitored tickets."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import sqlite3

import httpx

from . import config
from .db import connect, init_db, now
from .streets import matched_key, street_key


FIELDS = (
    "ticket_number",
    "issued_date",
    "location",
    "description",
    "status",
    "amount",
    "LAT",
    "LONG",
)


class PublicTicketSyncError(Exception):
    pass


def request_json(client, url, **params):
    response = client.get(url, params={"f": "json", **params})
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("error"):
        raise PublicTicketSyncError("ArcGIS returned a query error")
    return data


def edit_time(layer):
    return (layer.get("editingInfo") or {}).get("dataLastEditDate") or None


@contextmanager
def sync_lock():
    # Native and container roles use the same single-host database and persistent volume.
    with config.DB_PATH.with_suffix(".public-sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def public_ticket_values(attributes, oid, streets):
    number = attributes["ticket_number"]
    if not isinstance(number, str) or not number.strip():
        raise PublicTicketSyncError("A city ticket is missing its displayed ticket number")
    source_ms = attributes["issued_date"]
    local = None
    if source_ms is not None:
        # Despite its UTC metadata, the export encodes Syracuse wall time as UTC.
        # The portal's issue fields agreed with this interpretation in both DST seasons.
        local = datetime.fromtimestamp(source_ms / 1000, timezone.utc).replace(
            tzinfo=config.PUBLIC_TICKET_TIMEZONE
        )
    issued = local.astimezone(timezone.utc) if local else None
    location = (attributes["location"] or "").strip() or None
    key = street_key(location) if location else None
    if key and key not in streets:
        streets[key] = matched_key(key) or key
    status = attributes["status"]
    outcome = (status or "").casefold()
    amount = attributes["amount"]
    return (
        number.strip(),
        attributes[oid],
        source_ms,
        issued.isoformat() if issued else None,
        local.date().isoformat() if local else None,
        local.hour if local else None,
        location,
        streets.get(key),
        attributes["description"],
        status,
        round(Decimal(str(amount)) * 100) if amount is not None else None,
        attributes["LAT"],
        attributes["LONG"],
        any(word in outcome for word in ("dismiss", "void", "cancel")),
    )


def stage_tickets(db, client, source, layer):
    query_url = source + "/query"
    oid = layer["objectIdField"]
    fields = {field["name"] for field in layer["fields"]}
    if not set((*FIELDS, oid)) <= fields:
        raise PublicTicketSyncError("The Syracuse ticket export schema has changed")
    # A changed provider encoding warrants a new audit before replacing the current snapshot.
    time_reference = layer.get("dateFieldsTimeReference") or {}
    if layer.get("datesInUnknownTimezone") or time_reference.get("timeZone", "UTC") != "UTC":
        raise PublicTicketSyncError("The Syracuse ticket export time reference has changed")
    expected = request_json(client, query_url, where="1=1", returnCountOnly="true")["count"]
    ids = request_json(client, query_url, where="1=1", returnIdsOnly="true")["objectIds"]
    if not expected or len(ids) != expected or len(set(ids)) != expected:
        raise PublicTicketSyncError("The Syracuse ticket export ID list does not match its count")
    ids.sort()
    db.execute("CREATE TEMP TABLE incoming_tickets AS SELECT * FROM public_tickets WHERE 0")
    db.execute("CREATE UNIQUE INDEX temp.incoming_ticket_number ON incoming_tickets(ticket_number)")
    batch_size = int(layer["maxRecordCount"])
    streets = {}
    for start in range(0, expected, batch_size):
        batch = ids[start : start + batch_size]
        data = request_json(
            client,
            query_url,
            where=f"{oid}>={batch[0]} AND {oid}<={batch[-1]}",
            orderByFields=f"{oid} ASC",
            resultRecordCount=batch_size,
            outFields=",".join((*FIELDS, oid)),
            returnGeometry="false",
        )
        rows = [feature["attributes"] for feature in data["features"]]
        if [row[oid] for row in rows] != batch:
            raise PublicTicketSyncError("ArcGIS returned an incomplete ticket batch")
        db.executemany(
            "INSERT INTO incoming_tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (public_ticket_values(row, oid, streets) for row in rows),
        )
    # TEMP staging can commit before taking a write lock on the main database.
    db.commit()
    updated = request_json(client, source)
    if edit_time(updated) != edit_time(layer):
        raise PublicTicketSyncError(
            "ArcGIS changed during the import; retry against the new version"
        )
    if request_json(client, query_url, where="1=1", returnCountOnly="true")["count"] != expected:
        raise PublicTicketSyncError("ArcGIS changed its ticket count during the import")


def sync_public_tickets(client=None, *, force=False):
    init_db(seed=False)
    with sync_lock() as acquired:
        if not acquired:
            return "A Syracuse ticket import is already running"
        source = config.PUBLIC_TICKET_SOURCE_URL
        try:
            if client is not None:
                return refresh_public_tickets(client, source, force)
            with httpx.Client(
                timeout=30, headers={"User-Agent": "Curbwatch (public ticket sync)"}
            ) as http:
                return refresh_public_tickets(http, source, force)
        except (
            PublicTicketSyncError,
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            ArithmeticError,
            sqlite3.Error,
        ) as exc:
            if isinstance(exc, PublicTicketSyncError):
                message = str(exc)
            elif isinstance(exc, httpx.HTTPStatusError):
                message = f"ArcGIS returned HTTP {exc.response.status_code}"
            else:
                message = type(exc).__name__
            with connect() as db:
                db.execute(
                    """INSERT INTO public_ticket_sync(id,source_url,checked_at,error) VALUES (1,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at,error=excluded.error""",
                    (source, now(), message),
                )
            raise PublicTicketSyncError(message) from exc


def refresh_public_tickets(client, source, force):
    layer = request_json(client, source)
    edit_ms = edit_time(layer)
    with connect() as db:
        previous = db.execute("SELECT * FROM public_ticket_sync WHERE id=1").fetchone()
        if (
            not force
            and edit_ms
            and previous
            and previous["imported_at"]
            and previous["source_url"] == source
            and previous["data_edit_ms"] == edit_ms
        ):
            db.execute("UPDATE public_ticket_sync SET checked_at=?,error=NULL WHERE id=1", (now(),))
            return "Syracuse's public ticket dataset is current"
        stage_tickets(db, client, source, layer)
        first, latest, count, excluded = db.execute(
            "SELECT min(local_date),max(local_date),count(*),sum(excluded) FROM incoming_tickets"
        ).fetchone()
        if not first:
            raise PublicTicketSyncError("The Syracuse export contains no usable issue dates")
        db.execute("DELETE FROM public_tickets")
        db.execute("INSERT INTO public_tickets SELECT * FROM incoming_tickets")
        timestamp = now()
        db.execute(
            """INSERT INTO public_ticket_sync VALUES (1,?,?,?,?,?,?,?,?,NULL)
            ON CONFLICT(id) DO UPDATE SET
                source_url=excluded.source_url,data_edit_ms=excluded.data_edit_ms,
                checked_at=excluded.checked_at,imported_at=excluded.imported_at,
                first_issue_date=excluded.first_issue_date,latest_issue_date=excluded.latest_issue_date,
                row_count=excluded.row_count,excluded_count=excluded.excluded_count,error=NULL""",
            (source, edit_ms, timestamp, timestamp, first, latest, count, excluded),
        )
    return f"Imported {count:,} Syracuse parking tickets through {latest}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force", action="store_true", help="Reconcile even if ArcGIS is unchanged"
    )
    args = parser.parse_args()
    try:
        print(sync_public_tickets(force=args.force))
    except PublicTicketSyncError as exc:
        raise SystemExit(f"Syracuse ticket sync failed: {exc}") from exc


if __name__ == "__main__":
    main()
