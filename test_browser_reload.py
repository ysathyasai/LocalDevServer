"""Headless browser integration test for live reload of synthetic local files."""
import asyncio
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory

from playwright.async_api import async_playwright, expect

from dev_server import HOST, running_server
from test_dev_server import rewrite


async def check_browser_reload():
    chrome = which("google-chrome") or which("chromium")
    if not chrome:
        raise RuntimeError("Google Chrome or Chromium is required for the browser test")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "index.html").write_text(
            '<!doctype html><link rel="stylesheet" href="/fixture.css">'
            '<main id="status"></main><script type="module" src="/fixture.mjs"></script>',
            encoding="utf-8",
        )
        module = root / "fixture.mjs"
        stylesheet = root / "fixture.css"
        module.write_text("document.querySelector('#status').textContent = 'before';", encoding="utf-8")
        stylesheet.write_text("#status { color: rgb(0, 0, 0); }", encoding="utf-8")
        async with running_server(root, http_port=0, reload_port=0, interval=0.05) as (http, ws):
            origin = f"http://{HOST}:{http}"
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
                    await asyncio.to_thread(rewrite, stylesheet, "#status { color: rgb(0, 128, 0); }")
                    await expect(status).to_have_css("color", "rgb(0, 128, 0)", timeout=8000)
                    await expect(status).to_have_text("after")
                    assert page.url == origin + "/"
                    print("Chrome changed rendered text and CSS after local file edits without manual navigation.")
                finally:
                    await browser.close()


if __name__ == "__main__":
    asyncio.run(check_browser_reload())
