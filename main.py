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
PAIR_ACCOUNTS_FILE = BASE_DIR / "akun_pair.json"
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
TELE_MIN_INTERVAL_DETIK = int(os.getenv("TELE_MIN_INTERVAL_DETIK", "0"))
REALTIME_INTERVAL_DETIK = int(os.getenv("REALTIME_INTERVAL_DETIK", "20"))

TASKS_URL = "https://pr.social/tasks?net=instagram"
IG_URL = "https://www.instagram.com/"
IG_SESSION_CHECK_URL = "https://www.instagram.com/accounts/edit/"

HEADLESS_NO_POPUP = os.getenv("HEADLESS_NO_POPUP", "false").strip().lower() in ("1", "true", "yes")
AUTO_FOLLOW_ENABLED = os.getenv("AUTO_FOLLOW_ENABLED", "true").strip().lower() in ("1", "true", "yes")
AUTO_LIKE_ENABLED = os.getenv("AUTO_LIKE_ENABLED", "true").strip().lower() in ("1", "true", "yes")
AUTO_COMMENT_ENABLED = os.getenv("AUTO_COMMENT_ENABLED", "true").strip().lower() in ("1", "true", "yes")

DAFTAR_KOMENTAR = [
    x.strip()
    for x in os.getenv("IG_COMMENTS", "Nice post!|Keren banget|Mantap 🔥|Great content!").split("|")
    if x.strip()
]

BATCH_ISTIRAHAT_TUGAS = int(os.getenv("BATCH_ISTIRAHAT_TUGAS", "15"))
DURASI_ISTIRAHAT_DETIK = int(os.getenv("DURASI_ISTIRAHAT_DETIK", "1800"))  # 30 menit

MAX_REPEAT_SAME_TARGET = int(os.getenv("MAX_REPEAT_SAME_TARGET", "2"))
STUCK_SLEEP_MIN = int(os.getenv("STUCK_SLEEP_MIN", "20"))
STUCK_SLEEP_MAX = int(os.getenv("STUCK_SLEEP_MAX", "40"))
RATE_LIMIT_COOLDOWN_MIN = int(os.getenv("RATE_LIMIT_COOLDOWN_MIN", "300"))
RATE_LIMIT_COOLDOWN_MAX = int(os.getenv("RATE_LIMIT_COOLDOWN_MAX", "600"))
MAX_RATE_LIMIT_HITS = int(os.getenv("MAX_RATE_LIMIT_HITS", "3"))

MAX_LOG_ENTRIES = 100
_log_entries: list[str] = []
_log_lock = threading.Lock()

_state_lock = threading.Lock()
_runtime = {
    "status": "Menunggu #start",
    "bot_aktif": False,
    "mode_akun": "single",  # "single" atau "multi"
    "akun_aktif": "slot1",
    "saldo": "Belum terdeteksi",
    "pendapatan_hari_ini": "Belum terdeteksi",
    "tugas_selesai_sesi": 0,
    "tugas_sejak_istirahat": {},
    "istirahat_sampai": {},
    "ig_invalid_sampai": {},
    "skipped_targets": [],
    "realtime_aktif": False,
    "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
}

_last_tele_hash = ""
_last_tele_ts = 0.0
_last_tele_msg_id: int | None = None
_tele_msg_lock = threading.Lock()
_last_update_id = 0
_stop_poller = threading.Event()
_cookies_updated = threading.Event()


def catat_log(pesan: str, cetak_konsol: bool = True) -> None:
    teks_bersih = re.sub(r"\s+", " ", (pesan or "").strip())
    if not teks_bersih:
        return
    waktu = datetime.now().strftime("%H:%M:%S")
    baris = f"[{waktu}] {teks_bersih}"
    with _log_lock:
        _log_entries.append(baris)
        if len(_log_entries) > MAX_LOG_ENTRIES:
            del _log_entries[:-MAX_LOG_ENTRIES]
    if cetak_konsol:
        print(baris)


def parse_raw_cookies(raw_teks: str, domain_default: str) -> tuple[bool, list[dict] | str]:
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
        return True, valid_items
    except json.JSONDecodeError:
        pairs = []
        for bagian in re.split(r"[;\n]+", teks):
            bagian = bagian.strip()
            if "=" not in bagian:
                continue
            k, v = bagian.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                pairs.append({"name": k, "value": v, "domain": domain_default, "path": "/"})
        if not pairs:
            return False, "Format bukan JSON valid dan bukan pasangan 'key=value'."
        return True, pairs


def muat_pair_akun() -> list[dict]:
    if PAIR_ACCOUNTS_FILE.exists():
        try:
            data = json.loads(PAIR_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [
                    x for x in data
                    if isinstance(x, dict)
                    and x.get("nama")
                    and isinstance(x.get("pr_cookies"), list)
                    and isinstance(x.get("ig_cookies"), list)
                ]
        except Exception as e:
            catat_log(f"[PAIR WARN] Gagal membaca {PAIR_ACCOUNTS_FILE.name}: {e}")

    pr_c = []
    ig_c = []
    if PR_COOKIES_FILE.exists():
        try:
            pr_c = json.loads(PR_COOKIES_FILE.read_text(encoding="utf-8"))
        except Exception:
            pr_c = []
    if IG_COOKIES_FILE.exists():
        try:
            ig_c = json.loads(IG_COOKIES_FILE.read_text(encoding="utf-8"))
        except Exception:
            ig_c = []
    if pr_c or ig_c:
        return [{"nama": "slot1", "pr_cookies": pr_c, "ig_cookies": ig_c}]
    return []


def simpan_pair_akun(daftar: list[dict]) -> None:
    PAIR_ACCOUNTS_FILE.write_text(json.dumps(daftar, indent=2), encoding="utf-8")


def terapkan_slot_ke_file_cookie(nama_slot: str | None = None) -> str:
    daftar = muat_pair_akun()
    if not daftar:
        with _state_lock:
            return _runtime["akun_aktif"]

    with _state_lock:
        target = nama_slot or _runtime["akun_aktif"]

    dipilih = None
    for item in daftar:
        if item["nama"].lower() == target.lower():
            dipilih = item
            break
    if dipilih is None:
        dipilih = daftar[0]

    PR_COOKIES_FILE.write_text(json.dumps(dipilih["pr_cookies"], indent=2), encoding="utf-8")
    IG_COOKIES_FILE.write_text(json.dumps(dipilih["ig_cookies"], indent=2), encoding="utf-8")
    with _state_lock:
        _runtime["akun_aktif"] = dipilih["nama"]
        _runtime["tugas_sejak_istirahat"].setdefault(dipilih["nama"], 0)
    _cookies_updated.set()
    return dipilih["nama"]


def update_cookie_slot(nama_slot: str, jenis: str, raw_teks: str) -> tuple[bool, str]:
    """Update cookie 'pr' atau 'ig' untuk slot tertentu satu per satu."""
    nama = (nama_slot or "").strip() or "slot_baru"
    domain_def = ".pr.social" if jenis == "pr" else ".instagram.com"
    ok, hasil = parse_raw_cookies(raw_teks, domain_def)
    if not ok:
        return False, f"Cookie {jenis.upper()} tidak valid: {hasil}"

    assert isinstance(hasil, list)
    daftar = muat_pair_akun()
    target = None
    for item in daftar:
        if item["nama"].lower() == nama.lower():
            target = item
            break

    if target is None:
        target = {"nama": nama, "pr_cookies": [], "ig_cookies": []}
        daftar.append(target)

    if jenis == "pr":
        target["pr_cookies"] = hasil
    else:
        target["ig_cookies"] = hasil
        with _state_lock:
            _runtime["ig_invalid_sampai"].pop(target["nama"], None)

    simpan_pair_akun(daftar)
    with _state_lock:
        _runtime["tugas_sejak_istirahat"].setdefault(target["nama"], 0)
        aktif_kini = _runtime["akun_aktif"]

    if aktif_kini.lower() == target["nama"].lower():
        terapkan_slot_ke_file_cookie(target["nama"])

    pr_len = len(target["pr_cookies"])
    ig_len = len(target["ig_cookies"])
    status_lengkap = "LENGKAP" if (pr_len > 0 and ig_len > 0) else "Belum lengkap (tunggu pasangannya)"
    msg = (
        f"Slot '{target['nama']}' — {jenis.upper()} tersimpan ({len(hasil)} cookie). "
        f"[PR:{pr_len} | IG:{ig_len}] {status_lengkap}"
    )
    catat_log(f"[COOKIE] {msg}")
    return True, msg


def simpan_dan_validasi_cookies(raw_teks: str, tujuan_file: Path) -> tuple[bool, str]:
    domain_def = ".instagram.com" if tujuan_file == IG_COOKIES_FILE else ".pr.social"
    ok, hasil = parse_raw_cookies(raw_teks, domain_def)
    if not ok:
        return False, str(hasil)

    assert isinstance(hasil, list)
    tujuan_file.write_text(json.dumps(hasil, indent=2), encoding="utf-8")

    with _state_lock:
        slot_aktif = _runtime["akun_aktif"]
        if tujuan_file == IG_COOKIES_FILE:
            _runtime["ig_invalid_sampai"].pop(slot_aktif, None)

    daftar = muat_pair_akun()
    for item in daftar:
        if item["nama"] == slot_aktif:
            if tujuan_file == PR_COOKIES_FILE:
                item["pr_cookies"] = hasil
            else:
                item["ig_cookies"] = hasil
            simpan_pair_akun(daftar)
            break

    _cookies_updated.set()
    msg = f"Berhasil menyimpan {len(hasil)} cookie ke {tujuan_file.name}."
    catat_log(f"[COOKIE] {msg}")
    return True, msg


def tambah_atau_update_pair_akun(nama_slot: str, raw_pr: str, raw_ig: str) -> tuple[bool, str]:
    nama = (nama_slot or "").strip() or "slot_baru"
    ok_pr, res_pr = parse_raw_cookies(raw_pr, ".pr.social")
    if not ok_pr:
        return False, f"Cookie PR.SOCIAL tidak valid: {res_pr}"
    ok_ig, res_ig = parse_raw_cookies(raw_ig, ".instagram.com")
    if not ok_ig:
        return False, f"Cookie IG tidak valid: {res_ig}"

    assert isinstance(res_pr, list) and isinstance(res_ig, list)
    daftar = muat_pair_akun()
    diperbarui = False
    for item in daftar:
        if item["nama"].lower() == nama.lower():
            item["nama"] = nama
            item["pr_cookies"] = res_pr
            item["ig_cookies"] = res_ig
            diperbarui = True
            break
    if not diperbarui:
        daftar.append({"nama": nama, "pr_cookies": res_pr, "ig_cookies": res_ig})

    simpan_pair_akun(daftar)
    with _state_lock:
        _runtime["tugas_sejak_istirahat"].setdefault(nama, 0)
        _runtime["ig_invalid_sampai"].pop(nama, None)
        if len(daftar) == 1:
            _runtime["akun_aktif"] = nama
        aktif_kini = _runtime["akun_aktif"]

    if aktif_kini.lower() == nama.lower():
        terapkan_slot_ke_file_cookie(nama)

    aksi = "diperbarui" if diperbarui else "ditambahkan"
    msg = f"Slot '{nama}' berhasil {aksi} ({len(res_pr)} cookie PR + {len(res_ig)} cookie IG)."
    catat_log(f"[PAIR] {msg}")
    return True, msg


def simpan_state_harian(tanggal: str, status: str, saldo: str, pendapatan_hari_ini: str, tugas_selesai: int) -> None:
    try:
        STATE_FILE.write_text(
            json.dumps(
                {
                    "tanggal": tanggal,
                    "status": status,
                    "saldo": saldo,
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


def hapus_pesan_telegram(message_id: int) -> None:
    if not TELE_BOT_TOKEN or not TELE_CHAT_ID or not message_id:
        return
    url = f"https://api.telegram.org/bot{TELE_BOT_TOKEN}/deleteMessage"
    data = {
        "chat_id": TELE_CHAT_ID,
        "message_id": str(message_id),
    }
    encoded = parse.urlencode(data).encode("utf-8")
    req = request.Request(url, data=encoded, method="POST")
    try:
        with request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception:
        pass


def kirim_pesan_langsung(teks: str, ganti_pesan_status: bool = False) -> int | None:
    global _last_tele_msg_id
    if not TELE_BOT_TOKEN or not TELE_CHAT_ID:
        return None

    if ganti_pesan_status:
        with _tele_msg_lock:
            old_id = _last_tele_msg_id
            _last_tele_msg_id = None
        if old_id is not None:
            hapus_pesan_telegram(old_id)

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
            if body.get("ok"):
                msg_id = (body.get("result") or {}).get("message_id")
                if ganti_pesan_status and isinstance(msg_id, int):
                    with _tele_msg_lock:
                        _last_tele_msg_id = msg_id
                return msg_id if isinstance(msg_id, int) else None
    except Exception as e:
        catat_log(f"[TELE ERROR] {e}")
    return None


def kirim_status_dan_pendapatan(
    status: str,
    pendapatan_hari_ini: str,
    saldo: str | None = None,
    paksa: bool = False,
) -> None:
    """Hapus pesan status lama di Telegram, lalu kirim pesan status terbaru."""
    global _last_tele_hash, _last_tele_ts

    tanggal_ini = datetime.now().strftime("%Y-%m-%d")
    pendapatan_bersih = (pendapatan_hari_ini or "Belum terdeteksi").strip()

    with _state_lock:
        _runtime["status"] = status
        _runtime["pendapatan_hari_ini"] = pendapatan_bersih
        if saldo is not None:
            _runtime["saldo"] = (saldo or "Belum terdeteksi").strip()
        saldo_bersih = _runtime["saldo"]
        _runtime["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tugas_selesai = _runtime["tugas_selesai_sesi"]
        realtime_on = _runtime["realtime_aktif"]
        akun_aktif = _runtime["akun_aktif"]
        mode = _runtime["mode_akun"].upper()

    simpan_state_harian(tanggal_ini, status, saldo_bersih, pendapatan_bersih, tugas_selesai)

    if not TELE_BOT_TOKEN or not TELE_CHAT_ID:
        return

    sekarang = time.time()
    signature = f"{tanggal_ini}|{status}|{saldo_bersih}|{pendapatan_bersih}|{akun_aktif}|{mode}"
    berubah = signature != _last_tele_hash

    interval_aktif = REALTIME_INTERVAL_DETIK if realtime_on else TELE_MIN_INTERVAL_DETIK
    lewat_interval = (interval_aktif > 0) and ((sekarang - _last_tele_ts) >= interval_aktif)

    if not (paksa or berubah or lewat_interval):
        return

    teks = (
        f"Status: {status}\n"
        f"Akun Aktif: {akun_aktif} ({mode})\n"
        f"Saldo: {saldo_bersih}\n"
        f"Pendapatan hari ini: {pendapatan_bersih}"
    )
    msg_id = kirim_pesan_langsung(teks, ganti_pesan_status=True)
    if msg_id is not None:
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
            catat_log(f"[API WARN] Error dari API: {payload.get('error')}")
            return None
        for svc in payload.get("services", []):
            if svc.get("service_id") == service_id:
                return svc
    except Exception as e:
        catat_log(f"[API WARN] Gagal membaca /services: {e}")
    return None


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
        catat_log(f"[TELE DOC ERROR] {e}")
        return None


def tangani_perintah_menu(teks_pesan: str) -> str | None:
    raw_teks = (teks_pesan or "").strip()
    cmd = raw_teks.lower()
    if not cmd.startswith("#"):
        return None

    if cmd in ("#start", "#lanjut", "#resume"):
        with _state_lock:
            _runtime["bot_aktif"] = True
            _runtime["status"] = "Berjalan"
            _runtime["ig_invalid_sampai"].clear()
            _runtime["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _cookies_updated.set()
        catat_log("[TELE] Perintah #start/#lanjut diterima.")
        return "Bot diaktifkan (#start/#lanjut). Eksekusi tugas akan dimulai."

    if cmd in ("#stop", "#pause"):
        with _state_lock:
            _runtime["bot_aktif"] = False
            _runtime["status"] = "Dihentikan"
            _runtime["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        catat_log("[TELE] Perintah #stop diterima.")
        return "Eksekusi bot dihentikan (#stop). Sesi tmux & kontrol Telegram tetap aktif."

    if cmd.startswith("#mode "):
        pilihan = cmd[5:].strip()
        if pilihan in ("single", "multi"):
            with _state_lock:
                _runtime["mode_akun"] = pilihan
            catat_log(f"[TELE] Mode akun diubah ke {pilihan.upper()}.")
            return f"Mode akun diubah ke: {pilihan.upper()}"
        return "Gunakan: #mode single atau #mode multi"

    if cmd in ("#listakun", "#listig", "#akun"):
        daftar = muat_pair_akun()
        with _state_lock:
            aktif = _runtime["akun_aktif"]
            mode = _runtime["mode_akun"]
            counter = dict(_runtime["tugas_sejak_istirahat"])
            rest_map = dict(_runtime["istirahat_sampai"])
            inv_map = dict(_runtime["ig_invalid_sampai"])
        if not daftar:
            return f"Mode: {mode.upper()} | Slot aktif: {aktif}\nBelum ada pasangan akun (PR + IG) tersimpan."
        sekarang = time.time()
        baris = []
        for idx, item in enumerate(daftar, start=1):
            nama = item["nama"]
            tanda = " (AKTIF)" if nama == aktif else ""
            cnt = counter.get(nama, 0)
            sisa_rest = max(0, int(rest_map.get(nama, 0) - sekarang))
            sisa_inv = max(0, int(inv_map.get(nama, 0) - sekarang))
            info_extra = ""
            if sisa_inv > 0:
                info_extra += f" | IG Invalid ({sisa_inv // 60}m {sisa_inv % 60}s)"
            if sisa_rest > 0:
                info_extra += f" | Istirahat {sisa_rest // 60}m {sisa_rest % 60}s"
            baris.append(
                f"{idx}. {nama}{tanda} (PR:{len(item['pr_cookies'])} | IG:{len(item['ig_cookies'])}) "
                f"— {cnt}/{BATCH_ISTIRAHAT_TUGAS} tugas{info_extra}"
            )
        return f"Mode: {mode.upper()}\n" + "\n".join(baris)

    if cmd.startswith("#setprslot "):
        bagian = raw_teks[11:].strip().split(" ", 1)
        if len(bagian) < 2:
            return "Format: #setprslot <nama_slot> <cookie_pr>"
        _, pesan = update_cookie_slot(bagian[0], "pr", bagian[1])
        return pesan

    if cmd.startswith("#setigslot "):
        bagian = raw_teks[11:].strip().split(" ", 1)
        if len(bagian) < 2:
            return "Format: #setigslot <nama_slot> <cookie_ig>"
        _, pesan = update_cookie_slot(bagian[0], "ig", bagian[1])
        return pesan

    if cmd.startswith("#tambahakun "):
        payload = raw_teks[12:].strip()
        if "|" not in payload or "||" not in payload:
            return "Format: #tambahakun <nama_slot> | <cookie_pr> || <cookie_ig>"
        nama_slot, sisa = payload.split("|", 1)
        raw_pr, raw_ig = sisa.split("||", 1)
        _, pesan = tambah_atau_update_pair_akun(nama_slot, raw_pr, raw_ig)
        return pesan

    if cmd.startswith("#hapusakun ") or cmd.startswith("#hapusig "):
        target_nama = raw_teks.split(" ", 1)[1].strip()
        if not target_nama:
            return "Format: #hapusakun <nama_slot>"
        daftar = muat_pair_akun()
        baru = [x for x in daftar if x["nama"].lower() != target_nama.lower()]
        if len(baru) == len(daftar):
            return f"Slot '{target_nama}' tidak ditemukan."
        simpan_pair_akun(baru)
        with _state_lock:
            _runtime["tugas_sejak_istirahat"].pop(target_nama, None)
            _runtime["istirahat_sampai"].pop(target_nama, None)
            _runtime["ig_invalid_sampai"].pop(target_nama, None)
            if _runtime["akun_aktif"].lower() == target_nama.lower():
                _runtime["akun_aktif"] = baru[0]["nama"] if baru else "slot1"
        if baru:
            terapkan_slot_ke_file_cookie(baru[0]["nama"])
        catat_log(f"[PAIR] Slot '{target_nama}' dihapus.")
        return f"Slot '{target_nama}' berhasil dihapus."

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
            aktif_run = "Ya" if _runtime["bot_aktif"] else "Tidak"
            mode = _runtime["mode_akun"].upper()
            akun = _runtime["akun_aktif"]
            sld = _runtime["saldo"]
            pd = _runtime["pendapatan_hari_ini"]
            rt = "Aktif" if _runtime["realtime_aktif"] else "Nonaktif"
            upd = _runtime["last_update"]
        return (
            f"Status: {st} (Eksekusi: {aktif_run})\n"
            f"Akun Aktif: {akun} ({mode})\n"
            f"Saldo: {sld}\n"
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
            sld = _runtime["saldo"]
            pd = _runtime["pendapatan_hari_ini"]
        status_rt = f"AKTIF (tiap {REALTIME_INTERVAL_DETIK}s)" if aktif else "NONAKTIF"
        return (
            f"Pantau realtime: {status_rt}\n"
            f"Status: {st}\n"
            f"Saldo: {sld}\n"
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

    if cmd == "#log" or cmd.startswith("#log "):
        jumlah = 15
        if cmd.startswith("#log "):
            bagian = cmd[5:].strip()
            if bagian.isdigit():
                jumlah = max(1, min(50, int(bagian)))
        with _log_lock:
            cuplikan = list(_log_entries[-jumlah:])
            total_log = len(_log_entries)
        if not cuplikan:
            return "Log: Belum ada catatan aktivitas."
        return f"Log terbaru ({len(cuplikan)}/{total_log}):\n" + "\n".join(cuplikan)

    if cmd == "#clearlog":
        with _log_lock:
            _log_entries.clear()
        return "Riwayat log berhasil dibersihkan."

    if cmd in ("#bantuan", "#menu", "#help"):
        return (
            "Menu perintah:\n"
            "#start / #lanjut — mulai atau lanjutkan bot\n"
            "#stop — hentikan eksekusi bot (tmux tetap jalan)\n"
            "#mode single | #mode multi — pilih mode akun\n"
            "#listakun — lihat daftar & status slot PR+IG\n"
            "#setprslot <slot> <cookie> — set cookie PR slot\n"
            "#setigslot <slot> <cookie> — set cookie IG slot\n"
            "#hapusakun <slot> — hapus slot\n"
            "#setpr <cookie> / #setig <cookie> — update cookie slot aktif\n"
            "#status — status bot, saldo & pendapatan hari ini\n"
            "#jumlah tugas selesai — total tugas selesai sesi ini\n"
            "#pantau realtime — toggle pantau realtime\n"
            "#slot — cek slot & delay API layanan\n"
            "#skip — daftar target yang dilewati/dibatasi\n"
            "#log [jumlah] — lihat log aktivitas terbaru\n"
            "#clearlog — hapus riwayat log\n"
            "#bantuan — tampilkan menu ini"
        )

    return None


def loop_poller_telegram() -> None:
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
                        caption = (msg.get("caption") or "").strip()
                        parts = caption.split()
                        fname = (doc.get("file_name") or "").lower()

                        jenis = (
                            "pr"
                            if ("pr" in caption.lower() or "cookies_pr" in fname or fname.endswith("_pr.json"))
                            else "ig"
                        )
                        nama_slot = None
                        if len(parts) >= 2 and parts[0].lower() in ("pr", "ig"):
                            jenis = parts[0].lower()
                            nama_slot = parts[1].strip()

                        konten = unduh_dokumen_telegram(doc)
                        if konten is None:
                            kirim_pesan_langsung("Gagal mengunduh file cookie dari Telegram.")
                        elif nama_slot:
                            _, pesan = update_cookie_slot(nama_slot, jenis, konten)
                            kirim_pesan_langsung(pesan, ganti_pesan_status=True)
                        else:
                            tujuan = PR_COOKIES_FILE if jenis == "pr" else IG_COOKIES_FILE
                            _, pesan = simpan_dan_validasi_cookies(konten, tujuan)
                            kirim_pesan_langsung(pesan, ganti_pesan_status=True)
                        continue

                    teks = (msg.get("text") or "").strip()
                    if teks.startswith("#"):
                        balasan = tangani_perintah_menu(teks)
                        if balasan:
                            cmd_low = teks.strip().lower()
                            ganti_status = not (
                                cmd_low == "#log"
                                or cmd_low.startswith("#log ")
                                or cmd_low == "#clearlog"
                            )
                            kirim_pesan_langsung(balasan, ganti_pesan_status=ganti_status)
        except Exception:
            time.sleep(2)


def ambil_saldo(page) -> str:
    """Ambil nominal saldo akun PR.SOCIAL (mis. $1.2345)."""
    try:
        body_text = page.locator("body").inner_text(timeout=2000)
        match = re.search(
            r"(?:Saldo|Balance)\s*[:\-]?\s*(\$[0-9]+(?:\.[0-9]+)?)",
            body_text,
            re.I,
        )
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return "Belum terdeteksi"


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


def periksa_sesi_ig_aktif(context, pr_page) -> tuple[bool, str]:
    """Pastikan cookie IG benar-benar login dan tidak redirect ke login/checkpoint."""
    ig_page = context.new_page()
    try:
        ig_page.goto(IG_SESSION_CHECK_URL, wait_until="domcontentloaded", timeout=25000)
        jeda_acak(2.0, 3.5)

        url_kini = (ig_page.url or "").lower()
        try:
            teks_body = ig_page.locator("body").inner_text(timeout=2000)
        except Exception:
            teks_body = ""

        if "accounts/login" in url_kini or re.search(
            r"(log\s+in\s+to\s+instagram|masuk\s+ke\s+instagram|sign\s+up\s+to\s+see\s+photos|buat\s+akun)",
            teks_body,
            re.I,
        ):
            return False, "Cookie IG tidak valid / belum login (redirect ke login)."

        if ada_peringatan_rate_limit_ig(ig_page) or "challenge" in url_kini:
            return False, "Akun IG terkena checkpoint / batas sesi."

        return True, "Sesi IG aktif."
    except Exception as e:
        return False, f"Gagal memverifikasi sesi IG: {e}"
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            try:
                pr_page.bring_to_front()
            except Exception:
                pass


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
    teks = ambil_teks_panel_tugas(page)
    if teks:
        if re.search(r"(komentar|beri\s+komentar|tulis\s+komentar|\bcomment\b)", teks, re.I):
            return "comment"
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


def follow_otomatis_ig(context, pr_page, target_url: str) -> tuple[bool, bool, bool]:
    ig_page = context.new_page()
    try:
        catat_log(f"[AUTO-FOLLOW] Membuka {target_url} ...")
        ig_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        jeda_acak(3.0, 5.0)

        if "accounts/login" in ig_page.url.lower():
            return False, False, True
        if ada_peringatan_rate_limit_ig(ig_page):
            return False, True, False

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
                    jeda_acak(1.0, 2.0)
                    return True, False, False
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
                    catat_log(f"[OK] Mengklik '{label_klik}' pada {target_url}.")
                    jeda_acak(3.0, 5.0)
                    if "accounts/login" in ig_page.url.lower():
                        return False, False, True
                    if ada_peringatan_rate_limit_ig(ig_page):
                        return False, True, False
                    return True, False, False
            except Exception:
                continue

        try:
            ig_page.screenshot(path=str(DEBUG_IG_SHOT))
        except Exception:
            pass
        return False, False, False
    except Exception as e:
        catat_log(f"[WARN] Gagal auto-follow: {e}")
        return False, False, False
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            try:
                pr_page.bring_to_front()
            except Exception:
                pass


def like_otomatis_ig(context, pr_page, target_url: str) -> tuple[bool, bool, bool]:
    ig_page = context.new_page()
    try:
        catat_log(f"[AUTO-LIKE] Membuka {target_url} ...")
        ig_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        jeda_acak(3.0, 5.0)

        if "accounts/login" in ig_page.url.lower():
            return False, False, True
        if ada_peringatan_rate_limit_ig(ig_page):
            return False, True, False

        sudah_like = ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='Batalkan suka']")
        for i in range(sudah_like.count()):
            svg_el = sudah_like.nth(i)
            try:
                if svg_el.is_visible():
                    jeda_acak(1.0, 2.0)
                    return True, False, False
            except Exception:
                continue

        kandidat_like = ig_page.locator("svg[aria-label='Like'], svg[aria-label='Suka']")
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
                catat_log(f"[OK] Mengklik Like pada {target_url}.")
                jeda_acak(3.0, 5.0)
                if "accounts/login" in ig_page.url.lower():
                    return False, False, True
                if ada_peringatan_rate_limit_ig(ig_page):
                    return False, True, False
                return True, False, False
            except Exception:
                continue

        try:
            ig_page.screenshot(path=str(DEBUG_IG_SHOT))
        except Exception:
            pass
        return False, False, False
    except Exception as e:
        catat_log(f"[WARN] Gagal auto-like: {e}")
        return False, False, False
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            try:
                pr_page.bring_to_front()
            except Exception:
                pass


def comment_otomatis_ig(context, pr_page, target_url: str) -> tuple[bool, bool, bool]:
    ig_page = context.new_page()
    try:
        catat_log(f"[AUTO-COMMENT] Membuka {target_url} ...")
        ig_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        jeda_acak(3.0, 5.0)

        if "accounts/login" in ig_page.url.lower():
            return False, False, True
        if ada_peringatan_rate_limit_ig(ig_page):
            return False, True, False

        komentar_teks = random.choice(DAFTAR_KOMENTAR) if DAFTAR_KOMENTAR else "Nice post!"

        btn_comment = ig_page.locator("svg[aria-label='Comment'], svg[aria-label='Komentar']")
        for i in range(btn_comment.count()):
            el = btn_comment.nth(i)
            try:
                if el.is_visible():
                    parent = el.locator("xpath=ancestor::*[@role='button' or self::button][1]")
                    (parent if parent.count() > 0 else el).click()
                    jeda_acak(1.0, 2.0)
                    break
            except Exception:
                continue

        kolom_input = ig_page.locator(
            "textarea[aria-label*='comment' i], textarea[aria-label*='komentar' i], "
            "textarea[placeholder*='comment' i], textarea[placeholder*='komentar' i]"
        )
        ditemukan = False
        for i in range(kolom_input.count()):
            inp = kolom_input.nth(i)
            try:
                if inp.is_visible() and inp.is_enabled():
                    inp.scroll_into_view_if_needed()
                    inp.click()
                    jeda_acak(0.8, 1.5)
                    inp.fill(komentar_teks)
                    ditemukan = True
                    break
            except Exception:
                continue

        if not ditemukan:
            try:
                ig_page.screenshot(path=str(DEBUG_IG_SHOT))
            except Exception:
                pass
            return False, False, False

        jeda_acak(1.0, 2.0)
        tombol_kirim = ig_page.locator("button, [role='button']").filter(
            has_text=re.compile(r"^\s*(Post|Kirim|Posting)\s*$", re.I)
        )
        for i in range(tombol_kirim.count()):
            btn = tombol_kirim.nth(i)
            try:
                if btn.is_visible() and btn.is_enabled():
                    btn.click()
                    catat_log(f"[OK] Mengirim komentar '{komentar_teks}' pada {target_url}.")
                    jeda_acak(3.0, 5.0)
                    if "accounts/login" in ig_page.url.lower():
                        return False, False, True
                    if ada_peringatan_rate_limit_ig(ig_page):
                        return False, True, False
                    return True, False, False
            except Exception:
                continue

        kolom_input.first.press("Enter")
        jeda_acak(3.0, 5.0)
        if "accounts/login" in ig_page.url.lower():
            return False, False, True
        if ada_peringatan_rate_limit_ig(ig_page):
            return False, True, False
        catat_log(f"[OK] Mengirim komentar via Enter pada {target_url}.")
        return True, False, False
    except Exception as e:
        catat_log(f"[WARN] Gagal auto-comment: {e}")
        return False, False, False
    finally:
        try:
            ig_page.close()
        except Exception:
            pass
        if not HEADLESS_NO_POPUP:
            try:
                pr_page.bring_to_front()
            except Exception:
                pass


def klik_lanjutkan_jika_ada(page) -> bool:
    btn = page.get_by_role("button", name=re.compile(r"^\s*Lanjutkan\s*$", re.I))
    if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
        jeda_acak(1.0, 2.0)
        btn.first.click()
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
    catat_log(f"[SKIP] Target dilewati: {url}")


def pilih_slot_tersedia() -> str:
    daftar = muat_pair_akun()
    sekarang = time.time()

    with _state_lock:
        mode = _runtime["mode_akun"]
        aktif = _runtime["akun_aktif"]
        rest_map = dict(_runtime["istirahat_sampai"])
        inv_map = dict(_runtime["ig_invalid_sampai"])

    if not daftar:
        return aktif

    tersedia = [
        x["nama"]
        for x in daftar
        if rest_map.get(x["nama"], 0) <= sekarang and inv_map.get(x["nama"], 0) <= sekarang
    ]
    if tersedia:
        if mode == "single":
            return aktif if aktif in tersedia else tersedia[0]
        if aktif in tersedia:
            return aktif
        return tersedia[0]

    terdekat = min(
        daftar,
        key=lambda x: max(rest_map.get(x["nama"], 0), inv_map.get(x["nama"], 0)),
    )["nama"]
    sisa = max(1, int(max(rest_map.get(terdekat, sekarang), inv_map.get(terdekat, sekarang)) - sekarang))
    catat_log(f"[TUNGGU SLOT] Semua slot sedang jeda/invalid. Menunggu {sisa} detik...")
    time.sleep(min(sisa, 15))
    return terdekat


def tangani_sesi_ig_invalid(
    slot_nama: str,
    alasan: str,
    pendapatan_terakhir: str,
    saldo_terakhir: str,
) -> None:
    catat_log(f"[SESI IG INVALID] ({slot_nama}) {alasan}")
    with _state_lock:
        mode = _runtime["mode_akun"]
        _runtime["ig_invalid_sampai"][slot_nama] = time.time() + 900
        if mode != "multi":
            _runtime["bot_aktif"] = False
    kirim_status_dan_pendapatan(
        f"IG Invalid ({slot_nama})",
        pendapatan_terakhir,
        saldo=saldo_terakhir,
        paksa=True,
    )


def jalankan() -> None:
    repeat_counts: dict[str, int] = {}
    skipped_targets: set[str] = set()
    rate_limit_hits = 0
    saldo_terakhir = "Belum terdeteksi"
    pendapatan_terakhir = "Belum terdeteksi"

    catat_log("[INIT] Bot PR.SOCIAL siap (STANDBY). Menunggu perintah #start dari Telegram...")
    _stop_poller.clear()
    poller_thread = threading.Thread(target=loop_poller_telegram, daemon=True)
    poller_thread.start()

    terapkan_slot_ke_file_cookie()

    svc = cek_layanan_api(TARGET_SERVICE_ID)
    min_delay_periksa = 15
    if svc:
        min_delay_periksa = max(5, int(svc.get("delay", 15)))
        catat_log(
            f"[API] {svc.get('name')} | available={svc.get('available')} | "
            f"queued={svc.get('queued')} | delay={min_delay_periksa}s"
        )

    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=HEADLESS_NO_POPUP,
            )

            terapkan_cookies_ke_context(context)
            _cookies_updated.clear()

            page = context.pages[0] if context.pages else context.new_page()
            catat_log(f"[INFO] Membuka {TASKS_URL} untuk membaca saldo & status awal...")
            page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
            jeda_acak(2.0, 3.5)

            saldo_terakhir = ambil_saldo(page)
            pendapatan_terakhir = ambil_pendapatan_hari_ini(page)
            kirim_status_dan_pendapatan(
                "Menunggu #start",
                pendapatan_terakhir,
                saldo=saldo_terakhir,
                paksa=True,
            )
            catat_log(f"[STANDBY] Saldo: {saldo_terakhir} | Pendapatan: {pendapatan_terakhir}")
            catat_log("[STANDBY] Kirim #start di Telegram untuk mulai menjalankan tugas.")

            while True:
                try:
                    with _state_lock:
                        bot_jalan = _runtime["bot_aktif"]
                        rt_on = _runtime["realtime_aktif"]

                    if not bot_jalan:
                        if rt_on:
                            saldo_baru = ambil_saldo(page)
                            if saldo_baru != "Belum terdeteksi":
                                saldo_terakhir = saldo_baru
                            pendapatan_baru = ambil_pendapatan_hari_ini(page)
                            if pendapatan_baru != "Belum terdeteksi":
                                pendapatan_terakhir = pendapatan_baru
                            kirim_status_dan_pendapatan(
                                _runtime["status"],
                                pendapatan_terakhir,
                                saldo=saldo_terakhir,
                            )
                        time.sleep(2.0)
                        continue

                    if _cookies_updated.is_set():
                        _cookies_updated.clear()
                        terapkan_cookies_ke_context(context)
                        catat_log("[COOKIES] Cookie PR & IG diterapkan, me-reload halaman...")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                            jeda_acak(2.0, 3.5)
                        except Exception as e:
                            catat_log(f"[LOG WARN] Gagal reload setelah update cookie: {e}")

                        saldo_baru = ambil_saldo(page)
                        if saldo_baru != "Belum terdeteksi":
                            saldo_terakhir = saldo_baru
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru

                        ig_ok, alasan_ig = periksa_sesi_ig_aktif(context, page)
                        if not ig_ok:
                            with _state_lock:
                                slot_kini = _runtime["akun_aktif"]
                            tangani_sesi_ig_invalid(slot_kini, alasan_ig, pendapatan_terakhir, saldo_terakhir)
                        else:
                            kirim_status_dan_pendapatan(
                                "Berjalan",
                                pendapatan_terakhir,
                                saldo=saldo_terakhir,
                                paksa=True,
                            )
                        continue

                    slot_terpilih = pilih_slot_tersedia()
                    with _state_lock:
                        slot_sekarang = _runtime["akun_aktif"]
                    if slot_terpilih != slot_sekarang:
                        terapkan_slot_ke_file_cookie(slot_terpilih)
                        terapkan_cookies_ke_context(context)
                        catat_log(f"[MULTI-SLOT] Beralih ke slot {slot_terpilih} (PR + IG).")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                            jeda_acak(2.0, 3.5)
                        except Exception:
                            pass
                        saldo_baru = ambil_saldo(page)
                        if saldo_baru != "Belum terdeteksi":
                            saldo_terakhir = saldo_baru
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru
                        ig_ok, alasan_ig = periksa_sesi_ig_aktif(context, page)
                        if not ig_ok:
                            tangani_sesi_ig_invalid(slot_terpilih, alasan_ig, pendapatan_terakhir, saldo_terakhir)
                            continue
                        kirim_status_dan_pendapatan(
                            "Berjalan",
                            pendapatan_terakhir,
                            saldo=saldo_terakhir,
                            paksa=True,
                        )

                    if "login" in page.url.lower():
                        catat_log("[ERROR] Diarahkan ke halaman login PR.SOCIAL.")
                        with _state_lock:
                            _runtime["bot_aktif"] = False
                        kirim_status_dan_pendapatan(
                            "Error (PR Login)",
                            pendapatan_terakhir,
                            saldo=saldo_terakhir,
                            paksa=True,
                        )
                        time.sleep(3.0)
                        continue

                    if page.get_by_text(re.compile(r"Semua slot sudah terisi", re.I)).is_visible():
                        if tunggu_dan_klik_berikutnya(page):
                            jeda_acak(1.5, 2.5)
                            continue

                    if page.get_by_text(re.compile(r"Sedang ditinjau", re.I)).is_visible():
                        if tunggu_dan_klik_berikutnya(page):
                            jeda_acak(2.0, 3.5)
                            continue

                    if page.get_by_text(re.compile(r"Sedang dikerjakan", re.I)).is_visible():
                        jenis_tugas = deteksi_jenis_tugas_pr(page)
                        target_url = ambil_url_target_ig(page)
                        catat_log(f"[DAPAT TUGAS] Jenis: {jenis_tugas} | Target: {target_url or 'tidak terdeteksi'}")

                        if target_url:
                            if target_url in skipped_targets:
                                if lewati_atau_batal_tugas(page, simpan_shot=False):
                                    continue
                                tidur = random.randint(STUCK_SLEEP_MIN, STUCK_SLEEP_MAX)
                                time.sleep(tidur)
                                page.reload(wait_until="domcontentloaded", timeout=30000)
                                continue

                            repeat_counts[target_url] = repeat_counts.get(target_url, 0) + 1
                            if repeat_counts[target_url] > MAX_REPEAT_SAME_TARGET:
                                skipped_targets.add(target_url)
                                catat_skip_target(target_url)
                                lewati_atau_batal_tugas(page, simpan_shot=True)
                                continue

                        klik_lanjutkan_jika_ada(page)

                        berhasil_aksi = False
                        kena_rate_limit = False
                        sesi_ig_invalid = False
                        if target_url:
                            if jenis_tugas == "like":
                                if AUTO_LIKE_ENABLED:
                                    berhasil_aksi, kena_rate_limit, sesi_ig_invalid = like_otomatis_ig(
                                        context, page, target_url
                                    )
                                else:
                                    catat_log("[INFO] AUTO_LIKE_ENABLED nonaktif.")
                            elif jenis_tugas == "comment":
                                if AUTO_COMMENT_ENABLED:
                                    berhasil_aksi, kena_rate_limit, sesi_ig_invalid = comment_otomatis_ig(
                                        context, page, target_url
                                    )
                                else:
                                    catat_log("[INFO] AUTO_COMMENT_ENABLED nonaktif.")
                            else:
                                if AUTO_FOLLOW_ENABLED:
                                    berhasil_aksi, kena_rate_limit, sesi_ig_invalid = follow_otomatis_ig(
                                        context, page, target_url
                                    )
                                else:
                                    catat_log("[INFO] AUTO_FOLLOW_ENABLED nonaktif.")

                        if sesi_ig_invalid:
                            with _state_lock:
                                slot_kini = _runtime["akun_aktif"]
                            tangani_sesi_ig_invalid(
                                slot_kini,
                                "Halaman IG mengarah ke login (cookie IG tidak bisa login).",
                                pendapatan_terakhir,
                                saldo_terakhir,
                            )
                            time.sleep(3.0)
                            continue

                        if kena_rate_limit:
                            rate_limit_hits += 1
                            lewati_atau_batal_tugas(page, simpan_shot=False)
                            if rate_limit_hits >= MAX_RATE_LIMIT_HITS:
                                kirim_status_dan_pendapatan(
                                    "RateLimit",
                                    pendapatan_terakhir,
                                    saldo=saldo_terakhir,
                                    paksa=True,
                                )
                                cooldown = random.randint(RATE_LIMIT_COOLDOWN_MIN, RATE_LIMIT_COOLDOWN_MAX)
                                catat_log(f"[COOLDOWN] Istirahat {cooldown} detik...")
                                time.sleep(cooldown)
                                rate_limit_hits = 0
                                kirim_status_dan_pendapatan(
                                    "Berjalan",
                                    pendapatan_terakhir,
                                    saldo=saldo_terakhir,
                                    paksa=True,
                                )
                            continue

                        if not berhasil_aksi:
                            if target_url:
                                skipped_targets.add(target_url)
                                catat_skip_target(target_url)
                            if not lewati_atau_batal_tugas(page, simpan_shot=True):
                                tidur = random.randint(STUCK_SLEEP_MIN, STUCK_SLEEP_MAX)
                                time.sleep(tidur)
                                try:
                                    page.reload(wait_until="domcontentloaded", timeout=30000)
                                except Exception:
                                    pass
                            continue

                        rate_limit_hits = 0
                        jeda_acak(4.0, 8.0)

                        btn_periksa = page.get_by_role("button", name=re.compile(r"^Periksa", re.I))
                        max_tunggu = max(30, min_delay_periksa + 15)
                        tugas_terhitung = False
                        for _ in range(max_tunggu):
                            if btn_periksa.count() > 0:
                                teks_btn = btn_periksa.first.inner_text().strip()
                                if "dalam" not in teks_btn.lower() and not btn_periksa.first.is_disabled():
                                    btn_periksa.first.click()
                                    catat_log("[OK] Tombol 'Periksa' diklik.")
                                    tugas_terhitung = True
                                    jeda_acak(2.5, 4.5)
                                    break
                            time.sleep(1)

                        if tugas_terhitung:
                            with _state_lock:
                                _runtime["tugas_selesai_sesi"] += 1
                                total_sesi = _runtime["tugas_selesai_sesi"]
                                nama_slot = _runtime["akun_aktif"]
                                cnt_slot = _runtime["tugas_sejak_istirahat"].get(nama_slot, 0) + 1
                                _runtime["tugas_sejak_istirahat"][nama_slot] = cnt_slot
                                perlu_istirahat = cnt_slot >= BATCH_ISTIRAHAT_TUGAS
                                if perlu_istirahat:
                                    _runtime["tugas_sejak_istirahat"][nama_slot] = 0
                                    _runtime["istirahat_sampai"][nama_slot] = time.time() + DURASI_ISTIRAHAT_DETIK
                                mode_saat_ini = _runtime["mode_akun"]

                            catat_log(f"[SELESAI] Slot '{nama_slot}' ({cnt_slot}/{BATCH_ISTIRAHAT_TUGAS}) | Total sesi: {total_sesi}")

                            if perlu_istirahat:
                                catat_log(
                                    f"[BATCH 15] Slot '{nama_slot}' mencapai {BATCH_ISTIRAHAT_TUGAS} tugas sukses. "
                                    f"Istirahat {DURASI_ISTIRAHAT_DETIK // 60} menit."
                                )
                                kirim_status_dan_pendapatan(
                                    f"Istirahat ({nama_slot} 30m)",
                                    pendapatan_terakhir,
                                    saldo=saldo_terakhir,
                                    paksa=True,
                                )
                                if mode_saat_ini == "multi":
                                    berikut = pilih_slot_tersedia()
                                    if berikut != nama_slot:
                                        terapkan_slot_ke_file_cookie(berikut)
                                        terapkan_cookies_ke_context(context)
                                        catat_log(f"[MULTI-SLOT] Melanjutkan ke slot '{berikut}' selama jeda.")
                                        try:
                                            page.reload(wait_until="domcontentloaded", timeout=30000)
                                            jeda_acak(2.0, 3.5)
                                        except Exception:
                                            pass
                                        kirim_status_dan_pendapatan(
                                            "Berjalan",
                                            pendapatan_terakhir,
                                            saldo=saldo_terakhir,
                                            paksa=True,
                                        )

                        jeda_acak(3.0, 6.0)
                        saldo_baru = ambil_saldo(page)
                        if saldo_baru != "Belum terdeteksi":
                            saldo_terakhir = saldo_baru
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru
                        kirim_status_dan_pendapatan(
                            "Berjalan",
                            pendapatan_terakhir,
                            saldo=saldo_terakhir,
                        )
                        continue

                    btn_mulai = page.get_by_role("button", name=re.compile(r"Mulai\s*·\s*\$", re.I))
                    if btn_mulai.count() > 0 and btn_mulai.first.is_visible():
                        label_mulai = btn_mulai.first.inner_text().strip()
                        catat_log(f"[INFO] Mengklik: {label_mulai}")
                        jeda_acak(1.5, 3.0)
                        btn_mulai.first.click()
                        jeda_acak(2.0, 3.5)
                        continue

                    if rt_on:
                        saldo_baru = ambil_saldo(page)
                        if saldo_baru != "Belum terdeteksi":
                            saldo_terakhir = saldo_baru
                        pendapatan_baru = ambil_pendapatan_hari_ini(page)
                        if pendapatan_baru != "Belum terdeteksi":
                            pendapatan_terakhir = pendapatan_baru
                        kirim_status_dan_pendapatan(
                            "Berjalan",
                            pendapatan_terakhir,
                            saldo=saldo_terakhir,
                        )

                    time.sleep(2.0)

                except KeyboardInterrupt:
                    catat_log("[EXIT] Dihentikan oleh pengguna.")
                    kirim_status_dan_pendapatan(
                        "Dihentikan",
                        pendapatan_terakhir,
                        saldo=saldo_terakhir,
                        paksa=True,
                    )
                    break
                except PlaywrightTimeout as e:
                    catat_log(f"[WARN] Timeout menunggu elemen: {e}")
                    time.sleep(2)
                except Exception as e:
                    catat_log(f"[ERROR] Kesalahan di loop utama: {type(e).__name__}: {e}")
                    with _state_lock:
                        _runtime["bot_aktif"] = False
                    kirim_status_dan_pendapatan(
                        f"Error: {type(e).__name__}",
                        pendapatan_terakhir,
                        saldo=saldo_terakhir,
                        paksa=True,
                    )
                    catat_log("[INFO] Eksekusi di-pause karena error. Kirim #lanjut di Telegram untuk melanjutkan.")
                    time.sleep(3.0)

            context.close()
    finally:
        _stop_poller.set()


if __name__ == "__main__":
    jalankan()
