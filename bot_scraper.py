import os
import json
import requests
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, firestore

# ============================================================
# 1. YAPILANDIRMA & BAĞLANTI
# ============================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
FIREBASE_CREDS_JSON = os.environ.get("FIREBASE_CREDENTIALS")

if not firebase_admin._apps:
    if FIREBASE_CREDS_JSON:
        cred_dict = json.loads(FIREBASE_CREDS_JSON)
        cred = credentials.Certificate(cred_dict)
    else:
        # Yerel test için serviceAccountKey.json dosyası kullanılabilir
        cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred)

db = firestore.client()

EDUCATION_RANK = {"ortaogretim": 1, "onlisans": 2, "lisans": 3}


# ============================================================
# 2. TELEGRAM BİLDİRİM FONKSİYONU
# ============================================================
def send_telegram_message(chat_id: str, text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False
    }
    try:
        res = requests.post(url, json=payload, timeout=10)
        return res.status_code == 200
    except Exception as e:
        print(f"Telegram hatası ({chat_id}): {e}")
        return False


# ============================================================
# 3. İLAN EŞLEŞTİRME MANTIĞI (index.html ile birebir uyumlu)
# ============================================================
def evaluate_match(job: dict, profile: dict) -> int:
    total = 0
    met = 0

    # Eğitim
    total += 1
    if EDUCATION_RANK.get(profile.get("education", "ortaogretim"), 1) >= EDUCATION_RANK.get(job.get("minEducation", "ortaogretim"), 1):
        met += 1

    # Bölüm
    total += 1
    allowed = job.get("allowedDepartments", ["genel"])
    if "genel" in allowed or profile.get("department") in allowed:
        met += 1

    # KPSS
    if job.get("kpssRequired"):
        total += 1
        try:
            u_score = float(profile.get("kpssScore", 0) or 0)
        except ValueError:
            u_score = 0
        if profile.get("kpssType") == job.get("kpssType") and u_score >= float(job.get("minKpssScore", 0)):
            met += 1

    # Şehir
    total += 1
    u_city = profile.get("city", "Tümü")
    if u_city == "Tümü" or u_city == job.get("city"):
        met += 1

    # Ehliyet
    for lic in job.get("requiredLicenses", []):
        total += 1
        if lic in profile.get("licenses", []):
            met += 1

    # Sertifikalar
    for cert in job.get("requiredCertificates", []):
        total += 1
        if cert in profile.get("certificates", []):
            met += 1

    return round((met / total) * 100) if total > 0 else 100


# ============================================================
# 4. YENİ İLANLARI ÇEKME (RSS / Kaynak Entegrasyonu)
# ============================================================
def fetch_new_jobs() -> list:
    """
    Gerçek yayında burada Kariyer Kapısı, Resmî Gazete veya
    belediye duyuru sayfalarından requests + BeautifulSoup / feedparser
    ile yeni ilanlar çekilir.
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    sample_jobs = [
        {
            "jobKey": f"izmir_bb_{today_str}_{datetime.now().strftime('%H%M')}",
            "category": "Belediye",
            "institution": "İzmir Büyükşehir Belediyesi İştiraki",
            "title": "Destek Personeli / Şoför Alımı",
            "city": "İzmir",
            "deadline": "2027-01-20",
            "source": "Belediye İştiraki",
            "url": "https://www.izmir.bel.tr/",
            "minEducation": "ortaogretim",
            "allowedDepartments": ["genel", "sofor"],
            "kpssRequired": False,
            "kpssType": "KPSSP94",
            "minKpssScore": 0,
            "requiredLicenses": ["B"],
            "requiredCertificates": ["SRC 4"]
        }
    ]
    return sample_jobs


# ============================================================
# 5. ANA ÇALIŞMA AKIŞI
# ============================================================
def main():
    print("Otomatik ilan tarama başlatıldı...")
    new_jobs = fetch_new_jobs()
    jobs_ref = db.collection("jobs")
    users_ref = db.collection("users")

    users = [doc.to_dict() for doc in users_ref.stream()]

    for job in new_jobs:
        job_key = job["jobKey"]
        doc_ref = jobs_ref.document(job_key)

        # Daha önce kaydedildiyse tekrar bildirim gönderme
        if doc_ref.get().exists:
            continue

        job["createdAt"] = firestore.SERVER_TIMESTAMP
        doc_ref.set(job)
        print(f"Yeni ilan kaydedildi: {job['title']}")

        for user in users:
            notifs = user.get("notifications", {})
            if not notifs.get("enabled", True):
                continue
            if not notifs.get("channels", {}).get("telegram", False):
                continue

            cat_allowed = notifs.get("categories", {}).get(job["category"], True)
            if not cat_allowed:
                continue

            chat_id = user.get("telegramChatId")
            if not chat_id:
                continue

            match_percent = evaluate_match(job, user.get("profile", {}))
            min_match = int(notifs.get("minMatch", 70))

            if match_percent >= min_match:
                msg = (
                    f"🎯 <b>Sana Uygun Yeni İlan! (%{match_percent} Uyum)</b>\n\n"
                    f"🏛 <b>Kurum:</b> {job['institution']}\n"
                    f"💼 <b>Pozisyon:</b> {job['title']}\n"
                    f"📍 <b>Şehir:</b> {job['city']} | <b>Kategori:</b> {job['category']}\n"
                    f"⏳ <b>Son Başvuru:</b> {job['deadline']}\n\n"
                    f"🔗 <a href='{job.get('url', '')}'>İlan Detayına Git</a>"
                )
                sent = send_telegram_message(chat_id, msg)
                print(f"Bildirim ({user.get('fullName')}): {'Gönderildi' if sent else 'Hata'}")

    print("Tarama tamamlandı.")


if __name__ == "__main__":
    main()
