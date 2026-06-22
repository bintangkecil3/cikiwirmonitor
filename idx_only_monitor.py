#!/usr/bin/env python3
"""
IDX Keterbukaan Informasi Monitor - versi GitHub Actions
===========================================================
Versi standalone (khusus IDX saja) dari idx_monitor.py, didesain untuk
jalan di GitHub Actions (server gratis GitHub), bukan di laptop Anda.

Beda dengan versi laptop:
  - Token Telegram diambil dari environment variable (diisi lewat GitHub
    Secrets), bukan dari config.json.
  - Dijalankan SEKALI per panggilan (--once selalu aktif), dipanggil
    berulang oleh GitHub Actions schedule (cron), bukan loop sendiri.
  - State (seen_entries) disimpan ke file JSON yang di-commit balik ke
    repo oleh workflow setelah script ini selesai jalan.

Lihat README_GITHUB_ACTIONS.md untuk cara setup lengkap.
"""

import json
import os
import re
import sys
import hashlib
import traceback
from pathlib import Path
from datetime import datetime

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "seen_entries_idx.json"
DEBUG_DIR = BASE_DIR / "debug"

IDX_URL = "https://www.idx.co.id/id/perusahaan-tercatat/keterbukaan-informasi"

BULAN_ID = (
    "Januari|Februari|Maret|April|Mei|Juni|Juli|Agustus|"
    "September|Oktober|November|Desember"
)
IDX_DATE_RE_STR = rf"\d{{1,2}}\s+(?:{BULAN_ID})\s+\d{{4}}\s+\d{{2}}:\d{{2}}:\d{{2}}"
IDX_DATE_RE = re.compile(IDX_DATE_RE_STR, re.IGNORECASE)
IDX_ENTRY_PATTERN = re.compile(
    rf"(?P<dt>{IDX_DATE_RE_STR})\s*\n(?P<rest>.*?)(?=\n{IDX_DATE_RE_STR}|\Z)",
    re.S | re.IGNORECASE,
)

IDX_CANDIDATE_ROW_SELECTORS = [
    "table tbody tr",
    ".list-announcement li",
    ".announcement-item",
    ".disclosure-item",
    "[class*='announcement'] li",
    "[class*='disclosure'] li",
]


def log(msg: str):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            log("WARNING: state rusak, mulai ulang dari kosong.")
    return {"seen_ids": [], "baseline_done": False}


def save_state(state: dict):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def make_id(*parts: str) -> str:
    raw = "|".join(p.strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def dump_debug(page):
    DEBUG_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        page.screenshot(path=str(DEBUG_DIR / f"idx_{ts}_screenshot.png"), full_page=True)
    except Exception as e:
        log(f"WARNING: gagal simpan screenshot: {e}")
    try:
        with open(DEBUG_DIR / f"idx_{ts}_page.html", "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception as e:
        log(f"WARNING: gagal simpan HTML: {e}")
    log(f"Debug tersimpan di folder: {DEBUG_DIR} (prefix idx_{ts})")


def extract_via_selectors(page) -> list[dict]:
    for sel in IDX_CANDIDATE_ROW_SELECTORS:
        try:
            rows = page.query_selector_all(sel)
        except Exception:
            continue
        if len(rows) < 2:
            continue
        entries = []
        for row in rows:
            text = (row.inner_text() or "").strip()
            m = IDX_DATE_RE.search(text)
            if not m:
                continue
            dt_str = m.group(0)
            title = text.replace(dt_str, "").strip(" ·-\n")
            if title:
                entries.append({"dt": dt_str, "title": title[:300]})
        if entries:
            return entries
    return []


def extract_via_regex(page) -> list[dict]:
    text = page.inner_text("body")
    entries = []
    for m in IDX_ENTRY_PATTERN.finditer(text):
        dt_str = m.group("dt").strip()
        rest_lines = [ln.strip() for ln in m.group("rest").split("\n") if ln.strip()]
        if not rest_lines:
            continue
        title = rest_lines[0][:300]
        attachment = ""
        if len(rest_lines) > 1 and rest_lines[1].lower().endswith(".pdf"):
            attachment = rest_lines[1][:200]
        entries.append({"dt": dt_str, "title": title, "attachment": attachment})
    return entries


def fetch_idx_entries(page) -> list[dict]:
    page.goto(IDX_URL, wait_until="networkidle", timeout=45000)
    page.wait_for_timeout(2500)

    entries = extract_via_selectors(page)
    if not entries:
        entries = extract_via_regex(page)
    if not entries:
        dump_debug(page)

    seen_local, result = set(), []
    for e in entries:
        eid = make_id(e["dt"], e["title"])
        if eid in seen_local:
            continue
        seen_local.add(eid)
        e["id"] = eid
        result.append(e)
    return result


def send_telegram(message: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log("WARNING: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID belum diset (GitHub Secrets).")
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            timeout=15,
        )
        if resp.status_code != 200:
            log(f"WARNING: Telegram gagal kirim ({resp.status_code}): {resp.text[:200]}")
    except Exception as e:
        log(f"WARNING: Telegram error: {e}")


def notify_new_entry(entry: dict):
    lines = ["📢 BARU - IDX Keterbukaan Informasi", "", f"🕒 {entry['dt']}", f"📄 {entry['title']}"]
    if entry.get("attachment"):
        lines.append(f"📎 {entry['attachment']}")
    lines += ["", f"Sumber: {IDX_URL}"]
    text = "\n".join(lines)
    log(f"ENTRI BARU: {entry['title']}")
    send_telegram(text)


def main():
    state = load_state()
    seen_ids = set(state.get("seen_ids", []))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            locale="id-ID",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        BLOCKED_TYPES = {"image", "font", "media", "stylesheet"}

        def _block_heavy_assets(route):
            if route.request.resource_type in BLOCKED_TYPES:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", _block_heavy_assets)

        try:
            entries = fetch_idx_entries(page)
        except PWTimeout:
            log("WARNING: Timeout saat memuat halaman IDX.")
            entries = []
        except Exception as e:
            log(f"ERROR saat fetch: {e}")
            log(traceback.format_exc(limit=2))
            entries = []
        finally:
            browser.close()

    if not entries:
        log("WARNING: Tidak ada entri terbaca dari IDX kali ini (mungkin diblokir Cloudflare).")
        # Tetap simpan state supaya file seen_entries_idx.json selalu ada
        # dan workflow git commit tidak gagal karena file tidak ditemukan
        save_state(state)
        return

    new_entries = [e for e in entries if e["id"] not in seen_ids]

    if not state.get("baseline_done"):
        for e in entries:
            seen_ids.add(e["id"])
        state["baseline_done"] = True
        log(f"Baseline tersimpan: {len(entries)} entri awal (tidak dinotifikasi).")
    elif new_entries:
        for e in reversed(new_entries):
            notify_new_entry(e)
            seen_ids.add(e["id"])
    else:
        log(f"Tidak ada entri baru. (total terpantau: {len(seen_ids)})")

    # batasi ukuran state supaya tidak terus membengkak
    seen_ids = set(list(seen_ids)[-300:])
    state["seen_ids"] = list(seen_ids)
    save_state(state)


if __name__ == "__main__":
    main()
