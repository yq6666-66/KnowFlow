"""Optional headless Edge check with a disposable synthetic reviewer and wordings."""

import json
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def fixture():
    rows = []
    labels = {}
    votes = {}
    for i in range(48):
        key = str(i)
        choices = []
        for n in (0, 1):
            code = f"{2 * i + n:032x}"
            votes[code] = None
            choices.append({"code": code, "text": "示例回答。", "citation_ids": ["E1"]})
        labels[key] = {"facts": ["交接地点"], "boundary": None}
        rows.append(
            {
                "as_of": "2031-01-01",
                "actor": "测试角色",
                "case_id": key,
                "question": "会议用品在哪里交接？",
                "prior": "",
                "choices": choices,
                "references": [
                    {
                        "id": "E1",
                        "document": "演示制度.md",
                        "locator": "第 2 段",
                        "text": "在接待处交接。</script><img src=x>",
                    }
                ],
                "tool_references": [],
            }
        )
    return {
        "rows": rows,
        "labels": labels,
        "sheet": {
            "manifest_sha256": "fixture",
            "blind_digest": "unit",
            "reviewer": "",
            "votes": votes,
        },
    }


def check(target):
    data = json.dumps(fixture(), ensure_ascii=False).replace("<", r"\u003c")
    template = Path(__file__).with_name("review_page.html").read_text(encoding="utf8")
    target.write_text(template.replace("__PRIVATE_DATA__", data), encoding="utf8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge", headless=True, args=["--disable-background-networking"]
        )
        page = browser.new_page(
            accept_downloads=True, viewport={"width": 1300, "height": 850}
        )
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on(
            "request",
            lambda req: (
                errors.append(req.url)
                if req.url.startswith(("http:", "https:"))
                else None
            ),
        )
        page.goto(target.as_uri())
        expect(page.locator("img")).to_have_count(0)
        expect(page.locator("#jump option")).to_have_count(96)
        page.fill("#who", "synthetic-only")
        page.locator("#facts select").select_option("ok")
        page.select_option("#boundary", "yes")
        expect(page.locator("#count")).to_have_text("0 / 96")
        page.locator("#facts input").check()
        expect(page.locator("#count")).to_have_text("1 / 96")
        page.click("#extra")
        page.locator("#facts select").last.select_option("wrong")
        page.click("#todo")
        expect(page.locator("#jump")).to_have_value("1")
        with page.expect_download() as event:
            page.click("#save")
        path = event.value.path()
        progress = json.loads(path.read_text(encoding="utf8"))
        assert progress["idx"] == 1 and progress["work"][0]["facts"][0]["refs"] == [
            "E1"
        ]
        page.reload()
        page.set_input_files("#file", path)
        expect(page.locator("#count")).to_have_text("1 / 96")
        expect(page.locator("#export")).to_be_disabled()
        for w in progress["work"][1:]:
            w.update(boundary="no", facts=[{"value": "absent", "refs": []}])

        def upload():
            page.set_input_files(
                "#file",
                {
                    "name": "fixture.json",
                    "mimeType": "application/json",
                    "buffer": json.dumps(progress).encode(),
                },
            )

        progress["digest"] = "wrong"
        upload()
        expect(page.locator("#note")).to_contain_text("不完整")
        expect(page.locator("#export")).to_be_disabled()
        progress["digest"] = "unit"
        upload()
        expect(page.locator("#export")).to_be_enabled()
        with page.expect_download() as event:
            page.click("#export")
        votes = json.loads(event.value.path().read_text(encoding="utf8"))["votes"]
        assert len(votes) == 96 and votes["0" * 32]["facts"][1]["key"] == "extra:1"
        assert votes["0" * 32]["facts"][0]["reference"] == "E1"
        assert not votes[f"{1:032x}"]["boundary_respected"]
        page.set_viewport_size({"width": 390, "height": 812})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp) / "fixture.html")
    print("Offline review controls, 96 votes, import validation and export passed.")
