import json
import os
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib import parse, request
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

BASE_DIR = Path(__file__).parent
ENV_FILE = BASE_DIR / ".env"
STATE_FILE = BASE_DIR / "state_harian.json"
PR_COOKIES_FILE = BASE_DIR / "cookies_pr.json"
IG_COOKIES_FILE = BASE_DIR / "cookies_ig.json"
PROFILE_DIR = BASE_DIR / "profil_browser" / "sesi_utama"
DEBUG_IG_SHOT = BASE_DIR / "debug_ig.png"
DEBUG_PR_SHOT = BASE_DIR / "debug_pr.png"


def muat_env_sederhana(path: Path) -> None:
    if not path.exists():
        return
    try:
        for baris in path.read_text(encoding="utf-8").splitlines():
            teks = baris.strip()
            if not teks or teks.startswith("#") or "=" not in teks:
                continue
            kunci, nilai = teks.split("=", 1)
            kunci = kunci.strip()
            nilai = nilai.strip().strip('"').strip("'")
            if kunci and kunci not in os.environ:
                os.environ[kunci] = nilai
    except Exception as e:
        print(f"[ENV WARN] Gagal membaca .env: {e}")


muat_env_sederhana(ENV_FILE)

API_BASE = os.getenv("PR_API_BASE", "https://api.pr.social/api/v1").strip()
API_TOKEN = os.getenv("PR_API_TOKEN", "prsa_170183cda45a53354c27e49ff9a105c88477fa38d01d544d").strip()
TARGET_SERVICE_ID = int(os.getenv("TARGET_SERVICE_ID", "1"))

TELE_BOT_TOKEN = os.getenv("TELE_BOT_TOKEN", "9003296310:AAF_NSa3V20GwHaG2xqOY89Ft8MqDswBcKA").strip()
TELE_CHAT_ID = os.getenv("TELE_CHAT_ID", "5632151328").strip()
# 0 = kirim hanya saat status atau pendapatan hari ini berubah (kecuali mode realtime aktif)
TELE_MIN_INTERVAL_DETIK = int(os.getenv("TELE_MIN_INTERVAL_DETIK", "0"))
REALTIME_INTERVAL_DETIK = int(os.getenv("REALTIME_INTERVAL_DETIK", "20"))

TASKS_URL = "https://pr.social/tasks?net=instagram"
IG_URL = "https://www.instagram.com/"

HEADLESS_NO_POPUP = os.getenv("HEADLESS_NO_POPUP", "true").strip().lower() in ("1", "true", "yes")
AUTO_FOLLOW_ENABLED = os.getenv("AUTO_FOLLOW_ENABLED", "true").strip().lower() in ("1", "true", "yes")
AUTO_LIKE_ENABLED = os.getenv("AUTO_LIKE_ENABLED", "true").strip().lower() in ("1", "true", "yes")
MAX_REPEAT_SAME_TARGET = int(os.getenv("MAX_REPEAT_SAME_TARGET", "2"))
STUCK_SLEEP_MIN = int(os.getenv("STUCK_SLEEP_MIN", "20"))
STUCK_SLEEP_MAX = int(os.getenv("STUCK_SLEEP_MAX", "40"))
RATE_LIMIT_COOLDOWN_MIN = int(os.getenv("RATE_LIMIT_COOLDOWN_MIN", "300"))
RATE_LIMIT_COOLDOWN_MAX = int(os.getenv("RATE_LIMIT_COOLDOWN_MAX", "600"))
MAX_RATE_LIMIT_HITS = int(os.getenv("MAX_RATE_LIMIT_HITS", "3"))

_state_lock = threading.Lock()
_runtime = {
    "status": "Berjalan",
    "pendapatan_hari_ini": "Belum terdeteksi",
    "tugas_selesai_sesi": 0,
    "skipped_targets": [],
    "realtime_aktif": False,
    "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "start_ts": time.time(),
}

_last_tele_hash = ""
_last_tele_ts = 0.0
_last_update_id = 0
_stop_poller = threading.Event()
_cookies_updated = threading.Event()


def simpan_state_harian(tanggal: str, status: str, pendapatan_hari_ini: str, tugas_selesai: int) -> None:
    try:
        STATE_FILE.write_text(
            json.dumps(
                {
                    "tanggal": tanggal,
                    "status": status,
                    "pendapatan_hari_ini": pendapatan_hari_ini,
                    "tugas_selesai_sesi": tugas_selesai,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def kirim_pesan_langsung(teks: str) -> bool:
    if not TELE_BOT_TOKEN or not TELE_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELE_BOT_TOKEN}/sendMessage"
    data = {
        "chat_id": TELE_CHAT_ID,
        "text": teks,
        "disable_web_page_preview": "true",
    }
    encoded = parse.urlencode(data).encode("utf-8")
    req = request.Request(url, data=encoded, method="POST")
    try:
        with request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok"))
    except Exception as e:
        print(f"[TELE ERROR] {e}")
        return False


def kirim_status_dan_pendapatan(status: str, pendapatan_hari_ini: str, paksa: bool = False) -> None:
    """Kirim notifikasi Telegram ringkas (status & pendapatan hari ini) saat berubah atau realtime."""
    global _last_tele_hash, _last_tele_ts

    tanggal_ini = datetime.now().strftime("%Y-%m-%d")
    pendapatan_bersih = (pendapatan_hari_ini or "Belum terdeteksi").strip()

    with _state_lock:
        _runtime["status"] = status
        _runtime["pendapatan_hari_ini"] = pendapatan_bersih
        _runtime["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tugas_selesai = _runtime["tugas_selesai_sesi"]
        realtime_on = _runtime["realtime_aktif"]

    simpan_state_harian(tanggal_ini, status, pendapatan_bersih, tugas_selesai)

    if not TELE_BOT_TOKEN or not TELE_CHAT_ID:
        return

    sekarang = time.time()
    signature = f"{tanggal_ini}|{status}|{pendapatan_bersih}"
    berubah = signature != _last_tele_hash

    interval_aktif = REALTIME_INTERVAL_DETIK if realtime_on else TELE_MIN_INTERVAL_DETIK
    lewat_interval = (interval_aktif > 0) and ((sekarang - _last_tele_ts) >= interval_aktif)

    if not (paksa or berubah or lewat_interval):
        return

    teks = (
        f"Status: {status}\n"
        f"Pendapatan hari ini: {pendapatan_bersih}"
    )
    if kirim_pesan_langsung(teks):
        _last_tele_hash = signature
        _last_tele_ts = sekarang


def cek_layanan_api(service_id: int = TARGET_SERVICE_ID) -> dict | None:
    if not API_TOKEN:
        return None
    try:
        resp = requests.get(
            f"{API_BASE}/services",
            params={"api_token": API_TOKEN},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("error"):
            print(f"[API WARN] Error dari API: {payload.get('error')}")
            return None
        for svc in payload.get("services", []):
            if svc.get("service_id") == service_id:
                return svc
    except Exception as e:
        print(f"[API WARN] Gagal membaca /services: {e}")
    return None


def simpan_dan_validasi_cookies(raw_teks: str, tujuan_file: Path) -> tuple[bool, str]:
    teks = (raw_teks or "").strip()
    if not teks:
        return False, "Isi cookie kosong."

    try:
        data = json.loads(teks)
        if not isinstance(data, list) or len(data) == 0:
            return False, "Format JSON harus berupa list/array cookie yang tidak kosong."
        valid_items = [x for x in data if isinstance(x, dict) and x.get("name")]
        if not valid_items:
            return False, "Tidak ada item cookie valid (field 'name' tidak ditemukan)."
        tujuan_file.write_text(json.dumps(valid_items, indent=2), encoding="utf-8")
        _cookies_updated.set()
        return True, f"Berhasil menyimpan {len(valid_items)} cookie ke {tujuan_file.name}."
    except json.JSONDecodeError:
        pairs = []
        for bagian in re.split(r"[;\n]+", teks):
            bagian = bagian.strip()
            if "=" not in bagian:
                continue
            k, v = bagian.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                domain = ".instagram.com" if tujuan_file == IG_COOKIES_FILE else ".pr.social"
                pairs.append({"name": k, "value": v, "domain": domain, "path": "/"})
        if not pairs:
            return False, "Format bukan JSON valid dan bukan pasangan 'key=value'."
        tujuan_file.write_text(json.dumps(pairs, indent=2), encoding="utf-8")
        _cookies_updated.set()
        return True, f"Berhasil menyimpan {len(pairs)} cookie ke {tujuan_file.name}."


def unduh_dokumen_telegram(doc_obj: dict) -> str | None:
    file_id = doc_obj.get("file_id")
    if not file_id or not TELE_BOT_TOKEN:
        return None
    try:
        meta_url = f"https://api.telegram.org/bot{TELE_BOT_TOKEN}/getFile?file_id={parse.quote(str(file_id))}"
        with request.urlopen(meta_url, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        file_path = ((meta.get("result") or {}).get("file_path") or "").strip()
        if not file_path:
            return None
        dl_url = f"https://api.telegram.org/file/bot{TELE_BOT_TOKEN}/{file_path}"
        with request.urlopen(dl_url, timeout=20) as fresp:
            return fresp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"[TELE DOC ERROR] {e}")
        return None


def tangani_perintah_menu(teks_pesan: str) -> str | None:
    raw_teks = (teks_pesan or "").strip()
    cmd = raw_teks.lower()
    if not cmd.startswith("#"):
        return None

    if cmd.startswith("#setig "):
        payload = raw_teks[7:].strip()
        _, pesan = simpan_dan_validasi_cookies(payload, IG_COOKIES_FILE)
        return pesan

    if cmd.startswith("#setpr "):
        payload = raw_teks[7:].strip()
        _, pesan = simpan_dan_validasi_cookies(payload, PR_COOKIES_FILE)
        return pesan

    if cmd == "#status":
        with _state_lock:
            st = _runtime["status"]
            pd = _runtime["pendapatan_hari_ini"]
            rt = "Aktif" if _runtime["realtime_aktif"] else "Nonaktif"
            upd = _runtime["last_update"]
        return (
            f"Status: {st}\n"
            f"Pendapatan hari ini: {pd}\n"
            f"Realtime: {rt}\n"
            f"Update: {upd}"
        )

    if cmd in ("#jumlah tugas selesai", "#selesai"):
        with _state_lock:
            selesai = _runtime["tugas_selesai_sesi"]
            pd = _runtime["pendapatan_hari_ini"]
        return (
            f"Jumlah tugas selesai (sesi ini): {selesai}\n"
            f"Info hari ini: {pd}"
        )

    if cmd in ("#pantau realtime", "#realtime"):
        with _state_lock:
            _runtime["realtime_aktif"] = not _runtime["realtime_aktif"]
            aktif = _runtime["realtime_aktif"]
            st = _runtime["status"]
            pd = _runtime["pendapatan_hari_ini"]
        status_rt = f"AKTIF (tiap {REALTIME_INTERVAL_DETIK}s)" if aktif else "NONAKTIF"
        return (
            f"Pantau realtime: {status_rt}\n"
            f"Status: {st}\n"
            f"Pendapatan hari ini: {pd}"
        )

    if cmd == "#slot":
        svc = cek_layanan_api(TARGET_SERVICE_ID)
        if not svc:
            return "Slot API: Tidak dapat mengambil data layanan."
        return (
            f"Layanan: {svc.get('name')} (id={svc.get('service_id')})\n"
            f"Available: {svc.get('available')} | Queued: {svc.get('queued')}\n"
            f"Delay: {svc.get('delay')}s"
        )

    if cmd == "#skip":
        with _state_lock:
            daftar = list(_runtime["skipped_targets"])
        if not daftar:
            return "Skip/Dibatasi: Belum ada target yang dilewati."
        cuplikan = "\n".join(f"- {u}" for u in daftar[-10:])
        return f"Skip/Dibatasi ({len(daftar)} target):\n{cuplikan}"

    if cmd in ("#bantuan", "#menu", "#help"):
        return (
            "Menu perintah:\n"
            "#status — status bot & pendapatan hari ini\n"
            "#jumlah tugas selesai — total tugas selesai sesi ini\n"
            "#pantau realtime — toggle pantau realtime\n"
            "#slot — cek slot & delay API layanan\n"
            "#skip — daftar target yang dilewati/dibatasi\n"
            "#setig <cookie/json> — update cookie IG\n"
            "#setpr <cookie/json> — update cookie PR.SOCIAL\n"
            "(Bisa juga kirim file .json/.txt dengan caption 'ig' atau 'pr')\n"
            "#bantuan — tampilkan menu ini"
        )

    return None


def loop_poller_telegram() -> None:
    """Pantau pesan masuk berawalan '#' atau file cookie dari CHAT_ID yang diizinkan."""
    global _last_update_id
    if not TELE_BOT_TOKEN or not TELE_CHAT_ID:
        return

    try:
        init_url = f"https://api.telegram.org/bot{TELE_BOT_TOKEN}/getUpdates?timeout=1"
        with request.urlopen(init_url, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            for upd in body.get("result", []):
                uid = int(upd.get("update_id", 0))
                if uid >= _last_update_id:
                    _last_update_id = uid + 1
    except Exception:
        pass

    while not _stop_poller.is_set():
        try:
            url = (
                f"https://api.telegram.org/bot{TELE_BOT_TOKEN}/getUpdates"
                f"?offset={_last_update_id}&timeout=10"
            )
            with request.urlopen(url, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                for upd in body.get("result", []):
                    uid = int(upd.get("update_id", 0))
                    if uid >= _last_update_id:
                        _last_update_id = uid + 1

                    msg = upd.get("message") or upd.get("edited_message") or {}
                    chat = msg.get("chat") or {}
                    chat_id_str = str(chat.get("id", "")).strip()
                    if chat_id_str != TELE_CHAT_ID:
                        continue

                    doc = msg.get("document")
                    if isinstance(doc, dict):
                        caption = (msg.get("caption") or "").lower()
                        fname = (doc.get("file_name") or "").lower()
                        tujuan = (
                            PR_COOKIES_FILE
                            if ("pr" in caption or "cookies_pr" in fname or fname.endswith("_pr.json"))
                            else IG_COOKIES_FILE
                        )
                        konten = unduh_dokumen_telegram(doc)
                        if konten is None:
                            kirim_pesan_langsung("Gagal mengunduh file cookie dari Telegram.")
                        else:
                            _, pesan = simpan_dan_validasi_cookies(konten, tujuan)
                            kirim_pesan_langsung(pesan)
                        continue

                    teks = (msg.get("text") or "").strip()
                    if teks.startswith("#"):
                        balasan = tangani_perintah_menu(teks)
                        if balasan:
                            kirim_pesan_langsung(balasan)
        except Exception:
            time.sleep(2)


def ambil_pendapatan_hari_ini(page) -> str:
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
        match = re.search(
            r"Hari\s+ini\s*[:\-]?\s*(\$[0-9]+(?:\.[0-9]+)?(?:\s*·\s*[0-9]+\s*tugas)?)",
            body_text,
            re.I,
        )
        if match:
            return re.sub(r"\s+", " ", match.group(1).strip())
    except Exception:
        pass
    return "Belum terdeteksi"


def jeda_acak(min_detik: float = 1.5, max_detik: float = 3.5) -> None:
    time.sleep(random.uniform(min_detik, max_detik))


def ada_peringatan_rate_limit_ig(ig_page) -> bool:
    """Deteksi apakah halaman/dialog IG menampilkan batas aksi sementara atau checkpoint."""
    try:
        teks_halaman = ig_page.locator("body").inner_text(timeout=2000)
    except Exception:
        teks_halaman = ""

    return bool(
        re.search(
            r"(limit\s+how\s+often|try\s+again\s+later|action\s+blocked|temporarily\s+blocked|"
            r"coba\s+lagi\s+nanti|kami\s+membatasi|dibatasi\s+sementara|choose\s+a\s+way\s+to\s+recover)",
            teks_halaman,
            re.I,
        )
    )


def muat_cookies_domain(path: Path, default_url: str) -> list[dict]:
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []

    cleaned = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        cookie = {
            "name": str(item["name"]),
            "value": str(item.get("value", "")),
            "url": default_url,
        }
        if item.get("domain"):
            cookie.pop("url", None)
            cookie["domain"] = str(item["domain"])
            cookie["path"] = str(item.get("path") or "/")
        if isinstance(item.get("expires"), (int, float)) and item["expires"] > 0:
            cookie["expires"] = float(item["expires"])
        elif isinstance(item.get("expirationDate"), (int, float)) and item["expirationDate"] > 0:
            cookie["expires"] = float(item["expirationDate"])
        if "httpOnly" in item:
            cookie["httpOnly"] = bool(item["httpOnly"])
        if "secure" in item:
            cookie["secure"] = bool(item["secure"])
        same_site = str(item.get("sameSite", "")).lower()
        if same_site in ("strict", "lax", "none"):
            cookie["sameSite"] = same_site.capitalize()
        cleaned.append(cookie)
    return cleaned


def terapkan_cookies_ke_context(context) -> None:
    pr_cookies = muat_cookies_domain(PR_COOKIES_FILE, TASKS_URL)
    if pr_cookies:
        context.add_cookies(pr_cookies)

    ig_cookies = muat_cookies_domain(IG_COOKIES_FILE, IG_URL)
    if ig_cookies:
        context.add_cookies(ig_cookies)


def normalisasi_url_ig(raw_url: str) -> str:
    teks = raw_url.strip()
    if not teks:
        return ""
    if not teks.startswith(("http://", "https://")):
        teks = "https://" + teks.lstrip("/")
    if not teks.endswith("/"):
        teks += "/"
    return teks


def ekstrak_url_ig_dari_teks(teks: str) -> str:
    match_post = re.search(
        r"(?:https?://)?(?:www\.)?instagram\.com/(?:p|reel|reels)/([A-Za-z0-9._-]+)/?",
        teks,
        re.I,
    )
    if match_post:
        segmen = match_post.group(1)
        jalur = "reel" if match_post.group(0).lower().find("/reel") != -1 else "p"
        return normalisasi_url_ig(f"https://www.instagram.com/{jalur}/{segmen}/")

    match_url = re.search(
        r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9._-]+)/?",
        teks,
        re.I,
    )
    if match_url:
        user = match_url.group(1)
        if user.lower() not in ("p", "reel", "reels", "explore", "accounts", "prsocial.app"):
            return normalisasi_url_ig(f"https://www.instagram.com/{user}/")

    match_handle = re.search(r"@([A-Za-z0-9._-]{2,})", teks)
    if match_handle:
        user = match_handle.group(1)
        if user.lower() not in ("yocheenk", "prsocial.app"):
            return normalisasi_url_ig(f"https://www.instagram.com/{user}/")

    return ""


def ambil_teks_panel_tugas(page) -> str:
    panel = page.locator("div").filter(
        has_text=re.compile(r"(Tugas sedang dikerjakan|Sedang dikerjakan)", re.I)
    )
    for idx in range(panel.count() - 1, -1, -1):
        try:
            teks = panel.nth(idx).inner_text(timeout=1500)
        except Exception:
            continue
        if 15 < len(teks) < 1500:
            return teks
    return ""


def deteksi_jenis_tugas_pr(page) -> str:
    """Kembalikan 'like', 'follow', atau 'unknown' berdasarkan instruksi tugas aktif."""
    teks = ambil_teks_panel_tugas(page)
    if teks:
        if re.search(r"(beri\s+suka|suka\s+di\s+instagram|\blike\b)", teks, re.I):
            return "like"
        if re.search(r"(ikuti|\bfollow\b)", teks, re.I):
            return "follow"
    return "unknown"


def ambil_url_target_ig(page) -> str:
    teks_panel = ambil_teks_panel_tugas(page)
    if teks_panel:
        url = ekstrak_url_ig_dari_teks(teks_panel)
        if url:
            return url

    anchors = page.locator("a[href*='instagram.com']")
    for i in range(anchors.count()):
        href = (anchors.nth(i).get_attribute("href") or "").strip()
        if "instagram.com/" in href:
            norm = normalisasi_url_ig(href)
            if "/prsocial.app/" not in norm.lower():
                return norm

    return ""


def follow_otomatis_ig(context, pr_page, target_url: str) -> tuple[bool, bool]:
    """Kembalikan (berhasil, kena_rate_limit)."""
    ig_page = context.new_page()
    try:
        print(f"[AUTO-FOLLOW] Membuka {target_url} ...")
        ig_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        jeda_acak(3.0, 5.0)

        if "accounts/login" in ig_page.url.lower():
            print("[WARN] Akun Instagram diarahkan ke halaman login.")
            return False, False

        if ada_peringatan_rate_limit_ig(ig_page):
            print("[WARN] Akun Instagram terkena batas aksi / checkpoint.")
            return False, True

        teks_halaman = ""
        try:
            teks_halaman = ig_page.locator("body").inner_text(timeout=2000)
        except Exception:
            pass

        if re.search(
            r"(Restricted profile|years old or over to see this profile|Sorry, this page isn't available|Halaman ini tidak tersedia)",
            teks_halaman,
            re.I,
        ):
            print("[WARN] Profil Instagram dibatasi (restricted/age-gated) atau tidak tersedia.")
            return False, False

        tombol_semua = ig_page.locator("button, [role='button']")

        for i in range(tombol_semua.count()):
            el = tombol_semua.nth(i)
            try:
                if not el.is_visible():
                    continue
                teks_bersih = re.sub(r"\s+", " ", (el.inner_text() or "").strip())
                aria_label = re.sub(r"\s+", " ", (el.get_attribute("aria-label") or "").strip())
                gabungan = f"{teks_bersih} {aria_label}".strip()
                if re.match(r"^(Following|Mengikuti|Requested|Diminta)(\b|\s|$)", gabungan, re.I):
                    print(f"[INFO] Akun sudah berstatus '{gabungan}'.")
                    jeda_acak(1.0, 2.0)
                    return True, False
            except Exception:
                continue

        for i in range(tombol_semua.count()):
            el = tombol_semua.nth(i)
            try:
                if not el.is_visible() or not el.is_enabled():
                    continue
                teks_bersih = re.sub(r"\s+", " ", (el.inner_text() or "").strip())
                aria_label = re.sub(r"\s+", " ", (el.get_attribute("aria-label") or "").strip())
                cocok_teks = bool(re.match(r"^(Follow|Follow Back|Ikuti|Ikuti Balik)(\b|\s|$)", teks_bersih, re.I))
                cocok_aria = bool(re.match(r"^(Follow|Follow Back|Ikuti|Ikuti Balik)(\b|\s|$)", aria_label, re.I))
                if cocok_teks or cocok_aria:
                    label_klik = teks_bersih or aria_label
                    jeda_acak(1.5, 3.0)
                    el.scroll_into_view_if_needed()
                    el.click()
                    print(f"[OK] Mengklik '{label_klik}' pada {target_url}.")
                    jeda_acak(3.0, 5.0)
                    if ada_peringatan_rate_limit_ig(ig_page):
                        print("[WARN] Muncul batas aksi / checkpoint setelah mengklik Follow.")
                        return False, True
                    return True, False
            except Exception:
                continue

        try:
            ig_page.screenshot(path=str(DEBUG_IG_SHOT))
        except Exception:
            pass

        print("[WARN] Tombol Follow/Ikuti tidak ditemukan atau perlu cek manual.")
        return False, False
    except Exception as e:
        print(f"[WARN] Gagal auto-follow otomatis: {e}")
        return False, False
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            pr_page.bring_to_front()


def like_otomatis_ig(context, pr_page, target_url: str) -> tuple[bool, bool]:
    """Kembalikan (berhasil, kena_rate_limit)."""
    ig_page = context.new_page()
    try:
        print(f"[AUTO-LIKE] Membuka {target_url} ...")
        ig_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        jeda_acak(3.0, 5.0)

        if "accounts/login" in ig_page.url.lower():
            print("[WARN] Akun Instagram diarahkan ke halaman login.")
            return False, False

        if ada_peringatan_rate_limit_ig(ig_page):
            print("[WARN] Akun Instagram terkena batas aksi / checkpoint.")
            return False, True

        teks_halaman = ""
        try:
            teks_halaman = ig_page.locator("body").inner_text(timeout=2000)
        except Exception:
            pass

        if re.search(
            r"(Sorry, this page isn't available|Halaman ini tidak tersedia|This account is private)",
            teks_halaman,
            re.I,
        ):
            print("[WARN] Postingan/akun Instagram tidak tersedia atau privat.")
            return False, False

        sudah_like = ig_page.locator(
            "svg[aria-label='Unlike'], svg[aria-label='Batalkan suka']"
        )
        for i in range(sudah_like.count()):
            svg_el = sudah_like.nth(i)
            try:
                if svg_el.is_visible():
                    print("[INFO] Postingan sudah berstatus Like.")
                    jeda_acak(1.0, 2.0)
                    return True, False
            except Exception:
                continue

        kandidat_like = ig_page.locator(
            "svg[aria-label='Like'], svg[aria-label='Suka']"
        )
        for i in range(kandidat_like.count()):
            svg_el = kandidat_like.nth(i)
            try:
                if not svg_el.is_visible():
                    continue
                btn_parent = svg_el.locator("xpath=ancestor::*[@role='button' or self::button][1]")
                target_klik = btn_parent if btn_parent.count() > 0 else svg_el
                jeda_acak(1.5, 3.0)
                target_klik.scroll_into_view_if_needed()
                target_klik.click()
                print(f"[OK] Mengklik Like pada {target_url}.")
                jeda_acak(3.0, 5.0)
                if ada_peringatan_rate_limit_ig(ig_page):
                    print("[WARN] Muncul batas aksi / checkpoint setelah mengklik Like.")
                    return False, True
                return True, False
            except Exception:
                continue

        try:
            ig_page.screenshot(path=str(DEBUG_IG_SHOT))
        except Exception:
            pass

        print("[WARN] Tombol Like tidak ditemukan.")
        return False, False
    except Exception as e:
        print(f"[WARN] Gagal auto-like otomatis: {e}")
        return False, False
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            pr_page.bring_to_front()


def klik_lanjutkan_jika_ada(page) -> bool:
    btn = page.get_by_role("button", name=re.compile(r"^\s*Lanjutkan\s*$", re.I))
    if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
        jeda_acak(1.0, 2.0)
        btn.first.click()
        print("[INFO] Mengklik tombol 'Lanjutkan' pada tugas aktif.")
        jeda_acak(1.5, 2.5)
        return True
    return False


def lewati_atau_batal_tugas(page, simpan_shot: bool = True) -> bool:
    klik_lanjutkan_jika_ada(page)

    pola = re.compile(
        r"(tugas\s*berikutnya|lewati|batalkan|batal|skip|cancel|tolak|abaikan)",
        re.I,
    )
    kandidat = page.locator("button, [role='button'], a")
    for i in range(kandidat.count()):
        try:
            el = kandidat.nth(i)
            if not el.is_visible() or not el.is_enabled():
                continue
            teks = re.sub(r"\s+", " ", (el.inner_text() or "").strip())
            aria = re.sub(r"\s+", " ", (el.get_attribute("aria-label") or "").strip())
            title = re.sub(r"\s+", " ", (el.get_attribute("title") or "").strip())
            gabungan = f"{teks} {aria} {title}".strip()
            if re.fullmatch(r"Lanjutkan", gabungan, re.I):
                continue
            if pola.search(gabungan):
                jeda_acak(1.0, 2.0)
                el.scroll_into_view_if_needed()
                el.click()
                print(f"[INFO] Mengklik '{teks or aria or title}' untuk melewati/membatalkan tugas.")
                jeda_acak(2.0, 3.5)
                return True
        except Exception:
            continue

    if simpan_shot:
        try:
            page.screenshot(path=str(DEBUG_PR_SHOT))
        except Exception:
            pass
    return False


def tunggu_dan_klik_berikutnya(page) -> bool:
    btn_next = page.get_by_role("button", name=re.compile(r"Tugas berikutnya", re.I))
    if btn_next.count() > 0 and btn_next.first.is_visible():
        jeda_acak(1.0, 2.5)
        btn_next.first.click()
        return True
    return False


def catat_skip_target(url: str) -> None:
    if not url:
        return
    with _state_lock:
        if url not in _runtime["skipped_targets"]:
            _runtime["skipped_targets"].append(url)


def jalankan() -> None:
    repeat_counts: dict[str, int] = {}
    skipped_targets: set[str] = set()
    rate_limit_hits = 0
    status_aktif = "Berjalan"
    pendapatan_terakhir = "Belum terdeteksi"

    print("[INIT] Memulai bot PR.SOCIAL...")
    _stop_poller.clear()
    poller_thread = threading.Thread(target=loop_poller_telegram, daemon=True)
    poller_thread.start()

    svc = cek_layanan_api(TARGET_SERVICE_ID)
    min_delay_periksa = 15
    if svc:
        min_delay_periksa = max(5, int(svc.get("delay", 15)))
        print(
            f"[API] {svc.get('name')} | available={svc.get('available')} | "
            f"queued={svc.get('queued')} | delay={min_delay_periksa}s"
        )
        if int(svc.get("available", 0)) <= 0:
            print("[SLOT PENUH] Tidak ada slot tugas tersedia di API saat ini.")
            kirim_status_dan_pendapatan("Berjalan", pendapatan_terakhir, paksa=True)
            _stop_poller.set()
            return
    else:
        print("[API] Data layanan tidak tersedia/token belum valid, tetap mencoba membuka halaman tugas...")

    print(f"[INFO] Mode tanpa popup (headless): {HEADLESS_NO_POPUP}")

    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=HEADLESS_NO_POPUP,
            )

            terapkan_cookies_ke_context(context)
            _cookies_updated.clear()

            page = context.pages[0] if context.pages else context.new_page()
            print(f"[INFO] Membuka {TASKS_URL} ...")
            page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
            jeda_acak(2.0, 3.5)

            pendapatan_terakhir = ambil_pendapatan_hari_ini(page)
            kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir, paksa=True)

            if "login" in page.url.lower():
                status_aktif = "Error"
                pendapatan_terakhir = ambil_pendapatan_hari_ini(page)
                kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir)
                if HEADLESS_NO_POPUP:
                    print("[WARN] Diarahkan ke halaman login pada mode headless. Perbarui cookies_pr.json.")
                    context.close()
                    return
                input("Selesaikan login manual jika perlu, lalu tekan Enter...")
                page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
                status_aktif = "Berjalan"
                pendapatan_terakhir = ambil_pendapatan_hari_ini(page)
                kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir)

            while True:
                try:
                    if _cookies_updated.is_set():
                        _cookies_updated.clear()
                        terapkan_cookies_ke_context(context)
                        print("[COOKIES] Cookie baru diterapkan dari Telegram, me-reload halaman...")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                            jeda_acak(2.0, 3.5)
                        except Exception as e:
                            print(f"[LOG WARN] Gagal reload setelah update cookie: {e}")
                        continue

                    if page.get_by_text(re.compile(r"Semua slot sudah terisi", re.I)).is_visible():
                        print("[SLOT PENUH] Semua slot sudah terisi.")
                        if tunggu_dan_klik_berikutnya(page):
                            print("[INFO] Mengklik 'Tugas berikutnya'...")
                            jeda_acak(1.5, 2.5)
                            continue

                    if page.get_by_text(re.compile(r"Sedang ditinjau", re.I)).is_visible():
                        print("[INFO] Tugas berstatus 'Sedang ditinjau', mencoba tugas berikutnya...")
                        if tunggu_dan_klik_berikutnya(page):
                            jeda_acak(2.0, 3.5)
                            continue

                    if page.get_by_text(re.compile(r"Sedang dikerjakan", re.I)).is_visible():
                        print("\n[DAPAT TUGAS] Status: Sedang dikerjakan.")
                        jenis_tugas = deteksi_jenis_tugas_pr(page)
                        target_url = ambil_url_target_ig(page)

                        if target_url:
                            print(f"Jenis: {jenis_tugas} | Target: {target_url}")

                            if target_url in skipped_targets:
                                print(f"[SKIP] {target_url} sudah ditandai gagal sebelumnya.")
                                if lewati_atau_batal_tugas(page, simpan_shot=False):
                                    continue
                                tidur = random.randint(STUCK_SLEEP_MIN, STUCK_SLEEP_MAX)
                                print(f"[WARN] Gagal lewati tugas berulang, tidur {tidur}s lalu reload...")
                                time.sleep(tidur)
                                page.reload(wait_until="domcontentloaded", timeout=30000)
                                jeda_acak(2.0, 4.0)
                                continue

                            repeat_counts[target_url] = repeat_counts.get(target_url, 0) + 1
                            if repeat_counts[target_url] > MAX_REPEAT_SAME_TARGET:
                                print(f"[WARN] Target {target_url} berulang {repeat_counts[target_url]}x. Melewati.")
                                skipped_targets.add(target_url)
                                catat_skip_target(target_url)
                                lewati_atau_batal_tugas(page, simpan_shot=True)
                                continue

                        klik_lanjutkan_jika_ada(page)

                        berhasil_aksi = False
                        kena_rate_limit = False
                        if target_url:
                            if jenis_tugas == "like":
                                if AUTO_LIKE_ENABLED:
                                    berhasil_aksi, kena_rate_limit = like_otomatis_ig(context, page, target_url)
                                else:
                                    print("[INFO] AUTO_LIKE_ENABLED nonaktif, melewati tugas like.")
                            else:
                                if AUTO_FOLLOW_ENABLED:
                                    berhasil_aksi, kena_rate_limit = follow_otomatis_ig(context, page, target_url)
                                else:
                                    print("[INFO] AUTO_FOLLOW_ENABLED nonaktif, melewati tugas follow.")

                        if kena_rate_limit:
                            rate_limit_hits += 1
                            lewati_atau_batal_tugas(page, simpan_shot=False)
                            if rate_limit_hits >= MAX_RATE_LIMIT_HITS:
                                status_aktif = "RateLimit"
                                kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir, paksa=True)
                                cooldown = random.randint(RATE_LIMIT_COOLDOWN_MIN, RATE_LIMIT_COOLDOWN_MAX)
                                print(
                                    f"[COOLDOWN] Terkena batas aksi {rate_limit_hits}x. "
                                    f"Istirahat {cooldown} detik agar akun IG aman..."
                                )
                                time.sleep(cooldown)
                                rate_limit_hits = 0
                                status_aktif = "Berjalan"
                                kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir, paksa=True)
                            continue

                        if not berhasil_aksi:
                            if target_url:
                                skipped_targets.add(target_url)
                                catat_skip_target(target_url)
                            if not lewati_atau_batal_tugas(page, simpan_shot=True):
                                tidur = random.randint(STUCK_SLEEP_MIN, STUCK_SLEEP_MAX)
                                print(
                                    f"[WARN] Tombol Lewati/Batal tidak ditemukan. "
                                    f"Tidur {tidur} detik lalu reload..."
                                )
                                time.sleep(tidur)
                                try:
                                    page.reload(wait_until="domcontentloaded", timeout=30000)
                                except Exception as e:
                                    print(f"[LOG WARN] Gagal reload: {e}")
                            continue

                        rate_limit_hits = 0
                        jeda_acak(4.0, 8.0)

                        btn_periksa = page.get_by_role("button", name=re.compile(r"^Periksa", re.I))
                        max_tunggu = max(30, min_delay_periksa + 15)
                        for _ in range(max_tunggu):
                            if btn_periksa.count() > 0:
                                teks_btn = btn_periksa.first.inner_text().strip()
                                if "dalam" not in teks_btn.lower() and not btn_periksa.first.is_disabled():
                                    btn_periksa.first.click()
                                    print("[OK] Tombol 'Periksa' diklik.")
                                    with _state_lock:
                                        _runtime["tugas_selesai_sesi"] += 1
                                    jeda_acak(2.5, 4.5)
                                    break
                            time.sleep(1)

                        jeda_acak(3.0, 6.0)
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru
                        kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir)
                        continue

                    btn_mulai = page.get_by_role("button", name=re.compile(r"Mulai\s*·\s*\$", re.I))
                    if btn_mulai.count() > 0 and btn_mulai.first.is_visible():
                        label_mulai = btn_mulai.first.inner_text().strip()
                        print(f"[INFO] Mengklik: {label_mulai}")
                        jeda_acak(1.5, 3.0)
                        btn_mulai.first.click()
                        jeda_acak(2.0, 3.5)

                        try:
                            teks_body = page.locator("body").inner_text(timeout=2000)
                            if re.search(
                                r"(slot\s*penuh|semua\s*slot|tidak\s*ada\s*tugas|no\s*tasks|limit)",
                                teks_body,
                                re.I,
                            ):
                                print("[SLOT PENUH] Terdeteksi notifikasi slot penuh/tugas habis di halaman PR.SOCIAL.")
                        except Exception as e:
                            print(f"[LOG WARN] Gagal membaca teks status setelah klik Mulai: {e}")
                        continue

                    # Jika mode realtime aktif, cek update status/pendapatan sesuai interval
                    with _state_lock:
                        rt_on = _runtime["realtime_aktif"]
                    if rt_on:
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru
                        kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir)

                    time.sleep(2.0)

                except KeyboardInterrupt:
                    print("\n[EXIT] Dihentikan oleh pengguna.")
                    kirim_status_dan_pendapatan("Dihentikan", pendapatan_terakhir, paksa=True)
                    break
                except PlaywrightTimeout as e:
                    print(f"[WARN] Timeout menunggu elemen: {e}")
                    time.sleep(2)
                except Exception as e:
                    print(f"[ERROR] Terjadi kesalahan di loop utama: {type(e).__name__}: {e}")
                    status_aktif = "Error"
                    kirim_status_dan_pendapatan(status_aktif, pendapatan_terakhir)
                    if HEADLESS_NO_POPUP:
                        print("[EXIT] Keluar dari loop karena mode headless aktif setelah error.")
                        break
                    pilihan = input("Tekan Enter untuk lanjut atau ketik 'q' untuk keluar: ").strip().lower()
                    if pilihan == "q":
                        break

            context.close()
    finally:
        _stop_poller.set()


if __name__ == "__main__":
    jalankan()
