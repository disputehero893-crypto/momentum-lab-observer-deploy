"""Edge branches of momentum/journal.py. Offline only: temp SQLite files, no sockets."""
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from momentum import journal as journal_module
from momentum.journal import Journal, _refuse_unreadable_journal, _verify_gzip_archive

NOW = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)


def _raw_insert(path, *, key, event_type="observation", payload="{}", timestamp="2026-11-01T00:00:00Z",
                run_id="run"):
    """Write one row behind the Journal API (inserts are allowed; updates/deletes are not)."""
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO events(event_id,idempotency_key,run_id,event_type,timestamp,recorded_at,payload) "
            "VALUES(?,?,?,?,?,?,?)", ("id-" + key, key, run_id, event_type, timestamp, timestamp, payload))


class JournalFileGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = str(self.dir / "journal.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unreadable_header_is_not_refused(self):
        Path(self.path).write_bytes(b"not a database at all")
        with mock.patch.object(Path, "open", side_effect=OSError("synthetic read error")):
            self.assertIsNone(_refuse_unreadable_journal(self.path))
        with self.assertRaises(sqlite3.DatabaseError):
            _refuse_unreadable_journal(self.path)

    def test_open_readonly_missing_or_broken_file_returns_none_and_leaves_bytes(self):
        self.assertIsNone(Journal.open_readonly(self.dir / "missing.sqlite3"))
        self.assertFalse((self.dir / "missing.sqlite3").exists())
        broken = b"SQLite format 3\x00" + b"\xff" * 200
        Path(self.path).write_bytes(broken)
        self.assertIsNone(Journal.open_readonly(self.path))
        self.assertEqual(Path(self.path).read_bytes(), broken)

    def test_verify_gzip_archive_accepts_missing_final_newline_and_rejects_mismatch(self):
        archive = self.dir / "a.ndjson.gz"
        lines = ['{"a":1}\n', '{"b":2}']            # last line has no trailing newline
        with gzip.open(archive, "wt", encoding="utf-8") as handle:
            handle.write("".join(lines))
        digest = hashlib.sha256("".join(lines[:1] + [lines[1] + "\n"]).encode("utf-8")).hexdigest()
        self.assertEqual(_verify_gzip_archive(archive, digest, 2), {"rows": 2, "sha256": digest, "verified": True})
        with self.assertRaisesRegex(RuntimeError, "archive_verification_failed"):
            _verify_gzip_archive(archive, digest, 3)
        with self.assertRaisesRegex(RuntimeError, "archive_verification_failed"):
            _verify_gzip_archive(archive, "0" * 64, 2)


class JournalQuarantineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = str(self.dir / "journal.sqlite3")
        self.journal = Journal(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def index(self):
        target = Path(self.path + ".quarantine.ndjson")
        if not target.exists():
            return []
        return [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]

    def test_non_json_payload_is_quarantined_once_without_copying_the_bytes(self):
        _raw_insert(self.path, key="bad", payload="{secret-ish not json")
        first = self.journal.events()
        self.assertEqual(first[0]["payload"], {"_quarantined": True, "reason": "payload_not_json"})
        self.journal.events()                       # same seq again: counted once
        self.assertEqual(self.journal.quarantined_events, 1)
        self.assertEqual(self.index(), [{"event_type": "observation", "reason": "payload_not_json",
                                         "seq": first[0]["seq"]}])
        self.assertNotIn("secret", Path(self.path + ".quarantine.ndjson").read_text(encoding="utf-8"))
        with sqlite3.connect(self.path) as db:     # stored bytes kept
            self.assertEqual(db.execute("SELECT payload FROM events").fetchone()[0], "{secret-ish not json")

    def test_quarantine_index_skipped_when_readonly_low_disk_or_unwritable(self):
        _raw_insert(self.path, key="bad1", payload="nope")
        reader = Journal.open_readonly(self.path)
        reader.events()
        self.assertEqual(reader.quarantined_events, 1)
        self.assertEqual(self.index(), [])

        low = Journal(self.path, min_free_bytes=1 << 60)
        low.events()
        self.assertEqual(low.quarantined_events, 1)
        self.assertEqual(self.index(), [])

        Path(self.path + ".quarantine.ndjson").mkdir()   # OSError on open: absorbed
        self.journal.events()
        self.assertEqual(self.journal.quarantined_events, 1)

    def test_unreadable_kill_switch_latch_fails_closed(self):
        self.journal.set_kill_switch(False, "cleared", request_id="clear")
        _raw_insert(self.path, key="kill:bad", run_id="control", event_type="kill_switch_changed", payload="[[")
        self.assertEqual(self.journal.kill_switch(), {"enabled": True, "flatten_requested": True,
                                                      "reason": "journal_payload_unreadable_fail_closed"})


class JournalReadOnlyAndErrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = str(self.dir / "journal.sqlite3")
        Journal(self.path).append("run", "observation", {"a": 1}, key="one")
        self.reader = Journal.open_readonly(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_readonly_journal_refuses_every_write(self):
        with self.assertRaisesRegex(sqlite3.OperationalError, "journal_read_only"):
            self.reader.append("run", "observation", {"a": 2}, key="two")
        with self.assertRaisesRegex(sqlite3.OperationalError, "journal_read_only"):
            self.reader.append_while_halted([], halt_id="x", timestamp=NOW.isoformat())
        self.assertEqual(self.reader.checkpoint_wal(), {"checkpointed": False, "reason": "journal_read_only"})
        self.assertEqual(len(self.reader.events()), 1)

    def test_checkpoint_failure_reports_class_not_message(self):
        writer = Journal(self.path)

        class FailingDb:
            isolation_level = ""

            def __init__(self, exc):
                self.exc = exc
                self.closed = False

            def execute(self, query):
                raise self.exc

            def close(self):
                self.closed = True

        full = FailingDb(sqlite3.OperationalError("database or disk is full"))
        with mock.patch.object(journal_module.sqlite3, "connect", return_value=full):
            out = writer.checkpoint_wal()
        self.assertEqual(out, {"checkpointed": False, "reason": "database_or_disk_is_full"})
        self.assertTrue(full.closed)
        self.assertEqual(writer.telemetry_skipped, 1)

        other = Journal(self.path)
        broken = FailingDb(sqlite3.DatabaseError("malformed"))
        with mock.patch.object(journal_module.sqlite3, "connect", return_value=broken):
            out = other.checkpoint_wal()
        self.assertEqual(out, {"checkpointed": False, "reason": "journal_write_failed"})
        self.assertIsNone(other.last_write_error)       # not an OperationalError: not noted
        self.assertTrue(broken.closed)

    def test_sqlite_full_error_code_is_classified_as_full_volume(self):
        writer = Journal(self.path)
        exc = sqlite3.OperationalError("opaque")
        exc.sqlite_errorcode = 13 | (1 << 8)        # extended code; low byte is SQLITE_FULL
        self.assertTrue(writer._is_full_volume_error(exc))
        exc.sqlite_errorcode = 10                   # SQLITE_IOERR without a measured low disk
        self.assertFalse(writer._is_full_volume_error(exc))


class JournalArchiveEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = str(self.dir / "journal.sqlite3")
        self.journal = Journal(self.path)
        self.journal.append("run", "observation", {"a": 1}, key="old",
                            timestamp=(NOW - timedelta(days=40)).isoformat())

    def tearDown(self):
        self.tmp.cleanup()

    def test_archive_requires_aware_clock_and_destination(self):
        with self.assertRaisesRegex(ValueError, "time zone"):
            self.journal.archive_older_than(self.dir / "a.gz", older_than_days=30, now=NOW.replace(tzinfo=None))
        with self.assertRaisesRegex(ValueError, "destination is required"):
            self.journal.archive_older_than(None, older_than_days=30, now=NOW)

    def test_unparseable_and_naive_timestamps_are_not_archived(self):
        _raw_insert(self.path, key="garbage", timestamp="not-a-time")
        _raw_insert(self.path, key="naive", timestamp="2026-10-01T00:00:00")
        out = self.journal.archive_older_than(self.dir / "a.ndjson.gz", older_than_days=30, now=NOW)
        self.assertEqual((out["rows"], out["source_rows"], out["verified"], out["deleted"]), (1, 3, True, False))
        with gzip.open(self.dir / "a.ndjson.gz", "rt", encoding="utf-8") as handle:
            self.assertEqual([json.loads(line)["idempotency_key"] for line in handle], ["old"])

    def test_stdout_archive_is_not_reread_and_reports_unverified(self):
        sink = io.BytesIO()

        class Stdout:
            buffer = sink

        with mock.patch("sys.stdout", Stdout()):
            out = self.journal.archive_older_than("-", older_than_days=30, now=NOW)
        self.assertEqual((out["destination"], out["rows"], out["verified"]), (None, 1, False))
        lines = gzip.decompress(sink.getvalue()).decode("utf-8").splitlines()
        self.assertEqual([json.loads(line)["idempotency_key"] for line in lines], ["old"])
        self.assertEqual(hashlib.sha256((lines[0] + "\n").encode("utf-8")).hexdigest(), out["sha256"])

    def test_archive_refuses_when_the_source_row_count_changes(self):
        with mock.patch.object(Journal, "_row_count", side_effect=[1, 2]):
            with self.assertRaisesRegex(RuntimeError, "archive_changed_source_row_count"):
                self.journal.archive_older_than(self.dir / "b.ndjson.gz", older_than_days=30, now=NOW)
        self.assertEqual(len(self.journal.events()), 1)


if __name__ == "__main__":
    unittest.main()
