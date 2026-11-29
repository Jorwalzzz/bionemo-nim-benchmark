"""Live FastAPI + Playwright end-to-end integration test for BioNeMo Cockpit."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 15.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2.0) as resp:  # nosec B310
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.25)
    raise RuntimeError(f"Live FastAPI server failed health check within {timeout_s}s: {last_err}")


def test_live_fastapi_cockpit_e2e() -> None:
    tracked_results = [
        REPO_ROOT / "results" / "CANDIDATE_SELECTION_DOSSIER.md",
        REPO_ROOT / "results" / "top_leads_docked.sdf",
    ]
    backups: dict[Path, bytes | None] = {
        p: p.read_bytes() if p.exists() else None for p in tracked_results
    }

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT}"
    env["DISABLE_TRIAL_LIMIT"] = "true"
    env["USE_MOCK"] = "true"

    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "uvicorn",
            "serve_cockpit:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        health = _wait_for_health(base_url, timeout_s=15.0)
        assert health.get("status") in {"ok", "healthy"}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            page = context.new_page()
            page.add_init_script("localStorage.setItem('bionemo_guide_seen', 'true');")

            console_errors: list[str] = []
            http_errors: list[str] = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on(
                "response",
                lambda resp: http_errors.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
            )

            page.goto(f"{base_url}/cockpit.html", wait_until="networkidle")
            page.keyboard.press("Escape")

            # 1. Trigger discovery run (sign in via 1-click reviewer demo login if auth modal opens)
            page.locator("#runBtn").click()
            demo_btn = page.locator('[data-action="demo-login"]').first
            if demo_btn.is_visible():
                demo_btn.click()
                page.locator("#authModal[open]").wait_for(state="detached", timeout=5000)
                page.locator("#runBtn[data-action='run-discovery']").wait_for(state="visible", timeout=5000)
                page.locator("#runBtn").click()

            page.locator("#leadsContainer .lead-card").first.wait_for(state="visible", timeout=25000)

            # Verify runId was recorded in browser state
            run_id = page.evaluate("() => window.state?.runId || window.activeRunResult?.runId || ''")
            assert run_id, "Expected live discovery run to populate runId"

            # 2. Verify POST ./api/molecule/svg renders as blob: <img> with zero CSP errors
            page.locator("#workbenchSmilesInput").fill("CC(=O)Nc1ccc(O)cc1")
            page.locator("#workbenchSmilesInput").dispatch_event("input")
            page.wait_for_function(
                """() => {
                    const img = document.getElementById('wb2dPreviewImg');
                    return img && !img.classList.contains('hidden') && (img.src || '').startsWith('blob:');
                }""",
                timeout=10000,
            )

            # 3. Verify POST ./api/redock + delta + Revert
            page.locator('[data-action="trigger-redock"]').click()
            page.wait_for_function(
                """() => {
                    const el = document.getElementById('redockAffinityDisplay');
                    return el && el.textContent && el.textContent.trim().length > 0;
                }""",
                timeout=10000,
            )
            revert_btn = page.locator('[data-action="revert-lead"]')
            if revert_btn.count() > 0 and revert_btn.first.is_visible():
                revert_btn.first.click()

            # 4. Verify GET /api/dossier?run_id=... returns X-Dossier-Source: live-run
            dossier_check = page.evaluate(
                """async (rid) => {
                    const res = await fetch(`./api/dossier?run_id=${encodeURIComponent(rid)}`);
                    return {
                        status: res.status,
                        source: res.headers.get('X-Dossier-Source'),
                        text: await res.text()
                    };
                }""",
                run_id,
            )
            assert dossier_check["status"] == 200
            assert dossier_check["source"] == "live-run"
            assert "BioNeMo" in dossier_check["text"] or "#" in dossier_check["text"]

            # 5. Verify POST /api/dossier/pdf returns %PDF- bytes
            pdf_magic = page.evaluate(
                """async (rid) => {
                    const res = await fetch('./api/dossier/pdf', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-BioNeMo-CSRF': '1' },
                        body: JSON.stringify({
                            run_id: rid,
                            target: 'KRAS G12D',
                            pdb_id: '7RPZ',
                            provenance: 'Measured / Live Backend',
                            leads: window.state?.currentLeads || []
                        })
                    });
                    const buf = new Uint8Array(await res.arrayBuffer());
                    const header = String.fromCharCode(...buf.slice(0, 5));
                    return { status: res.status, header, size: buf.length };
                }""",
                run_id,
            )
            assert pdf_magic["status"] == 200
            assert pdf_magic["header"] == "%PDF-"
            assert pdf_magic["size"] > 100

            assert console_errors == [], f"Console/CSP errors: {console_errors}"
            assert http_errors == [], f"Unexpected HTTP >=400 responses: {http_errors}"
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for path, data in backups.items():
            if data is not None:
                path.write_bytes(data)
            elif path.exists():
                path.unlink()
