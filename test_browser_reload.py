"""Headless browser integration test for live reload of synthetic local files."""
import asyncio
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory

from playwright.async_api import async_playwright, expect

from dev_server import HOST, reload_script_url, running_server
from test_dev_server import rewrite


async def check_browser_reload():
    chrome = which("google-chrome") or which("chromium")
    if not chrome:
        raise RuntimeError("Google Chrome or Chromium is required for the browser test")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        module = root / "fixture.mjs"
        stylesheet = root / "fixture.css"
        unlinked = root / "unlinked.css"
        unlinked.write_text("main { display: block; }", encoding="utf-8")
        module.write_text("document.querySelector('#status').textContent = 'before';", encoding="utf-8")
        stylesheet.write_text("#status { color: rgb(0, 0, 0); }", encoding="utf-8")
        async with running_server(root, http_port=0, reload_port=0, interval=0.05) as (http, ws):
            origin = f"http://{HOST}:{http}"
            policy = f"script-src 'self'; connect-src ws://{HOST}:{ws}"
            (root / "index.html").write_text(
                f'<!doctype html><meta http-equiv="Content-Security-Policy" content="{policy}">'
                '<link rel="stylesheet" href="/fixture.css">'
                '<main id="status"></main><script type="module" src="/fixture.mjs"></script>',
                encoding="utf-8",
            )
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(executable_path=chrome, headless=True)
                try:
                    context = await browser.new_context(service_workers="block")

                    async def local_only(route):
                        if route.request.url.startswith(origin + "/"):
                            await route.continue_()
                        else:
                            await route.abort()

                    await context.route("**/*", local_only)
                    script_path = reload_script_url(ws)
                    ordinary = await context.request.get(origin + "/")
                    client = await context.request.get(origin + script_path)
                    external_tag = f'<script src="{script_path}"></script>'
                    served_html = await ordinary.text()
                    assert served_html.count(external_tag) == 1
                    inline_html = served_html.replace(external_tag, f"<script>{await client.text()}</script>")

                    async def old_inline_fixture(route):
                        await route.fulfill(status=200, content_type="text/html", body=inline_html)

                    baseline_url = origin + "/?inline-fixture=1"
                    await context.route(baseline_url, old_inline_fixture)
                    page = await context.new_page()
                    async with page.expect_console_message(
                        lambda message: message.type == "error" and "inline script" in message.text
                        and "script-src 'self'" in message.text
                    ):
                        await page.goto(baseline_url)
                    await expect(page.locator("#status")).to_have_text("before")
                    await page.close()
                    print("Chrome blocked the inline client under the unchanged same-origin CSP.")

                    page = await context.new_page()
                    # Observe the real reload socket's handshake without asking the app
                    # to expose a test flag or changing its production client.
                    await page.add_init_script("""
                    const NativeSocket = window.WebSocket;
                    window.WebSocket = class extends NativeSocket {
                        constructor(...args) {
                            super(...args);
                            this.addEventListener('open', () => {
                                window.localReloadSocketOpen = this.url;
                            });
                        }
                    };
                    """)
                    reload_url = f"ws://{HOST}:{ws}/"
                    await page.goto(origin)
                    await expect(page.locator("meta[http-equiv=Content-Security-Policy]")).to_have_attribute("content", policy)
                    status = page.locator("#status")
                    await expect(status).to_have_text("before")
                    await expect(status).to_have_css("color", "rgb(0, 0, 0)")
                    await page.wait_for_function(
                        "url => window.localReloadSocketOpen === url", arg=reload_url, timeout=5000,
                    )
                    await asyncio.to_thread(
                        rewrite, module, "document.querySelector('#status').textContent = 'after';",
                    )
                    await expect(status).to_have_text("after", timeout=8000)
                    await page.wait_for_function(
                        "url => window.localReloadSocketOpen === url", arg=reload_url, timeout=5000,
                    )
                    await page.evaluate("window.localDevState = 'preserved during CSS refresh'")
                    await asyncio.to_thread(rewrite, stylesheet, "#status { color: rgb(0, 128, 0); }")
                    await expect(status).to_have_css("color", "rgb(0, 128, 0)", timeout=8000)
                    await expect(status).to_have_text("after")
                    assert await page.evaluate("window.localDevState") == "preserved during CSS refresh"
                    print("Chrome applied linked CSS without losing in-page state.")
                    async with page.expect_event(
                        "framenavigated", lambda frame: frame == page.main_frame, timeout=8000
                    ):
                        await asyncio.to_thread(rewrite, unlinked, "main { display: grid; }")
                    await expect(status).to_have_text("after")
                    assert await page.evaluate("() => typeof window.localDevState === 'undefined'")
                    assert page.url == origin + "/"
                    print("Chrome reloaded the document for a stylesheet not linked on the page.")
                    print("Chrome changed rendered text and CSS after local file edits without manual navigation.")
                finally:
                    await browser.close()


if __name__ == "__main__":
    asyncio.run(check_browser_reload())
