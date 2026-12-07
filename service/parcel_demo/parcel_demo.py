"""Local parcel workflow fixture. It has no HTTP entry point or carrier client."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


OWNERS = {"DEMO-A", "DEMO-B"}
TRACK_ORDER = {"pending": 0, "picked_up": 1, "in_transit": 2, "carrier_delivered": 3}
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DEMO_QUOTE = {
    "source": "synthetic_fixture",
    "carrier": "DEMO-SF",
    "origin": "DEMO-ORIGIN",
    "destination": "DEMO-CAMPUS",
    "weight_kg": 3,
    "fee_cents": 1700,
    "currency": "CNY",
    "estimated_hours": 24,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    request_id TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    UNIQUE (owner, request_id)
);
CREATE TABLE IF NOT EXISTS shipments (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    carrier TEXT NOT NULL DEFAULT 'DEMO-SF' CHECK (carrier = 'DEMO-SF'),
    waybill TEXT NOT NULL,
    quote_id TEXT REFERENCES quotes(id),
    last_event TEXT NOT NULL DEFAULT 'pending'
        CHECK (last_event IN ('pending', 'picked_up', 'in_transit', 'carrier_delivered')),
    UNIQUE (carrier, waybill)
);
CREATE TABLE IF NOT EXISTS dispatches (
    id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL UNIQUE REFERENCES shipments(id),
    status TEXT NOT NULL DEFAULT 'unassigned'
        CHECK (status IN ('unassigned', 'assigned', 'ready', 'picked_up')),
    pickup_point TEXT,
    pickup_window TEXT,
    building TEXT
);
CREATE TABLE IF NOT EXISTS assignment_requests (
    shipment_id TEXT NOT NULL REFERENCES dispatches(shipment_id),
    request_id TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY (shipment_id, request_id)
);
"""


class OwnershipConflict(ValueError):
    """The requested action would use another demo identity's record."""


def fixture_id(kind):
    return f"DEMO-{kind}-{uuid4().hex}"


def validate_owner(owner):
    if not isinstance(owner, str) or owner not in OWNERS:
        raise ValueError("Use a configured synthetic identity")


def normalize_waybill(waybill):
    normalized = waybill.strip().upper() if isinstance(waybill, str) else ""
    if not re.fullmatch(r"DEMO-[A-Z0-9][A-Z0-9-]{0,30}", normalized):
        raise ValueError("Use a synthetic DEMO- waybill")
    return normalized


class DemoStore:
    def __init__(self, path):
        self.path = Path(path)
        with self._connection() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _connection(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def quote(self, owner, request_id):
        validate_owner(owner)
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ValueError("Use a synthetic request identifier")
        with self._connection(write=True) as db:
            db.execute(
                "INSERT INTO quotes (id, owner, request_id, snapshot) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(owner, request_id) DO NOTHING",
                (fixture_id("Q"), owner, request_id, json.dumps(DEMO_QUOTE)),
            )
            row = db.execute(
                "SELECT id, snapshot FROM quotes WHERE owner = ? AND request_id = ?", (owner, request_id)
            ).fetchone()
        return {"quote_id": row["id"], "status": "quoted", **json.loads(row["snapshot"])}

    @staticmethod
    def _shipment(db, *, shipment_id=None, waybill=None):
        return db.execute(
            "SELECT s.*, d.id AS dispatch_id, d.status AS dispatch_status, "
            "d.pickup_point, d.pickup_window, d.building FROM shipments s "
            "LEFT JOIN dispatches d ON d.shipment_id = s.id "
            "WHERE s.id = ? OR (s.carrier = 'DEMO-SF' AND s.waybill = ?)",
            (shipment_id, waybill),
        ).fetchone()

    @staticmethod
    def _result(row):
        return {
            "shipment_id": row["id"],
            "quote_id": row["quote_id"],
            "status": "pending" if row["last_event"] == "pending" else "verified",
            "tracking_event": row["last_event"],
            "dispatch_id": row["dispatch_id"],
            "dispatch_status": row["dispatch_status"],
        }

    def confirm(self, owner, waybill, *, quote_id=None):
        """Record that a demo student says they have already shipped the parcel."""
        validate_owner(owner)
        waybill = normalize_waybill(waybill)
        if quote_id is not None and not isinstance(quote_id, str):
            raise ValueError("Use a synthetic quote identifier")
        with self._connection(write=True) as db:
            if quote_id is not None and not db.execute(
                "SELECT 1 FROM quotes WHERE id = ? AND owner = ?", (quote_id, owner)
            ).fetchone():
                raise OwnershipConflict("This quote is unavailable to the current demo identity")
            db.execute(
                "INSERT INTO shipments (id, owner, waybill, quote_id) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(carrier, waybill) DO NOTHING",
                (fixture_id("S"), owner, waybill, quote_id),
            )
            row = self._shipment(db, waybill=waybill)
            if row["owner"] != owner:
                raise OwnershipConflict("This registration requires a staff review")
            return self._result(row)

    def track(self, waybill, event):
        """Apply trusted test evidence from the operator running the fixture."""
        waybill = normalize_waybill(waybill)
        if not isinstance(event, str) or event not in TRACK_ORDER:
            raise ValueError("Unknown synthetic tracking event")
        with self._connection(write=True) as db:
            row = self._shipment(db, waybill=waybill)
            if row is None:
                raise ValueError("Confirm the demo shipment before adding evidence")
            if TRACK_ORDER[event] > TRACK_ORDER[row["last_event"]]:
                db.execute("UPDATE shipments SET last_event = ? WHERE id = ?", (event, row["id"]))
                db.execute(
                    "INSERT INTO dispatches (id, shipment_id) VALUES (?, ?) "
                    "ON CONFLICT(shipment_id) DO NOTHING",
                    (fixture_id("D"), row["id"]),
                )
            return self._result(self._shipment(db, shipment_id=row["id"]))

    def assign(self, shipment_id, pickup_point, pickup_window, building, *, request_id=None):
        """Set a demo pickup location and hours before the staff receipt event."""
        details = (pickup_point, pickup_window, building)
        if not all(isinstance(value, str) and 0 < len(value.strip()) <= 100 for value in details):
            raise ValueError("Provide a demo pickup point, window and building")
        if request_id is not None and (
            not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)
        ):
            raise ValueError("Use a synthetic request identifier")
        details = tuple(map(str.strip, details))
        with self._connection(write=True) as db:
            if request_id is not None:
                snapshot = json.dumps(details)
                previous = db.execute(
                    "SELECT details FROM assignment_requests WHERE shipment_id = ? AND request_id = ?",
                    (shipment_id, request_id),
                ).fetchone()
                if previous is not None:
                    if previous["details"] != snapshot:
                        raise ValueError("Assignment request ID already used with different details")
                    return {"shipment_id": shipment_id, "status": self._dispatch_status(db, shipment_id)}

            changed = db.execute(
                "UPDATE dispatches SET status = 'assigned', pickup_point = ?, pickup_window = ?, building = ? "
                "WHERE shipment_id = ? AND status IN ('unassigned', 'assigned')",
                (*details, shipment_id),
            ).rowcount
            state = "assigned" if changed else self._dispatch_status(db, shipment_id)
            if request_id is not None:
                db.execute(
                    "INSERT INTO assignment_requests (shipment_id, request_id, details) VALUES (?, ?, ?)",
                    (shipment_id, request_id, snapshot),
                )
            return {"shipment_id": shipment_id, "status": state}

    @staticmethod
    def _dispatch_status(db, shipment_id):
        row = db.execute("SELECT status FROM dispatches WHERE shipment_id = ?", (shipment_id,)).fetchone()
        if row is None:
            raise ValueError("No verified demo dispatch is available")
        return row["status"]

    def receive(self, shipment_id):
        """Record a staff-confirmed campus receipt."""
        with self._connection(write=True) as db:
            state = self._dispatch_status(db, shipment_id)
            if state == "unassigned":
                raise ValueError("Assign a pickup location before confirming receipt")
            if state == "assigned":
                db.execute("UPDATE dispatches SET status = 'ready' WHERE shipment_id = ?", (shipment_id,))
                state = "ready"
            return {"shipment_id": shipment_id, "status": state}

    def pickup(self, owner, shipment_id):
        """Record a demo owner's collection after confirmed campus receipt."""
        validate_owner(owner)
        with self._connection(write=True) as db:
            row = self._shipment(db, shipment_id=shipment_id)
            if row is None or row["owner"] != owner:
                raise OwnershipConflict("This pickup is unavailable to the current demo identity")
            if row["dispatch_status"] not in ("ready", "picked_up"):
                raise ValueError("The demo parcel is not ready for collection")
            if row["dispatch_status"] == "ready":
                db.execute("UPDATE dispatches SET status = 'picked_up' WHERE shipment_id = ?", (shipment_id,))
            return {"shipment_id": shipment_id, "status": "picked_up"}

    def status(self, owner, shipment_id):
        validate_owner(owner)
        with self._connection() as db:
            row = self._shipment(db, shipment_id=shipment_id)
            if row is None or row["owner"] != owner:
                return None
            result = self._result(row)
            result["status"] = row["dispatch_status"] or result["status"]
            for field in ("pickup_point", "pickup_window", "building"):
                result[field] = row[field]
            return result


def run_demo():
    with TemporaryDirectory() as directory:
        store = DemoStore(Path(directory) / "parcel-demo.sqlite3")
        quote = store.quote("DEMO-A", "demo-request")
        shipment = store.confirm("DEMO-A", "DEMO-PARCEL-01", quote_id=quote["quote_id"])
        shipment_id = shipment["shipment_id"]
        events = [
            quote,
            shipment,
            store.track("DEMO-PARCEL-01", "picked_up"),
            store.assign(
                shipment_id, "DEMO-DESK-A", "09:00–17:00", "DEMO-BUILDING-1", request_id="DEMO-ASSIGN-01"
            ),
            store.receive(shipment_id),
            store.pickup("DEMO-A", shipment_id),
            store.status("DEMO-A", shipment_id),
        ]
        print(json.dumps(events, indent=2))


if __name__ == "__main__":
    run_demo()
