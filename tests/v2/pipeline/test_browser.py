from __future__ import annotations

from urllib.parse import quote

import pytest

from test_browser_modules import live_server  # noqa: F401


def test_shared_link_opens_workbench_and_starts_pipeline(live_server):
    playwright_api = pytest.importorskip("playwright.sync_api")
    base_url, _ = live_server
    target = "https://www.bilibili.com/video/BV1xx411c7mD"
    share_path = "/share?text=" + quote(f"标题 {target}")
    playwright = None
    try:
        playwright = playwright_api.sync_playwright().start()
        browser = playwright.chromium.launch()
    except playwright_api.Error as exc:
        if playwright is not None:
            playwright.stop()
        pytest.skip(f"Playwright 浏览器不可用：{exc}")

    created = []
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def pipeline_api(route):
        request = route.request
        if request.method == "POST":
            created.append(request.post_data_json)
            route.fulfill(status=200, json=run_payload(created=True))
            return
        if request.url.split("?")[0].rstrip("/").endswith("/api/v2/pipelines"):
            route.fulfill(
                status=200,
                json={
                    "items": [
                        {
                            "id": "synthetic-run",
                            "title": "合成分享流程",
                            "status": "queued",
                            "stage": "resolve",
                            "item_counts": {},
                            "updated_at": "2026-12-05T00:00:00+00:00",
                        }
                    ]
                },
            )
            return
        route.fulfill(status=200, json=run_payload())

    def run_payload(*, created=None):
        payload = {
            "id": "synthetic-run",
            "title": "合成分享流程",
            "status": "queued",
            "stage": "resolve",
            "items": [],
            "artifacts": [],
            "state": {"steps": {}},
            "updated_at": "2026-12-05T00:00:00+00:00",
        }
        if created is not None:
            payload["created"] = created
        return payload

    page.route("**/api/v2/pipelines**", pipeline_api)
    try:
        page.goto(base_url + share_path)
        page.locator("#login-form").wait_for(state="visible")
        page.locator("#password").fill("test-password")
        page.locator("#login-form button[type=submit]").click()
        page.locator("#home-view").wait_for(state="visible")
        page.wait_for_function("window.V2Home && document.querySelector('#pipeline-current')")
        page.wait_for_function(
            "() => document.querySelector('#pipeline-current')?.textContent.includes('合成分享流程')"
        )
        assert created and created[0]["url"] == target

        for width in (390, 768, 1440):
            page.set_viewport_size({"width": width, "height": 1000})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert not errors, errors
    finally:
        browser.close()
        playwright.stop()


def test_finalizing_failure_marks_the_failed_step(live_server):
    playwright_api = pytest.importorskip("playwright.sync_api")
    base_url, _ = live_server
    playwright = None
    try:
        playwright = playwright_api.sync_playwright().start()
        browser = playwright.chromium.launch()
    except playwright_api.Error as exc:
        if playwright is not None:
            playwright.stop()
        pytest.skip(f"Playwright 浏览器不可用：{exc}")

    summary = {
        "id": "finalizing-run",
        "title": "制种失败流程",
        "status": "needs_action",
        "stage": "finalizing",
        "item_counts": {},
        "updated_at": "2026-12-05T00:00:00+00:00",
    }
    detail = {
        **summary,
        "items": [],
        "artifacts": [],
        "state": {
            "steps": {
                "metadata": "done",
                "screenshots": "done",
                "report": "done",
                "torrent": "pending",
                "snapshot": "pending",
            }
        },
        "error": "种子文件已存在，请确认覆盖或更换文件名",
        "warnings": [],
    }

    def pipeline_api(route):
        if route.request.url.split("?")[0].rstrip("/").endswith("/api/v2/pipelines"):
            route.fulfill(status=200, json={"items": [summary]})
            return
        route.fulfill(status=200, json=detail)

    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    page.route("**/api/v2/pipelines**", pipeline_api)
    try:
        page.goto(base_url + "/")
        page.locator("#login-form").wait_for(state="visible")
        page.locator("#password").fill("test-password")
        page.locator("#login-form button[type=submit]").click()
        page.wait_for_function(
            "() => document.querySelector('#pipeline-current')?.textContent.includes('制种失败流程')"
        )
        states = page.eval_on_selector_all(
            "#pipeline-current .pipeline-step",
            "items => items.map(item => item.className)",
        )
        assert "done" in states[0]
        assert "done" in states[2]
        assert "error" in states[5]
        assert "error" not in states[0]
        assert "自动制作" in page.locator("#pipeline-current").inner_text()
    finally:
        page.close()
        browser.close()
        playwright.stop()
