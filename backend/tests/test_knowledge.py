"""Parser, ranking and scoped PostgreSQL tests. No network or production writes."""

import io
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from unittest.mock import patch

from docx import Document
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from openpyxl import Workbook
from psycopg import sql
from reportlab.pdfgen.canvas import Canvas

from knowflow import db, management
from knowflow import knowledge as k
from knowflow import retrieval as r
from knowflow.parsing import ParseError, parse_document


class ParserTests(unittest.TestCase):
    def test_markdown_boundaries_and_table(self):
        raw = "# 细则\n## 第6条\n|城|限|\n|---|---|\n|上海|600|\n\n" + "甲" * 360
        parts = parse_document("细则.md", raw.encode())
        self.assertEqual(parts[0].text, "|城|限|\n|上海|600|")
        self.assertEqual(parts[0].locator, "细则 / 第6条 / 第 5 行")
        self.assertEqual("".join(p.text for p in parts[1:]), "甲" * 360)

    def test_word_and_pdf_locations(self):
        document = Document()
        document.add_heading("报销", level=1)
        document.add_paragraph("收据")
        table = document.add_table(rows=2, cols=1)
        table.cell(0, 0).text = "类型"
        table.cell(1, 0).text = "住宿"
        data = io.BytesIO()
        document.save(data)
        parts = parse_document("凭据.docx", data.getvalue())
        self.assertIn("第 2 段", parts[1].locator)
        self.assertIn("表 1 第 2 行", parts[-1].locator)
        self.assertEqual(parts[-1].text, "类型\n住宿")
        data = io.BytesIO()
        pdf = Canvas(data)
        for text in ("first", "second"):
            pdf.drawString(20, 300, text)
            pdf.showPage()
        pdf.save()
        parts = parse_document("case.pdf", data.getvalue())
        self.assertEqual(
            [(x.text, x.locator) for x in parts],
            [("first", "第 1 页"), ("second", "第 2 页")],
        )

    def test_excel_excludes_hidden_and_flags_missing_cache(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "境内"
        sheet.append(["城市", "金额", "内部备注"])
        sheet.append(["上海", "=500+100", "未公开"])
        sheet.append(["隐藏行", 600])
        sheet.row_dimensions[3].hidden = True
        sheet.column_dimensions["C"].hidden = True
        hidden = book.create_sheet("私密")
        hidden.sheet_state = "hidden"
        hidden.append(["隐藏表"])
        data = io.BytesIO()
        book.save(data)
        rows = parse_document("表.xlsx", data.getvalue())
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1].requires_review)
        self.assertEqual(rows[1].locator, "境内!A2:C2")
        self.assertIn("公式值待核实", rows[1].text)
        self.assertNotIn("未公开", rows[1].text)
        self.assertNotIn("500", rows[1].text)

    def test_invalid_inputs(self):
        for name, raw in [
            ("../doc.md", b"text"),
            ("file.pdf", b"bad"),
            ("fake.xlsx", b"bad"),
            ("empty.md", b"  "),
            ("confidential.md", b"sk-" + b"A" * 40),
            ("personal.md", b"# contact@example.org\nhello"),
        ]:
            with self.subTest(name=name), self.assertRaises(ParseError):
                parse_document(name, raw)

    def test_rrf_deduplication_and_tie_order(self):
        a, b, c = [{"chunk_id": s} for s in "abc"]
        self.assertEqual(r.interleave([[a, b], [a, c]], 3), [a, b, c])
        rows = r.fuse([a, b, b], [c, b])
        self.assertEqual([x["chunk_id"] for x in rows], ["b", "a", "c"])
        self.assertAlmostEqual(rows[0]["rrf_score"], 2 / 62)
        self.assertIsNone(rows[1]["vector_rank"])


@unittest.skipUnless(
    os.getenv("KF_TEST_MODELS") == "1", "set KF_TEST_MODELS=1 with local weights"
)
class LocalModelTests(unittest.TestCase):
    def test_cpu_embeddings_and_ranker(self):
        import numpy as np

        e5 = r.embedding_profile()
        bge = r.reranker_profile()
        self.assertTrue(e5.startswith("multilingual-e5-small/onnx/"))
        self.assertTrue(bge.startswith("bge-reranker-base/onnx/"))
        query = "上海住宿标准是多少？"
        passages = ["上海的住宿标准为600元", "教务系统使用方法"]
        encoded = np.asarray(r.embed(passages, e5))
        self.assertEqual(encoded.shape, (2, 384))
        self.assertTrue(np.allclose(np.linalg.norm(encoded, axis=1), 1))
        scores = r._run("bge", bge, [(query, x) for x in passages]).ravel()
        self.assertGreater(scores[0], scores[1])

    @unittest.skipUnless(
        os.getenv("KF_TEST_OCR") == "1", "set KF_TEST_OCR=1 with Chinese Tesseract"
    )
    def test_scanned_pdf_label(self):
        import pypdfium2 as pdfium
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        raw = io.BytesIO()
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        pdf = Canvas(raw)
        pdf.setFont("STSong-Light", 27)
        pdf.drawString(35, 760, "上海住宿标准为每晚600元")
        pdf.drawString(35, 710, "员工出差需提前申请")
        pdf.save()
        with pdfium.PdfDocument(raw.getvalue()) as source:
            image = source[0].render(scale=2).to_pil().copy()
        scan = io.BytesIO()
        output = Canvas(scan)
        output.drawImage(ImageReader(image), 0, 0, width=595, height=842)
        output.save()
        passage = parse_document("扫描件.pdf", scan.getvalue())[0]
        self.assertTrue(passage.requires_review)
        self.assertIn("OCR", passage.locator)
        self.assertIn("600", passage.text)


@unittest.skipUnless(
    os.getenv("KF_TEST_DB") == "1", "set KF_TEST_DB=1 with local pgvector"
)
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(
            patch.dict(os.environ, KF_FILES=folder, KF_MODELS=folder, KF_AUDIT_OFF="0")
        )
        self.conn = conn = stack.enter_context(db.db())
        stack.enter_context(conn.transaction(force_rollback=True))
        schema = sql.Identifier("test_knowledge_" + db.uid().replace("-", ""))
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        conn.execute(sql.SQL("SET LOCAL search_path={},public").format(schema))
        db.init_core(conn)
        k.init_knowledge(conn)

        @contextmanager
        def transactional():
            with conn.transaction():
                yield conn

        stack.enter_context(patch.object(k, "db", transactional))
        stack.enter_context(patch.object(db, "db", transactional))
        stack.enter_context(patch.object(management, "db", transactional))
        self.owner = {"user_id": "maintainer"}
        self.reader = {"user_id": "employee"}

    def upload(
        self, content, request_id="upload", document_id=None, start=None, end=None
    ):
        return k.upload_document(
            "travel",
            UploadFile(io.BytesIO(content), filename="制度.md"),
            request_id,
            self.owner,
            "差旅",
            document_id,
            start,
            end,
        )

    @staticmethod
    def mutation(job, request_id):
        return k.JobMutation(
            request_id=request_id,
            expected_attempt=job["attempt"],
            expected_revision=job["revision"],
        )

    def test_visibility_audit_and_cleanup(self):
        data = "# 细则\n上海住宿标准为600元".encode()
        upload = self.upload(data)
        self.assertEqual(self.upload(data), upload)
        with self.assertRaises(HTTPException):
            self.upload(b"changed")
        self.assertTrue(k.process_one(self.conn))
        doc, version, job_id = (
            upload[key] for key in ("document_id", "version_id", "job_id")
        )
        self.assertEqual(k.list_documents("travel", self.reader)["items"], [])
        job = k.get_job(job_id, self.owner)
        self.assertEqual(job["status"], "ready_for_publish")
        self.assertNotIn("storage_key", job)
        self.assertEqual(
            k.list_versions(doc, self.owner)["items"][0]["revision"], job["revision"]
        )
        with self.assertRaises(HTTPException):
            k.preview_version(version, self.reader)
        body = self.mutation(job, "publish")
        with patch.dict(os.environ, KF_AUDIT_OFF="1"), self.assertRaises(HTTPException):
            k.publish_version(version, body, self.owner)
        self.assertEqual(k.get_job(job_id, self.owner)["status"], "ready_for_publish")
        release = k.publish_version(version, body, self.owner)
        self.assertEqual(k.publish_version(version, body, self.owner), release)
        self.assertEqual(k.get_document(doc, self.reader)["active_version_id"], version)
        self.assertEqual(k.download_version(version, self.owner).body, data)
        with self.assertRaises(HTTPException):
            k.download_version(version, self.reader)
        for mode in ("keyword", "vector", "hybrid"):
            row = r.search(self.conn, "employee", "上海住宿标准", mode=mode)[0]
            self.assertEqual(row["version_id"], version)
            self.assertEqual(row["embedding_profile"], r.DEMO_PROFILE)
            self.assertEqual(
                r.search(self.conn, "restricted", "上海住宿标准", mode=mode), []
            )
        self.assertIsNone(r.fetch_chunk(self.conn, "restricted", row["chunk_id"]))
        self.assertIsNotNone(r.fetch_chunk(self.conn, "employee", row["chunk_id"]))
        preview = k.deletion_preview(doc, k.RequestId(request_id="p"), self.owner)
        delete = k.DeleteRequest(
            request_id="delete",
            preview_id=preview["preview_id"],
            expected_revision=preview["revision"],
        )
        result = k.delete_document(doc, delete, self.owner)
        self.assertEqual(k.delete_document(doc, delete, self.owner), result)
        self.assertIsNone(r.fetch_chunk(self.conn, "employee", row["chunk_id"]))
        self.assertTrue(k.cleanup_one(self.conn))
        self.assertEqual(
            k.get_job(result["cleanup_id"], self.owner)["status"], "cleanup_pending"
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) n FROM chunks").fetchone()["n"], 0
        )

    def test_http_upload_retry_publish_revoke_and_delete(self):
        # Mount the real routers without starting the application's background
        # dispatcher. Both cookie sessions share only the rollback-only schema.
        app = FastAPI()
        app.include_router(management.router, prefix="/api/v1")
        app.include_router(k.router, prefix="/api/v1")
        base = "/api/v1"
        conn = self.conn
        data = "# 细则\n上海住宿上限600元".encode()
        with TestClient(app) as owner, TestClient(app) as admin:
            for session, role in ((owner, "maintainer"), (admin, "admin")):
                login = session.post(base + "/auth/login", json={"user_id": role})
                self.assertEqual(login.status_code, 200, login.text)
            upload = owner.post(
                base + "/knowledge-bases/travel/documents",
                files={"file": ("制度.md", data, "text/markdown")},
                data={"request_id": "up", "category": "制度"},
            )
            self.assertEqual(upload.status_code, 202, upload.text)
            ids = upload.json()
            job = base + "/jobs/" + ids["job_id"]
            version = base + "/versions/" + ids["version_id"]
            doc = base + "/documents/" + ids["document_id"]

            # Simulate a worker that stopped after claiming the job.
            k._claim(conn, ids["job_id"])
            conn.execute("UPDATE ingest_jobs SET lease_until=now()-interval '1 minute'")
            k.process_one(conn)
            failed = owner.get(job).json()
            self.assertEqual(failed["status"], "failed")
            retry = self.mutation(failed, "retry").model_dump()
            retried = owner.post(job + "/retry", json=retry)
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()["attempt"], 2)
            self.assertEqual(
                owner.post(job + "/retry", json=retry).json(), retried.json()
            )
            self.assertTrue(k.process_one(conn))
            latest = owner.get(doc + "/versions").json()["items"][0]
            self.assertEqual(latest["status"], "ready_for_publish")
            self.assertEqual(
                owner.post(version + "/publish", json=retry).status_code, 409
            )
            publish = self.mutation(latest, "publish").model_dump()
            result = owner.post(version + "/publish", json=publish)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["status"], "active")
            self.assertEqual(owner.get(version + "/download").content, data)
            self.assertEqual(admin.get(version + "/preview").status_code, 404)
            query = {"query": "上海住宿", "knowledge_base_ids": ["travel"]}
            hit = owner.post(base + "/search", json=query).json()["items"][0]
            self.assertEqual(hit["version_id"], ids["version_id"])
            receipts = (
                base + "/requests/up?operation=document_upload",
                base + "/requests/retry?operation=job_retry",
                base + "/requests/publish?operation=version_publish",
            )
            for path in receipts:
                receipt = owner.get(path)
                self.assertEqual(receipt.status_code, 200, receipt.text)
                self.assertEqual(
                    receipt.json()["result"]["version_id"], ids["version_id"]
                )

            # The session remains logged in during revocation. Roll back this
            # branch only, then verify deletion against the original release.
            with conn.transaction(force_rollback=True):
                for action in ("read", "manage", "publish"):
                    preview = admin.post(
                        base + "/access/previews",
                        json={
                            "request_id": "preview-" + action,
                            "kb_id": "travel",
                            "subject_type": "department",
                            "subject_id": "maintainer",
                            "action": action,
                            "effect": "remove",
                        },
                    ).json()
                    changed = admin.post(
                        base + "/access/changes",
                        json={
                            "request_id": "remove-" + action,
                            "preview_id": preview["preview_id"],
                            "scope_revision": preview["scope_revision"],
                        },
                    )
                    self.assertEqual(changed.status_code, 200, changed.text)
                for path in (
                    doc,
                    doc + "/versions",
                    job,
                    version + "/download",
                    version + "/preview",
                    *receipts,
                ):
                    denied = owner.get(path)
                    self.assertEqual(denied.status_code, 404, path)
                    self.assertNotIn("制度.md", denied.text)
                    self.assertNotIn(ids["version_id"], denied.text)
                self.assertEqual(
                    owner.post(job + "/retry", json=retry).status_code, 404
                )
                self.assertEqual(
                    owner.post(version + "/publish", json=publish).status_code, 404
                )
                self.assertEqual(
                    owner.post(base + "/search", json=query).json()["items"], []
                )
                self.assertIsNone(r.fetch_chunk(conn, "maintainer", hit["chunk_id"]))
                self.assertEqual(owner.get(base + "/me").status_code, 200)

            preview = owner.post(
                doc + "/deletion-preview", json={"request_id": "preview"}
            ).json()
            body = {
                "request_id": "delete",
                "preview_id": preview["preview_id"],
                "expected_revision": preview["revision"],
            }
            deleted = owner.request("DELETE", doc, json=body)
            self.assertEqual(deleted.status_code, 202, deleted.text)
            self.assertEqual(deleted.json()["status"], "blocked")
            self.assertEqual(owner.get(version + "/preview").status_code, 404)
            self.assertTrue(k.cleanup_one(conn))
            cleanup = owner.get(base + "/jobs/" + deleted.json()["cleanup_id"])
            self.assertEqual(cleanup.json()["status"], "cleanup_pending")

    def test_explicit_deny_overrides_department_and_old_links(self):
        seed = k.seed_document(self.conn, "travel", "示例.md", b"policy", "maintainer")
        hit = r.search(self.conn, "employee", "policy")[0]
        self.conn.execute(
            """
            INSERT INTO access_rules VALUES(%s,'travel','user','employee','read','deny')
        """,
            (db.uid(),),
        )
        self.conn.execute("UPDATE policy_state SET version=version+1 WHERE id=1")
        self.assertEqual(
            r.rerank_candidates(self.conn, "employee", "policy", [hit]), []
        )
        self.assertIsNone(r.fetch_chunk(self.conn, "employee", hit["chunk_id"]))
        with self.assertRaises(HTTPException):
            k.preview_version(seed["version_id"], self.reader)
        self.assertEqual(r.search(self.conn, "employee", "policy"), [])
        self.assertIsNotNone(r.fetch_chunk(self.conn, "maintainer", hit["chunk_id"]))

    def test_cancel_retry_and_stale_lease(self):
        upload = self.upload(b"version")
        job_id = upload["job_id"]
        old = k._claim(self.conn, job_id)
        self.conn.execute(
            "UPDATE ingest_jobs SET lease_until=now()-interval '1 minute'"
        )
        self.assertFalse(k.process_one(self.conn, job_id))
        failed = k.get_job(job_id, self.owner)
        self.assertEqual(failed["status"], "failed")
        retried = k.change_job(
            job_id, "retry", self.mutation(failed, "retry"), self.owner
        )
        self.assertEqual(retried["attempt"], 2)
        active = k._claim(self.conn, job_id)
        self.assertFalse(k._heartbeat(self.conn, old, "embedding", 50))
        job = k.get_job(job_id, self.owner)
        k.change_job(job_id, "cancel", self.mutation(job, "cancel"), self.owner)
        self.assertFalse(k._heartbeat(self.conn, active, "indexing", 90))
        with self.assertRaises(HTTPException):
            k.publish_version(
                upload["version_id"], self.mutation(job, "publish"), self.owner
            )
        self.assertEqual(k.get_job(job_id, self.owner)["status"], "cancelled")

    def test_future_effect_and_expiry_do_not_reactivate_old_document(self):
        old = k.seed_document(self.conn, "travel", "差旅.md", b"old", "maintainer")
        doc = old["document_id"]
        preview = k.deletion_preview(doc, k.RequestId(request_id="p"), self.owner)
        start, end = r.today() + timedelta(days=1), r.today() + timedelta(days=2)
        new = self.upload(b"new", document_id=doc, start=start, end=end)
        k.process_one(self.conn)
        job = k.get_job(new["job_id"], self.owner)
        k.publish_version(new["version_id"], self.mutation(job, "publish"), self.owner)
        self.assertEqual(
            r.visible_versions(self.conn, "employee")[0]["version_id"],
            old["version_id"],
        )
        self.assertEqual(
            r.visible_versions(self.conn, "employee", as_of=start)[0]["version_id"],
            new["version_id"],
        )
        self.assertEqual(r.visible_versions(self.conn, "employee", as_of=end), [])
        with self.assertRaises(HTTPException):
            k.delete_document(
                doc,
                k.DeleteRequest(
                    request_id="stale",
                    preview_id=preview["preview_id"],
                    expected_revision=preview["revision"],
                ),
                self.owner,
            )
