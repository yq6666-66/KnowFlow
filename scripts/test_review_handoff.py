"""Offline handoff tests with synthetic data in a disposable repository."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_handoff as handoff


class ReviewHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        root = patch.object(handoff, "ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text(".local/\n", encoding="utf-8")
        self.blank = self.root / "vote.blank.json"
        self.rows = [
            {
                "case_id": str(i),
                "actor": "evaluator",
                "as_of": "2026-01-01",
                "prior": "前文",
                "question": "问题",
                "references": [
                    {"id": "E1", "document": "片段", "locator": "位置", "text": "依据"}
                ],
                "tool_references": [{"id": "T1", "text": "模拟值"}],
                "choices": [
                    {
                        "code": f"{2 * i:032x}",
                        "text": "答案\r\n~~~~\r# 标题\n<img src=x>",
                        "citation": "E1",
                        "citation_ids": ["E1", "T1"],
                        "arm": "hidden_arm",
                    },
                    {"code": f"{2 * i + 1:032x}", "text": "旧版", "citation": None},
                ],
            }
            for i in range(48)
        ]
        binding = {
            "manifest_sha256": handoff.MANIFEST,
            "blind_digest": handoff.digest(self.rows),
        }
        for path, value in (
            (self.root / "blind.json", self.rows),
            (self.root / "summary.json", {**binding, "key_digest": "hidden_key"}),
            (
                self.blank,
                {
                    **binding,
                    "reviewer": "",
                    "votes": {f"{i:032x}": None for i in range(96)},
                },
            ),
        ):
            path.write_text(json.dumps(value), encoding="utf-8")

    def test_independent_pending_copies_and_safe_text(self):
        out = handoff.prepare(self.root, self.blank, "demo")
        md = (out / "review.md").read_text(encoding="utf-8")
        self.assertEqual(md.count("### 候选 "), 96)
        self.assertEqual(md.count("实际引用 E1, T1"), 48)
        self.assertIn("~~~~~\n答案\n~~~~\n# 标题\n<img src=x>\n~~~~~", md)
        for file in out.iterdir():
            self.assertNotIn("hidden_", file.read_text(encoding="utf-8"))
        first, second = out / "first.json", out / "second.json"
        self.assertFalse(first.samefile(second))
        for copy in (first, second):
            self.assertEqual(handoff.read(copy), handoff.read(self.blank))
        self.assertEqual(
            handoff.read(out / "signoff.json")["formal_status"], "unverified"
        )
        responses = handoff.read(out / "provider.json")["responses"]
        self.assertEqual(len(responses), 76)
        self.assertTrue(
            all(
                r["response_id"] is None and r["status"] == "pending" for r in responses
            )
        )
        with self.assertRaises(FileExistsError):
            handoff.prepare(self.root, self.blank, "demo")

    def test_reject_bad_destination_or_prepared_vote(self):
        with self.assertRaises(ValueError):
            handoff.prepare(self.root, self.blank, "../escape")
        (self.root / ".gitignore").write_text("", encoding="utf-8")
        with self.assertRaises(subprocess.CalledProcessError):
            handoff.prepare(self.root, self.blank, "demo")
        vote = handoff.read(self.blank)
        vote["reviewer"] = "already filled"
        self.blank.write_text(json.dumps(vote), encoding="utf-8")
        with self.assertRaises(ValueError):
            handoff.prepare(self.root, self.blank, "demo")
        self.assertFalse((self.root / ".local").exists())

    def test_invalid_citation_digest_or_coverage(self):
        with self.assertRaises(ValueError):
            handoff.render(self.rows[:-1])
        choice = self.rows[0]["choices"][0]
        choice["citation_ids"].append("E2")
        with self.assertRaises(ValueError):
            handoff.render(self.rows)
        choice["citation_ids"].pop()
        choice["text"] = "changed"
        (self.root / "blind.json").write_text(json.dumps(self.rows), encoding="utf-8")
        with self.assertRaises(ValueError):
            handoff.prepare(self.root, self.blank, "demo")


if __name__ == "__main__":
    unittest.main()
