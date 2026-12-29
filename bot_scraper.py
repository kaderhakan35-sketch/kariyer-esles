import os
import json
import hashlib
import requests
import feedparser
from bs4 import BeautifulSoup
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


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
        if res.status_code != 200:
            print(f"Telegram API yanıtı ({res.status_code}): {res.text}")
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
    j_city = job.get("city", "Tümü")
    if u_city == "Tümü" or j_city == "Tümü" or u_city == j_city:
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
# 4. GERÇEK İLANLARI ÇEKME (Kariyer Kapısı, İŞKUR & Belediyeler)
# ============================================================
def make_job_key(prefix: str, url: str) -> str:
    """Her ilan bağlantısı için benzersiz ve kalıcı Firestore anahtarı üretir."""
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def infer_job_details(title: str, default_category: str = "Kamu") -> dict:
    """İlan başlığından şehir, kategori, ehliyet ve sertifika şartlarını tahmin eder."""
    t = title.lower()

    category = default_category
    if any(k in t for k in ["belediye", "izelman", "izsu", "bel.tr", "işti", "büyükşehir"]):
        category = "Belediye"
    elif any(k in t for k in ["bakanlık", "üniversite", "memur", "kpss", "kamu", "müdürlük", "4/b", "sözleşmeli"]):
        category = "Kamu"

    city = "Tümü"
    for c in ["İzmir", "Manisa", "Ankara", "İstanbul", "Aydın", "Muğla", "Bursa", "Antalya"]:
        if c.lower() in t or c.lower().replace("i̇", "i") in t:
            city = c
            break

    req_licenses = []
    if any(k in t for k in ["şoför", "sofor", "sürücü", "ehliyet", "b sınıfı"]):
        req_licenses.append("B")

    req_certs = []
    if "src" in t:
        req_certs.append("SRC 4")
    if "muhasebe" in t:
        req_certs.append("Bilgisayarlı Muhasebe")
    if "hijyen" in t:
        req_certs.append("Gıda Hijyeni")
    if "güvenlik" in t or "guvenlik" in t:
        req_certs.append("Özel Güvenlik Kartı")
    if "zemin" in t:
        req_certs.append("Zemin Temizleme Aracı")

    return {
        "category": category,
        "city": city,
        "kpssRequired": "kpss" in t or "memur" in t,
        "kpssType": "KPSSP94",
        "minKpssScore": 60.0 if ("kpss" in t or "memur" in t) else 0.0,
        "requiredLicenses": req_licenses,
        "requiredCertificates": req_certs,
    }


def fetch_rss_jobs(feed_url: str, source_name: str, default_category: str, prefix: str, limit: int = 12) -> list:
    """RSS/Atom akışından (Kariyer Kapısı, Belediye, İŞKUR) güncel ilanları çeker."""
    jobs = []
    try:
        feed = feedparser.parse(feed_url)
        for entry in feed.entries[:limit]:
            title = entry.get("title", "").strip()
            link = entry.get("link", "").strip()
            if not title or not link:
                continue

            details = infer_job_details(title, default_category=default_category)
            published = entry.get("published", datetime.now().strftime("%Y-%m-%d"))

            jobs.append({
                "jobKey": make_job_key(prefix, link),
                "category": details["category"],
                "institution": source_name,
                "title": title,
                "city": details["city"],
                "deadline": published[:16],
                "source": source_name,
                "url": link,
                "minEducation": "ortaogretim",
                "allowedDepartments": ["genel", "sofor", "muhasebe", "buro"],
                "kpssRequired": details["kpssRequired"],
                "kpssType": details["kpssType"],
                "minKpssScore": details["minKpssScore"],
                "requiredLicenses": details["requiredLicenses"],
                "requiredCertificates": details["requiredCertificates"],
            })
    except Exception as e:
        print(f"RSS çekme hatası ({source_name}): {e}")
    return jobs


def fetch_iskur_kurum_disi() -> list:
    """İŞKUR Kurum Dışı (Belediye İştirakleri) ilan sayfasını doğrudan tarar."""
    jobs = []
    url = "https://www.iskur.gov.tr/baglantilar/kurum-disi-kamu-isci-alimi-ilani/"
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        if res.status_code != 200:
            return jobs
        soup = BeautifulSoup(res.text, "html.parser")
        for a in soup.select("a[href*='pdf'], a[href*='ilan']"):
            text = a.get_text(" ", strip=True)
            href = a.get("href", "").strip()
            if not text or len(text) < 6 or not href:
                continue
            if href.startswith("/"):
                href = "https://www.iskur.gov.tr" + href
            details = infer_job_details(text, default_category="Belediye")
            jobs.append({
                "jobKey": make_job_key("iskur_kd", href),
                "category": details["category"],
                "institution": "İŞKUR Kurum Dışı (Belediye İştiraki)",
                "title": text,
                "city": details["city"],
                "deadline": "İlan Metninde",
                "source": "İŞKUR Kurum Dışı",
                "url": href,
                "minEducation": "ortaogretim",
                "allowedDepartments": ["genel", "sofor", "muhasebe", "buro"],
                "kpssRequired": False,
                "kpssType": "KPSSP94",
                "minKpssScore": 0.0,
                "requiredLicenses": details["requiredLicenses"],
                "requiredCertificates": details["requiredCertificates"],
            })
            if len(jobs) >= 15:
                break
    except Exception as e:
        print(f"İŞKUR Kurum Dışı tarama hatası: {e}")
    return jobs


def fetch_new_jobs() -> list:
    """
    Tüm kaynakları her çalışmada tarar:
    1. Kariyer Kapısı (Kamu Memur / Sözleşmeli Personel Alımları)
    2. Belediye & İştirak ilanları
    3. İŞKUR Kamu Memur & Kurum Dışı haber/ilan akışı
    4. İŞKUR resmî Kurum Dışı sayfası (doğrudan PDF/ilan bağlantıları)
    """
    all_jobs = []

    all_jobs.extend(fetch_rss_jobs(
        "https://news.google.com/rss/search?q=%22Kariyer+Kap%C4%B1s%C4%B1%22+personel+al%C4%B1m%C4%B1+when:2d&hl=tr&gl=TR&ceid=TR:tr",
        source_name="Kariyer Kapısı",
        default_category="Kamu",
        prefix="kkapisi"
    ))

    all_jobs.extend(fetch_rss_jobs(
        "https://news.google.com/rss/search?q=belediye+personel+al%C4%B1m%C4%B1+OR+memur+al%C4%B1m%C4%B1+when:2d&hl=tr&gl=TR&ceid=TR:tr",
        source_name="Belediye Duyuruları",
        default_category="Belediye",
        prefix="belediye"
    ))

    all_jobs.extend(fetch_rss_jobs(
        "https://news.google.com/rss/search?q=%C4%B0%C5%9EKUR+%22kurum+d%C4%B1%C5%9F%C4%B1%22+OR+%22kamu+memur%22+al%C4%B1m%C4%B1+when:2d&hl=tr&gl=TR&ceid=TR:tr",
        source_name="İŞKUR Kamu / Kurum Dışı",
        default_category="Kamu",
        prefix="iskur_rss"
    ))

    all_jobs.extend(fetch_iskur_kurum_disi())

    print(f"Toplam taranan aday ilan sayısı: {len(all_jobs)}")
    return all_jobs


# ============================================================
# 5. ANA ÇALIŞMA AKIŞI
# ============================================================
def main():
    print("Otomatik ilan tarama başlatıldı...")
    new_jobs = fetch_new_jobs()
    jobs_ref = db.collection("jobs")
    users_ref = db.collection("users")

    users = [doc.to_dict() for doc in users_ref.stream()]
    print(f"Toplam kayıtlı kullanıcı sayısı: {len(users)}")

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
                    f"🏛 <b>Kaynak:</b> {job['institution']}\n"
                    f"💼 <b>İlan:</b> {job['title']}\n"
                    f"📍 <b>Şehir:</b> {job['city']} | <b>Kategori:</b> {job['category']}\n"
                    f"⏳ <b>Tarih / Son Başvuru:</b> {job['deadline']}\n\n"
                    f"🔗 <a href='{job.get('url', '')}'>Gerçek İlan Detayına Git</a>"
                )
                sent = send_telegram_message(chat_id, msg)
                print(f"Bildirim ({user.get('fullName')}): {'Gönderildi' if sent else 'Hata'}")

    print("Tarama tamamlandı.")


if __name__ == "__main__":
    main()
