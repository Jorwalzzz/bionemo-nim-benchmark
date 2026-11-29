"""Visual, Contrast, 3D Stage, OT-2 Drawer, and Idle-GPU Playwright Gate for Welcome B+ Redesign."""

from __future__ import annotations

import json
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _start_static_server() -> tuple[ThreadingHTTPServer, int]:
    handler = partial(_QuietHandler, directory=str(REPO_ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _parse_rgb(css_color: str) -> tuple[int, int, int]:
    nums = [int(x.strip()) for x in css_color.split("(")[1].split(")")[0].split(",")[:3]]
    return nums[0], nums[1], nums[2]


def _contrast_ratio(fg_css: str, bg_css: str) -> float:
    l1 = _relative_luminance(_parse_rgb(fg_css))
    l2 = _relative_luminance(_parse_rgb(bg_css))
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_welcome_visual_b_plus_redesign_gates() -> None:
    summary = json.loads((REPO_ROOT / "results" / "benchmark_summary.json").read_text(encoding="utf-8"))
    headline = summary["benchmark_metadata"]["headline_metric"]
    geomean_expected = f"{headline['geometric_mean_speedup']:.1f}×"

    server, port = _start_static_server()
    base_url = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()

            console_errors: list[str] = []
            http_404s: list[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("response", lambda r: http_404s.append(r.url) if r.status == 404 else None)

            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            assert page.eval_on_selector("#hero h1", "el => getComputedStyle(el).opacity") == "1"
            assert page.locator("#hero canvas").count() == 0

            page.wait_for_load_state("networkidle")
            assert page.locator("#heroFocalValue").inner_text().strip() == geomean_expected

            # Zero idle infinite animations at y=0
            time.sleep(2.0)
            running_infinite = page.evaluate(
                """() => document.getAnimations()
                    .filter(a => a.playState === 'running' && a.effect && a.effect.getTiming().iterations === Infinity)
                    .map(a => a.effect.target ? a.effect.target.className : 'unknown')"""
            )
            assert running_infinite == [], f"Found idle infinite animations: {running_infinite}"

            # Compact OT-2 collapsed right pane (no empty tall black box)
            ot2_collapsed_h = page.eval_on_selector(".ot2-code-pane", "el => el.getBoundingClientRect().height")
            assert ot2_collapsed_h < 280, f"Expected compact collapsed OT-2 pane (<280px), got {ot2_collapsed_h}px"
            page.locator(".ot2-code-pane details > summary").click()
            assert page.locator(".ot2-code-pane details[open]").count() == 1

            # Dual-theme WCAG AA (>=4.5:1) across Hero CTAs, CLI, OT-2, and Pose Lab stage
            for theme in ("dark", "light"):
                page.evaluate(
                    """t => {
                        if (t === 'light') document.documentElement.setAttribute('data-theme', 'light');
                        else document.documentElement.removeAttribute('data-theme');
                    }""",
                    theme,
                )
                page.wait_for_timeout(120)

                for fg_sel, bg_sel in (
                    (".btn-hero-primary", ".btn-hero-primary"),
                    (".cli-command-code", ".cli-terminal-pane"),
                    (".ot2-code-pre", ".ot2-code-pane"),
                ):
                    fg = page.eval_on_selector(fg_sel, "el => getComputedStyle(el).color")
                    bg = page.eval_on_selector(bg_sel, "el => getComputedStyle(el).backgroundColor")
                    ratio = _contrast_ratio(fg, bg)
                    assert ratio >= 4.5, f"{theme} {fg_sel} on {bg_sel} contrast {ratio:.2f} < 4.5 ({fg} vs {bg})"

                # Verify Pose Lab schematic / stage non-blank & theme-synced background
                page.locator("#pose-lab").scroll_into_view_if_needed()
                page.wait_for_timeout(400)
                stage_bg = page.eval_on_selector(".pose-lab-stage", "el => getComputedStyle(el).backgroundImage + ' ' + getComputedStyle(el).backgroundColor")
                if theme == "light":
                    assert "rgb(5, 7, 10)" not in stage_bg, f"Light mode #pose-lab must not show dark #05070A: {stage_bg}"
                assert page.locator("#pose-static-schematic svg").count() == 1

            # Responsive 0px overflow on desktop and mobile
            assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(150)
            assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0

            # Reduced motion check
            page.emulate_media(reduced_motion="reduce")
            page.goto(f"{base_url}/index.html", wait_until="networkidle")
            assert page.eval_on_selector("#hero h1", "el => getComputedStyle(el).opacity") == "1"

            assert console_errors == [], f"Console errors: {console_errors}"
            assert http_404s == [], f"HTTP 404s: {http_404s}"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
