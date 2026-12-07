import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from parcel_demo import DEMO_QUOTE, DemoStore, OwnershipConflict


class ParcelDemoTests(unittest.TestCase):
    owner = "DEMO-A"
    stranger = "DEMO-B"
    waybill = "DEMO-PARCEL-01"
    request_id = "DEMO-QUOTE-01"

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.path = str(Path(temp_dir.name) / "parcel-demo.sqlite3")
        self.store = DemoStore(self.path)

    def test_full_lifecycle_and_persistence(self):
        quote = self.store.quote(self.owner, self.request_id)
        self.assertEqual(quote["fee_cents"], 1700)
        self.assertEqual(quote["status"], "quoted")
        self.assertTrue(quote["quote_id"])

        confirmed = self.store.confirm(
            self.owner, self.waybill, quote_id=quote["quote_id"]
        )
        shipment_id = confirmed["shipment_id"]
        self.assertTrue(shipment_id)
        self.assertEqual(confirmed["status"], "pending")
        self.assertEqual(
            self.store.status(self.owner, shipment_id)["status"], confirmed["status"]
        )

        pending = self.store.track(self.waybill, "pending")
        self.assertEqual(pending["shipment_id"], shipment_id)
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["dispatch_id"])

        verified = self.store.track(self.waybill, "picked_up")
        self.assertEqual(verified["shipment_id"], shipment_id)
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["dispatch_status"], "unassigned")
        self.assertTrue(verified["dispatch_id"])
        for event in ("in_transit", "carrier_delivered"):
            tracked = self.store.track(self.waybill, event)
            self.assertEqual(tracked["dispatch_id"], verified["dispatch_id"])

        assigned = self.store.assign(
            shipment_id, "DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01"
        )
        self.assertEqual(assigned["status"], "assigned")
        self.assertEqual(self.store.receive(shipment_id)["status"], "ready")
        self.assertEqual(self.store.pickup(self.owner, shipment_id)["status"], "picked_up")
        persisted = DemoStore(self.path).status(self.owner, shipment_id)
        self.assertEqual(persisted["status"], "picked_up")

    def test_repeated_quotes_and_confirmations_reuse_records(self):
        quote = self.store.quote(self.owner, self.request_id)
        with patch.dict(DEMO_QUOTE, {"fee_cents": 1800}):
            retry = DemoStore(self.path).quote(self.owner, self.request_id)
        self.assertEqual(quote, retry)
        another_owner_quote = self.store.quote(self.stranger, self.request_id)
        self.assertNotEqual(another_owner_quote["quote_id"], quote["quote_id"])

        first = self.store.confirm(self.owner, self.waybill, quote_id=quote["quote_id"])
        retry = self.store.confirm(
            self.owner, f" {self.waybill.lower()} ", quote_id=quote["quote_id"]
        )
        self.assertEqual(retry["shipment_id"], first["shipment_id"])

        first_track = self.store.track(self.waybill, "picked_up")
        retry_track = self.store.track(self.waybill, "picked_up")
        self.assertEqual(retry_track["dispatch_id"], first_track["dispatch_id"])

    def test_repeated_carrier_events_and_confirmation_keep_pickup_state(self):
        shipment = self.store.confirm(self.owner, self.waybill)
        shipment_id = shipment["shipment_id"]
        dispatch = self.store.track(self.waybill, "picked_up")
        self.store.track(self.waybill, "carrier_delivered")
        self.store.assign(shipment_id, "DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")
        self.store.receive(shipment_id)
        self.store.pickup(self.owner, shipment_id)

        for event in ("pending", "picked_up", "carrier_delivered"):
            retry = self.store.track(self.waybill, event)
            self.assertEqual(retry["dispatch_id"], dispatch["dispatch_id"])
            self.assertEqual(retry["dispatch_status"], "picked_up")
        reconfirmed = self.store.confirm(self.owner, self.waybill)
        self.assertEqual(reconfirmed["shipment_id"], shipment_id)
        self.assertEqual(self.store.pickup(self.owner, shipment_id)["status"], "picked_up")
        self.assertEqual(self.store.status(self.owner, shipment_id)["status"], "picked_up")

    def test_replayed_assignment_preserves_newer_location(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        self.store.track(self.waybill, "picked_up")
        first = ("DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")
        second = ("DEMO-POINT-02", "12:00-15:00", "DEMO-BUILDING-02")
        self.store.assign(shipment_id, *first, request_id="ASSIGN-1")
        self.store.assign(shipment_id, *second, request_id="ASSIGN-2")

        reopened = DemoStore(self.path)
        retry = reopened.assign(shipment_id, f" {first[0]} ", *first[1:], request_id="ASSIGN-1")
        self.assertEqual(retry, {"shipment_id": shipment_id, "status": "assigned"})
        with self.assertRaisesRegex(ValueError, "already used with different details"):
            reopened.assign(shipment_id, *second, request_id="ASSIGN-1")
        self.assertEqual(reopened.receive(shipment_id)["status"], "ready")
        self.assertEqual(reopened.assign(shipment_id, *first, request_id="ASSIGN-1")["status"], "ready")
        row = reopened.status(self.owner, shipment_id)
        self.assertEqual((row["pickup_point"], row["pickup_window"], row["building"]), second)

    def test_failed_assignment_request_write_rolls_back_location(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        self.store.track(self.waybill, "picked_up")
        before = self.store.status(self.owner, shipment_id)
        details = ("DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TRIGGER reject_assignment BEFORE INSERT ON assignment_requests "
                "BEGIN SELECT RAISE(ABORT, 'injected test failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.assign(shipment_id, *details, request_id="ASSIGN-1")
        self.assertEqual(self.store.status(self.owner, shipment_id), before)

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER reject_assignment")
        self.assertEqual(self.store.assign(shipment_id, *details, request_id="ASSIGN-1")["status"], "assigned")

    def test_legacy_database_gains_replay_protection_in_place(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        self.store.track(self.waybill, "picked_up")
        self.store.assign(shipment_id, "DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")
        before = self.store.status(self.owner, shipment_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE assignment_requests")

        reopened = DemoStore(self.path)
        self.assertEqual(reopened.status(self.owner, shipment_id), before)
        reopened.assign(shipment_id, "DEMO-POINT-02", "12:00-15:00", "DEMO-BUILDING-02", request_id="ASSIGN-1")
        self.assertEqual(reopened.status(self.owner, shipment_id)["pickup_point"], "DEMO-POINT-02")

    def test_cross_owner_confirmation_and_read(self):
        quote = self.store.quote(self.owner, self.request_id)
        with self.assertRaises(OwnershipConflict):
            self.store.confirm(self.stranger, self.waybill, quote_id=quote["quote_id"])

        shipment = self.store.confirm(self.owner, self.waybill, quote_id=quote["quote_id"])
        shipment_id = shipment["shipment_id"]
        with self.assertRaises(OwnershipConflict):
            self.store.confirm(self.stranger, f" {self.waybill.lower()} ")

        self.assertIsNone(self.store.status(self.stranger, shipment_id))
        self.assertIsNone(self.store.status(self.owner, "DEMO-UNKNOWN-SHIPMENT"))
        self.assertEqual(self.store.status(self.owner, shipment_id)["status"], shipment["status"])

    def test_dispatch_guards_and_wrong_pickup_owner(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        with self.assertRaises(ValueError):
            self.store.assign(shipment_id, "DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")

        self.store.track(self.waybill, "picked_up")
        with self.assertRaises(ValueError):
            self.store.receive(shipment_id)
        with self.assertRaises(ValueError):
            self.store.assign(shipment_id, "", "09:00-12:00", "DEMO-BUILDING-01")
        self.assertEqual(self.store.status(self.owner, shipment_id)["status"], "unassigned")

        self.store.assign(shipment_id, "DEMO-POINT-01", "09:00-12:00", "DEMO-BUILDING-01")
        with self.assertRaises(ValueError):
            self.store.pickup(self.owner, shipment_id)
        self.assertEqual(self.store.status(self.owner, shipment_id)["status"], "assigned")

        self.store.receive(shipment_id)
        with self.assertRaises(OwnershipConflict):
            self.store.pickup(self.stranger, shipment_id)
        self.assertEqual(self.store.status(self.owner, shipment_id)["status"], "ready")

    def test_rejects_non_demo_inputs(self):
        with self.assertRaises(ValueError):
            self.store.quote("OTHER-OWNER", self.request_id)
        with self.assertRaises(ValueError):
            self.store.confirm("OTHER-OWNER", self.waybill)
        with self.assertRaises(ValueError):
            self.store.confirm(self.owner, "1234567890")
        with self.assertRaises(ValueError):
            self.store.track("1234567890", "picked_up")
        with self.assertRaises(ValueError):
            self.store.track(self.waybill, "unknown_event")

    def test_concurrent_confirmation_same_owner_reuses_shipment(self):
        owners = (self.owner, self.owner)
        first, second = self._confirm_concurrently(owners)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first["shipment_id"], second["shipment_id"])
        self.assertIsNotNone(self.store.status(self.owner, first["shipment_id"]))

    def test_concurrent_confirmation_different_owners_accepts_only_one(self):
        owners = (self.owner, self.stranger)
        results = self._confirm_concurrently(owners)
        self.assertEqual(sum(result is not None for result in results), 1)
        winner_index = next(index for index, result in enumerate(results) if result is not None)
        shipment_id = results[winner_index]["shipment_id"]
        self.assertIsNotNone(self.store.status(owners[winner_index], shipment_id))
        self.assertIsNone(self.store.status(owners[1 - winner_index], shipment_id))

    def test_concurrent_tracking_creates_only_one_dispatch(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        barrier = Barrier(2)

        def track(event):
            store = DemoStore(self.path)
            barrier.wait(timeout=5)
            return store.track(self.waybill, event)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(track, "picked_up")
            second = executor.submit(track, "in_transit")
            one = first.result(timeout=10)
            two = second.result(timeout=10)
        self.assertEqual(one["dispatch_id"], two["dispatch_id"])
        self.assertEqual(self.store.status(self.owner, shipment_id)["tracking_event"], "in_transit")
        with closing(sqlite3.connect(self.path)) as db:
            count = db.execute("SELECT count(*) FROM dispatches").fetchone()[0]
        self.assertEqual(count, 1)

    def test_failed_dispatch_creation_rolls_back_tracking_update(self):
        shipment_id = self.store.confirm(self.owner, self.waybill)["shipment_id"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TRIGGER reject_dispatch BEFORE INSERT ON dispatches "
                "BEGIN SELECT RAISE(ABORT, 'injected test failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.track(self.waybill, "picked_up")
        row = self.store.status(self.owner, shipment_id)
        self.assertEqual(row["tracking_event"], "pending")
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["dispatch_id"])

    def _confirm_concurrently(self, owners):
        barrier = Barrier(len(owners))
        stores = [DemoStore(self.path) for _ in owners]

        def confirm(store, owner, waybill):
            barrier.wait(timeout=5)
            try:
                return store.confirm(owner, waybill)
            except OwnershipConflict:
                return None

        with ThreadPoolExecutor(max_workers=len(owners)) as executor:
            first = executor.submit(confirm, stores[0], owners[0], self.waybill)
            second = executor.submit(confirm, stores[1], owners[1], f" {self.waybill.lower()} ")
            return first.result(timeout=10), second.result(timeout=10)


if __name__ == "__main__":
    unittest.main()
