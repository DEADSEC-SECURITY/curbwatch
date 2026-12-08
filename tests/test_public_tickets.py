from datetime import datetime
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import config, tasks
from backend.db import connect, upsert_ticket
from backend.portal import normalize_ticket
from backend.public_tickets import FIELDS, PublicTicketSyncError, sync_public_tickets
from backend.shared import app as viewer


def test_public_sync_is_atomic_and_uses_displayed_number(client, raw_ticket, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_TICKET_SOURCE_URL", "https://arcgis.example/layer")
    rows = [
        feature(1, "00017", "2026-11-08T08:00:00Z"),
        feature(2, "00018", "2026-11-08T08:03:00Z"),
        feature(3, "00019", "2026-11-22T08:00:00Z", status="Dismissed"),
        feature(4, "00020", "2026-11-29T08:00:00Z", location=None),
        feature(5, "00021", "2026-12-05T08:00:00Z"),
    ]
    state = {"edit": 100, "fail_second_page": False, "pages": 0}

    def handler(request):
        payload = {
            "editingInfo": {"dataLastEditDate": state["edit"]},
            "objectIdField": "ObjectId",
            "fields": [{"name": name} for name in (*FIELDS, "ObjectId")],
            "maxRecordCount": 2,
            "dateFieldsTimeReference": {"timeZone": "UTC"},
        }
        params = request.url.params
        if params.get("returnCountOnly"):
            payload = {"count": len(rows)}
        elif params.get("returnIdsOnly"):
            payload = {"objectIds": [row["ObjectId"] for row in reversed(rows)]}
        elif "where" in params:
            state["pages"] += 1
            query = params["where"]
            batch = [
                row
                for row in rows
                if int(query.split(">=")[1].split()[0])
                <= row["ObjectId"]
                <= int(query.split("<=")[1])
            ]
            if state["fail_second_page"] and batch[0]["ObjectId"] == 3:
                return httpx.Response(200, json={"error": {"message": "test failure"}})
            payload = {"features": [{"attributes": row} for row in batch]}
        return httpx.Response(200, json=payload)

    raw_ticket["ticket_number"] = "00017"
    with connect() as db:
        car_id = db.execute(
            "INSERT INTO cars(name,plate,created_at) VALUES ('Test','TEST123','2026-11-01')"
        ).lastrowid
        upsert_ticket(db, car_id, normalize_ticket(raw_ticket))

    with httpx.Client(transport=httpx.MockTransport(handler)) as arcgis:
        assert sync_public_tickets(arcgis).startswith("Imported 5")
        assert sync_public_tickets(arcgis).endswith("is current")
        assert state["pages"] == 3
        ticket = client.get("/api/tickets").json()[0]
        assert ticket["ticket_number"] == ticket["public_record"]["ticket_number"] == "00017"
        assert ticket["fine_cents"] == 2500
        assert ticket["public_record"]["fine_cents"] == 4500
        assert ticket["public_record"]["issued_at"] == "2026-11-08T13:00:00+00:00"
        assert ticket["issued_at"] != ticket["public_record"]["issued_at"]

        query = "day=2026-12-06&hour=8&history_days=30"
        activity = client.get(f"/api/activity?{query}").json()
        assert activity["source"] == "syracuse_public"
        assert activity["dataset"]["excluded_count"] == 1
        assert activity["period"]["ticket_count"] == 4
        assert activity["unmapped_tickets"] == 1
        assert activity["hourly_counts"][8] == 4
        street = activity["streets"][0]
        assert street["observed_days"] == 4
        assert street["sample_tickets"] == 2
        assert street["distinct_days"] == 1
        assert street["score"] == 0.25
        assert (
            client.get(f"/api/activity?{query}&car_id={car_id}").json()["source"]
            == "monitored_plates"
        )
        share = client.post("/api/shares", json={"name": "City preview"})
        assert share.status_code == 201
        token = urlsplit(share.json()["url"]).fragment
        shared = TestClient(viewer).get(
            f"/api/shared/activity?{query}", headers={"Authorization": f"Bearer {token}"}
        )
        assert shared.status_code == 200
        assert shared.json()["source"] == "syracuse_public"
        assert "00017" not in shared.text
        assert "TEST123" not in shared.text

        rows[0]["amount"] = 50
        state.update(edit=101, fail_second_page=True)
        with pytest.raises(PublicTicketSyncError, match="query error"):
            sync_public_tickets(arcgis)
        activity = client.get(f"/api/activity?{query}").json()
        assert activity["dataset"]["row_count"] == 5
        assert activity["dataset"]["sync_failed"]
        assert client.get("/api/tickets").json()[0]["public_record"]["fine_cents"] == 4500
        state["fail_second_page"] = False
        rows.pop()
        assert sync_public_tickets(arcgis).startswith("Imported 4")
        assert client.get("/api/tickets").json()[0]["public_record"]["fine_cents"] == 5000

    with connect() as db:
        assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM email_outbox").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM public_tickets WHERE ticket_number='00021'").fetchone()


def feature(oid, number, at, *, status="Issued", location="100 WAVERLY AVE"):
    return {
        "ObjectId": oid,
        "ticket_number": number,
        "issued_date": int(datetime.fromisoformat(at).timestamp() * 1000),
        "location": location,
        "description": "Parking violation",
        "status": status,
        "amount": 45,
        "LAT": None,
        "LONG": None,
    }


def test_public_sync_and_plate_checks_have_separate_schedules():
    schedule = tasks.app.conf.beat_schedule
    assert schedule["scheduled-ticket-check"]["schedule"].minute == {0, 30}
    nightly = schedule["nightly-public-tickets"]["schedule"]
    assert (nightly.hour, nightly.minute) == ({0}, {0})
    assert tasks.app.conf.timezone == "America/New_York"
    assert tasks.app.amqp.router.route({}, "parking.sync_public_tickets")["queue"].name == (
        config.PUBLIC_TICKET_QUEUE
    )
    assert config.PUBLIC_TICKET_QUEUE != config.TASK_QUEUE
