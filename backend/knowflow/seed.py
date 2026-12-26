"""Only synthetic fixtures. The marker also protects intentional deletions on restart."""

from io import BytesIO

from docx import Document
from openpyxl import Workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from .cases import supplemental_documents
from .knowledge import seed_document


def samples():
    yield (
        "travel",
        "差旅管理制度.md",
        (
            "# 差旅管理制度（合成）\n\n## 第 6 条 申请时限\n员工出差前至少提前 2 个工作日提交差旅申请。\n"
        ).encode(),
    )
    wb = Workbook()
    sheet = wb.active
    sheet.title = "境内住宿"
    sheet.append(["城市", "等级", "住宿上限（元/人/晚）"])
    for i in range(2, 7):
        sheet.append([["北京", "广州", "深圳", "苏州", "成都"][i - 2], "A级", 550])
    sheet.append(["上海", "A级", 600])
    sheet.append(["上海", "B级", 600])
    sheet.append(["杭州", "B级", 450])
    out = BytesIO()
    wb.save(out)
    yield "travel", "住宿标准表-v3.2.xlsx", out.getvalue()
    doc = Document()
    doc.add_heading("VPN 历史工单（合成）", level=1)
    doc.add_paragraph("客户端 2.1 登录超时，检查代理设置。")
    doc.add_paragraph("客户端 3.0 登录超时，校准系统时间。")
    doc.add_paragraph("客户端 3.0 升级后无法同步，重新加载同步配置。")
    out = BytesIO()
    doc.save(out)
    yield "it", "VPN历史工单.docx", out.getvalue()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    out = BytesIO()
    pdf = Canvas(out)
    pdf.setFont("STSong-Light", 14)
    pdf.drawString(60, 780, "休假管理办法（合成）")
    pdf.drawString(60, 750, "员工年假需提前 3 个工作日申请。")
    pdf.save()
    yield "hr", "休假管理办法.pdf", out.getvalue()
    for item in supplemental_documents():
        yield item["kb_id"], item["filename"], item["data"]


def seed(c):
    c.execute("CREATE TABLE IF NOT EXISTS fixture_versions(version text PRIMARY KEY)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS builtin_versions(version_id text PRIMARY KEY)"
    )
    if c.execute(
        "INSERT INTO fixture_versions VALUES('synthetic-v1') ON CONFLICT DO NOTHING RETURNING version"
    ).fetchone():
        for kb, name, data in samples():
            created = seed_document(
                c, kb, name, data, "evaluator" if kb == "eval" else "maintainer"
            )
            if created.get("status") == "active":
                c.execute(
                    "INSERT INTO builtin_versions VALUES(%s)", (created["version_id"],)
                )


def initialize():
    from .db import db, init_core
    from .evaluations import init_evaluations
    from .knowledge import init_knowledge
    from .management import init_configs

    with db() as c:
        c.execute("SELECT pg_advisory_xact_lock(735767)")
        for init in (init_core, init_knowledge, init_configs, init_evaluations, seed):
            init(c)


if __name__ == "__main__":
    initialize()
