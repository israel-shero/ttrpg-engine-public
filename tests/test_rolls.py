import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from ttrpg_engine.rolls import RollStore, degree


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "rolls.sqlite"
        self.store = RollStore(self.path)
        self.req = dict(campaign="test", request_id="one", actor="test actor", purpose="Track",
                        modifier=7, dc=17, visibility="public")

    def test_degrees(self):
        for die, total, expected in [(10, 27, "critical_success"), (10, 17, "success"),
            (10, 16, "failure"), (10, 7, "critical_failure"), (20, 16, "success"),
            (1, 17, "failure"), (20, 27, "critical_success"), (1, 7, "critical_failure")]:
            with self.subTest(die=die, total=total):
                self.assertEqual(degree(die, total, 17), expected)

    @patch("ttrpg_engine.rolls.secrets.randbelow", return_value=14)
    def test_retry_and_persistence(self, rng):
        first = self.store.resolve(**self.req)
        self.assertEqual((first["die"], first["total"], first["degree"]), (15, 22, "success"))
        self.assertEqual(RollStore(self.path).resolve(**self.req), first)
        rng.assert_called_once_with(20)
        with self.assertRaises(ValueError):
            self.store.resolve(**dict(self.req, dc=18))
        self.assertEqual(rng.call_count, 1)

    def test_invalid_parameters(self):
        with patch("ttrpg_engine.rolls.secrets.randbelow") as rng:
            with self.assertRaises(ValueError):
                self.store.resolve(**dict(self.req, dc=True))
            rng.assert_not_called()

    @patch("ttrpg_engine.rolls.secrets.randbelow", return_value=14)
    def test_concurrent_retries_share_one_receipt(self, rng):
        start = Barrier(2, timeout=5)

        def resolve():
            start.wait()
            return self.store.resolve(**self.req)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(resolve)
            second = executor.submit(resolve)
            self.assertEqual(first.result(), second.result())

        rng.assert_called_once_with(20)
        self.assertEqual(self.store.public_receipts("test"), [first.result()])

    @patch("ttrpg_engine.rolls.secrets.randbelow", return_value=14)
    def test_rolled_back_insert_exposes_no_receipt(self, rng):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TRIGGER fail_insert AFTER INSERT ON receipts
                BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic insert failure"):
            self.store.resolve(**self.req)
        rng.assert_called_once_with(20)
        self.assertEqual(self.store.public_receipts("test"), [])

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER fail_insert")
        result = self.store.resolve(**self.req)
        self.assertEqual(rng.call_count, 2)
        self.assertEqual(self.store.public_receipts("test"), [result])

    def test_failed_rng_no_receipt(self):
        with patch("ttrpg_engine.rolls.secrets.randbelow", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                self.store.resolve(**self.req)
        self.assertEqual(self.store.public_receipts("test"), [])
        self.assertIn("receipt_id", self.store.resolve(**self.req))

    def test_secret_and_campaign_filter(self):
        public = self.store.resolve(**self.req)
        self.store.resolve(**dict(self.req, request_id="two", visibility="secret"))
        self.store.resolve(**dict(self.req, campaign="other"))
        self.assertEqual(self.store.public_receipts("test"), [public])


if __name__ == "__main__":
    unittest.main()
