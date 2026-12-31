import os
import json
from datetime import datetime
from urllib import request, parse

BOT_TOKEN = os.getenv("TELE_BOT_TOKEN", "9003296310:AAF_NSa3V20GwHaG2xqOY89Ft8MqDswBcKA").strip()
CHAT_ID = os.getenv("TELE_CHAT_ID", "5632151328").strip()


def kirim_tele(pesan: str) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = {
        "chat_id": CHAT_ID,
        "text": pesan,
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


if __name__ == "__main__":
    waktu = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sukses = kirim_tele(f"[{waktu}] Tes pemantau Telegram dari VS Code berhasil!")
    print("Status:", "BERHASIL" if sukses else "GAGAL")