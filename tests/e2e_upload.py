"""Browser upload test: real Chromium, real backend, real multipart POST.

    python tests/e2e_upload.py http://127.0.0.1:12000/ clip.mp4
    python tests/e2e_upload.py https://dub.example.com/ clip.mp4 --abort-first

--abort-first resets the connection on the first POST, which is exactly what the
"network error during upload" bug report looked like, and asserts the SPA retries
and still creates the job. Needs `pip install playwright && playwright install chromium`.
"""

import argparse
import asyncio
import sys

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover - optional dependency
    print("playwright is not installed: pip install playwright && playwright install chromium")
    sys.exit(2)


async def run(url, path, abort_first, timeout_s):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context()).new_page()
        posts = []
        aborted = {"done": False}

        page.on("requestfailed", lambda r: print(f"[requestfailed] {r.method} {r.url} -> {r.failure}"))

        async def route_jobs(route):
            if abort_first and not aborted["done"]:
                aborted["done"] = True
                print("[fault] resetting the first POST /api/jobs")
                await route.abort("connectionreset")
                return
            await route.continue_()

        await page.route("**/api/jobs", route_jobs)
        page.on(
            "response",
            lambda r: posts.append(r.status) if r.request.method == "POST" and "/api/jobs" in r.url else None,
        )

        await page.goto(url, wait_until="networkidle")
        await page.set_input_files("input[type=file]", path)
        await page.get_by_role("button", name="DUB TO HINDI").click()

        job_id = None
        waited = 0
        while waited < timeout_s * 1000 and not job_id:
            await page.wait_for_timeout(1000)
            waited += 1000
            footer = await page.inner_text("footer")
            if "job " in footer:
                job_id = footer.split("job ")[-1].strip()

        body = await page.inner_text("body")
        errors = [line for line in body.splitlines() if "failed" in line.lower()]
        await browser.close()

        print(f"POST statuses: {posts}")
        print(f"job id: {job_id}")
        print(f"error lines: {errors[:3]}")
        return job_id, posts, aborted["done"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("file")
    parser.add_argument("--abort-first", action="store_true")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    job_id, posts, aborted = asyncio.run(run(args.url, args.file, args.abort_first, args.timeout))
    if not job_id or not posts or posts[-1] != 201:
        print("RESULT: FAIL")
        return 1
    if args.abort_first and not aborted:
        print("RESULT: FAIL (the simulated failure never fired)")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
