"""Optional real-browser regression against fake data; never logs into the platform."""

import threading
import logging
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from hope.data_analysis_ui.app import create_app
from hope.data_analysis_ui.service import DataService
from hope.data_analysis_ui.tests.fixtures import NativeClient


def main():
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    service = DataService(NativeClient)
    server = make_server("127.0.0.1", 0, create_app(service), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch("runpy.run_path", return_value={}), sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"http://127.0.0.1:{server.server_port}")
            expect(page.locator("#query-button")).to_be_enabled(timeout=20000)
            for kind in ("overview", "ad", "events", "logs"):
                page.click(f"[data-report='{kind}']")
                page.click("[data-days='1']")
                page.click("#query-button")
                expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
                expect(page.locator("#updated-at")).not_to_have_text("尚未查询 · 本地工作空间", timeout=15000)
                expect(page.locator("#data-table tbody tr")).not_to_have_count(0)
                expect(page.locator("#error")).to_be_hidden()
                if kind == "events":
                    page.locator("#advanced").evaluate("element => element.open = true")
                    page.locator("#filter-events-user_types").fill("新用户")
                    page.locator("#filter-events-user_types").press("Enter")
                    page.click("#query-button")
                    expect(page.locator("#progress")).to_be_hidden(timeout=15000)
                    expect(page.locator("#error")).to_be_hidden()
                if kind == "logs":
                    page.locator("#data-table tbody tr").last.click()
                    expect(page.locator("#row-dialog")).to_be_visible()
                    expect(page.locator("#row-detail")).to_contain_text("<img src=x onerror=alert(1)>")
                    assert page.locator("#row-dialog img").count() == 0
                    page.click("#close-dialog")
                with page.expect_download() as download:
                    page.click("button[data-format='csv']")
                assert download.value.suggested_filename.endswith(".csv")
                print(f"{kind}: query, table, and CSV download OK")
            page.click("[data-report='overview_original']")
            expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
            expect(page.locator(".product-picker")).to_be_hidden()
            expect(page.locator("[data-original-group='event_date']")).to_be_checked()
            page.locator("#start-date").fill("2026-01-01")
            page.locator("#end-date").fill("2026-01-01")
            page.click("#query-button")
            expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
            expect(page.locator("#data-table tbody tr")).to_have_count(1)
            header = page.get_by_role("columnheader", name="RR D1", exact=True)
            expect(header).to_be_visible()
            column = header.evaluate("el => [...el.parentElement.children].indexOf(el)")
            expect(page.locator("#data-table tbody tr").first.locator("td").nth(column)).to_have_text("55.17%")
            page.click("#show-event")
            expect(page.get_by_role("columnheader", name="Event Revenue", exact=True)).to_be_visible()
            page.locator("[data-original-group='event_date']").uncheck()
            page.locator("#end-date").fill("2026-01-02")
            page.click("#query-button")
            expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
            expect(page.locator("#data-table tbody .total-row")).to_have_count(1)
            expect(page.locator("#data-table tbody tr")).to_have_count(1)
            page.locator("[data-original-group='product_id']").check()
            page.click("#query-button")
            expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
            expect(page.locator("#row-count")).to_have_text("1")
            expect(page.locator("#data-table tbody tr")).to_have_count(2)
            page.click("#show-all")
            expect(page.locator("#row-count")).to_have_text("2")
            expect(page.locator("#data-table tbody tr")).to_have_count(3)
            expect(page.locator("#data-table tbody")).to_contain_text("Other Product")
            with page.expect_download() as download:
                page.click("button[data-format='csv']")
            assert "_all.csv" in download.value.suggested_filename
            page.locator("[data-original-group='product_id']").uncheck()
            page.locator("#filter-overview_original-product_ids").fill("1113")
            page.locator("#filter-overview_original-product_ids").press("Enter")
            expect(page.locator("[data-original-group='product_id']")).not_to_be_checked()
            page.click("#query-button")
            expect(page.locator("#query-button")).to_be_enabled(timeout=15000)
            expect(page.locator("#data-table tbody tr")).to_have_count(1)
            expect(page.locator("#scope-caption")).to_contain_text("已选 1 个 App")
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.locator("html").evaluate("element => element.scrollWidth") <= 390
            page.set_viewport_size({"width": 1440, "height": 1000})
            print("Original overview: retention, date/app groups, Show All/Event, filters, export, and mobile layout OK")
            page.click("[data-report='logs']")
            page.select_option("#product", "222")
            expect(page.locator("#query-button")).to_be_enabled()
            expect(page.locator("#row-count")).to_have_text("0")
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.locator("body").bounding_box()["width"] <= 390
            assert page.locator("html").evaluate("element => element.scrollWidth") <= 390
            expect(page.locator("#query-button")).to_be_visible()
            assert not errors, errors
            browser.close()
            print("Product switch, narrow layout, safe parameter display, and browser console OK")
    finally:
        server.shutdown()
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
