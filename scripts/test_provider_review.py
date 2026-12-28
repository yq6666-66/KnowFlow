"""Exercise the provider ledger without real requests, email, or network access."""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import provider_review as provider


class ProviderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        root_patch = patch.object(provider, "ROOT", root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        self.ignore = root / ".gitignore"
        self.ignore.write_text(".local/\n", encoding="utf-8")
        self.source = root / "requests.jsonl"
        self.blank = root / "provider.json"
        self.relative = Path("review/ledger.json")
        self.sheet = root / ".local/kf016" / self.relative
        self.reply = root / "reply.txt"
        self.reply.write_bytes(b"synthetic reply for structural tests only")
        self.rows = [
            {
                "model": "synthetic",
                "utc": "2020-01-01T00:00:00Z",
                "http": 200,
                "request_id": f"request-{i}",
                "server_time": 123,
                "completion_id": f"private-{i}",
            }
            for i in range(76)
        ]
        self.save_log()
        self.blank.write_text(json.dumps(provider.templates({})[1]), encoding="utf-8")

    def save_log(self):
        self.source.write_text(
            "\n".join(map(json.dumps, self.rows)), encoding="utf-8-sig"
        )

    def prepare(self):
        provider.prepare(self.source, self.blank, self.relative)
        return json.loads(self.sheet.read_bytes())

    def sample(self):
        data = self.prepare()
        data.update(
            verified_by="test-reviewer",
            verified_at="2020-01-02T12:34:56+08:00",
            receipt_evidence={
                "kind": "provider_written_reply",
                "sha256": hashlib.sha256(self.reply.read_bytes()).hexdigest(),
            },
        )
        statuses = [
            "partial",
            "refused",
            "unclear",
            "deletion_claimed",
            "retained",
            "retained",
            "retained",
        ]
        for i, status in enumerate(statuses):
            row = data["responses"][i]
            row.update(
                status=status, receipt_locator=f"page {i + 1}", explanation="sample"
            )
            if status == "retained":
                row["retained_scope"] = "sample"
        data["responses"][4]["expires_at"] = "2000-01-01"
        data["responses"][5]["expires_at"] = "2999-12-31T23:00:00Z"
        return data

    def test_cli_pending_without_printing_ids_or_copying_request_metadata(self):
        args = [
            "provider_review.py",
            "prepare",
            str(self.source),
            str(self.blank),
            str(self.relative),
        ]
        output = io.StringIO()
        with patch("sys.argv", args), redirect_stdout(output):
            provider.main()
        self.assertNotIn("private-", output.getvalue())
        actual = provider.check(self.source, self.sheet)
        self.assertEqual(json.loads(output.getvalue()), actual)
        self.assertEqual(actual["未覆盖"], 76)
        raw = self.sheet.read_bytes()
        self.assertNotIn(b"request-", raw)
        for i, row in enumerate(json.loads(raw)["responses"]):
            self.assertEqual(row["response_id"], f"private-{i}")
            self.assertEqual(row["status"], "pending")
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual(raw, self.sheet.read_bytes())

    def test_partial_reply_expiry_and_no_attestation(self):
        data = self.sample()
        self.sheet.write_text(json.dumps(data), encoding="utf-8")
        before = self.sheet.read_bytes()
        self.assertEqual(provider.check(self.source, self.sheet)["缺核对材料"], 7)
        result = provider.check(self.source, self.sheet, self.reply)
        self.assertEqual(result["未覆盖"], 69)
        self.assertEqual(result["留存"], 3)
        for key in (
            "声称已删除待真人核验",
            "部分覆盖",
            "拒绝",
            "答复不明确",
            "留存缺到期安排",
            "留存已到期待复查",
            "留存尚未到期",
        ):
            self.assertEqual(result[key], 1)
        self.assertEqual(result["待人工确认"], 76)
        self.assertEqual(before, self.sheet.read_bytes())
        self.reply.write_bytes(b"changed")
        self.assertEqual(
            provider.check(self.source, self.sheet, self.reply)["缺核对材料"], 7
        )

    def test_evidence_identity_and_row_locator_required(self):
        data = self.sample()
        for key, value in (
            ("verified_by", "  "),
            ("verified_at", "2020-01-01"),
            ("receipt_evidence", "sent"),
        ):
            self.sheet.write_text(json.dumps({**data, key: value}), encoding="utf-8")
            self.assertEqual(
                provider.check(self.source, self.sheet, self.reply)["缺核对材料"], 7
            )
        data["responses"][3]["receipt_locator"] = None
        self.sheet.write_text(json.dumps(data), encoding="utf-8")
        result = provider.check(self.source, self.sheet, self.reply)
        self.assertEqual(result["缺核对材料"], 1)
        self.assertEqual(result["声称已删除待真人核验"], 0)
        with self.assertRaises(ValueError):
            provider.check(self.source, self.sheet, self.source)

    def test_reject_mapping_changes_and_unsupported_status(self):
        data = self.prepare()
        for update in (
            {"slot": 2},
            {"response_id": "private-2"},
            {"status": "cleared"},
            {"status": "sent"},
        ):
            row = data["responses"][0]
            data["responses"][0] = {**row, **update}
            self.sheet.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                provider.check(self.source, self.sheet)
            data["responses"][0] = row
        self.sheet.write_text(json.dumps(data), encoding="utf-8")
        self.rows[0]["utc"] = "changed"
        self.save_log()
        with self.assertRaises(ValueError):
            provider.check(self.source, self.sheet)

    def test_reject_invalid_inventory_and_destinations(self):
        for path in (Path("../escape.json"), self.sheet, Path("wrong.txt")):
            with self.assertRaises(ValueError):
                provider.prepare(self.source, self.blank, path)
        self.ignore.write_bytes(b"")
        with self.assertRaises(subprocess.CalledProcessError):
            self.prepare()
        self.rows[0]["http"] = 404
        self.save_log()
        with self.assertRaises(ValueError):
            self.prepare()
        self.rows[0] = self.rows[1]
        self.save_log()
        with self.assertRaises(ValueError):
            self.prepare()
        self.rows.pop()
        self.save_log()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.sheet.exists())


if __name__ == "__main__":
    unittest.main()
