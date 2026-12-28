"""Exercise rotation with test-only encrypted archives and a controlled clock."""

import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import rotate_backup as rb


@unittest.skipUnless(os.name == "nt", "Current user DPAPI required")
class BackupChecks(unittest.TestCase):
    def sample(self, age):
        dump = b"fixture"
        report = {
            "scope": rb.SCOPE,
            "id": uuid4().hex,
            "created": (datetime.now(rb.ZONE) - age).isoformat(),
            "db": {"files": {}, "version": 1, "turns": 0},
            "dump_sha256": rb.sha(dump),
        }
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as z:
            z.writestr("manifest.json", json.dumps(report))
            z.writestr("db.dump", dump)
        return rb.protect(payload.getvalue()), report

    def test_expiry_and_damage(self):
        stamp = datetime.now(rb.ZONE)
        self.assertFalse(
            rb.expired(stamp.isoformat(), stamp + timedelta(days=7, microseconds=-1))
        )
        self.assertTrue(rb.expired(stamp.isoformat(), stamp + timedelta(days=7)))
        data, _ = self.sample(timedelta())
        with self.assertRaises(OSError):
            rb.protect(data[:-1] + bytes([data[-1] ^ 1]), True)

    def test_only_managed_expired_after_success(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp).resolve()

            def create(days):
                encrypted, meta = self.sample(timedelta(days=days))
                path = store / rb.name(meta)
                path.write_bytes(encrypted)
                return path

            old, young = create(8), create(6)
            other = store / "unrelated.dpapi"
            other.write_bytes(b"unrelated")
            check = rb.inspect
            with (
                patch.object(rb, "STORE", store),
                patch("sys.argv", ["backup", "--rotate"]),
                patch.object(
                    rb, "capture", side_effect=lambda: self.sample(timedelta())
                ),
                patch.object(rb, "ROOT", Path.cwd()),
                redirect_stdout(io.StringIO()),
            ):
                with (
                    patch.object(
                        rb, "inspect", side_effect=RuntimeError("restore failed")
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    rb.main()
                self.assertTrue(old.exists())
                with patch.object(
                    rb, "inspect", side_effect=lambda path, **kw: check(path)
                ):
                    rb.main()
                self.assertFalse(old.exists())
                self.assertTrue(young.exists())
                self.assertEqual(other.read_bytes(), b"unrelated")


if __name__ == "__main__":
    unittest.main()
