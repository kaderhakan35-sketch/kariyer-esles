```python
import os
import re
import json
import hashlib
import urllib.parse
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
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7"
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

    # Yaş Şartı Kontrolü
    max_age = job.get("maxAge")
    min_age = job.get("minAge")
    user_age = profile.get("age")
    if max_age or min_age:
        total += 1
        try:
            u_age = int(user_age) if user_age else None
        except (ValueError, TypeError):
            u_age = None
        if u_age is not None:
            age_ok = True
            if max_age and u_age > int(max_age):
                age_ok = False
            if min_age and u_age < int(min_age):
                age_ok = False
            if age_ok:
                met += 1
        else:
            # Kullanıcı yaşını girmediyse şartı karşılamış sayma
            pass

    return round((met / total) * 100) if total > 0 else 100


# ============================================================
# 4. RESMÎ İLAN KAYNAKLARI (403/404 ENGELİNİ AŞAN HİBRİT YAPI)
# ============================================================
def make_job_key(prefix: str, url: str) -> str:
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def infer_job_details(title: str, default_category: str = "Kamu") -> dict:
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

    # Yaş sınırı çıkarımı (Örn: "35 yaşını doldurmamış", "en fazla 30 yaş", "18-35 yaş")
    min_age = None
    max_age = None
    range_match = re.search(r"(\d{2})\s*[-–]\s*(\d{2})\s*yaş", t)
    if range_match:
        min_age = int(range_match.group(1))
        max_age = int(range_match.group(2))
    else:
        max_match = re.search(r"(\d{2})\s*yaş(ını|ından|ından\s+gün)?\s*(doldurmamış|almamış|küçük|aşmamış|altı|sınırı|şartı)", t)
        if max_match:
            max_age = int(max_match.group(1))

    return {
        "category": category,
        "city": city,
        "kpssRequired": "kpss" in t or "memur" in t,
        "kpssType": "KPSSP94",
        "minKpssScore": 60.0 if ("kpss" in t or "memur" in t) else 0.0,
        "requiredLicenses": req_licenses,
        "requiredCertificates": req_certs,
        "minAge": min_age,
        "maxAge": max_age,
    }


def fetch_official_site_feed(query: str, label: str, source_domain: str, default_category: str = "Kamu", limit: int = 8) -> list:
    """
    Sadece resmî .gov.tr / .bel.tr sitelerine ait SON 30 GÜN içindeki sayfaları hedefler (when:30d).
    Haber, dolandırıcılık uyarısı ve gazete içeriklerini filtreler.
    """
    jobs = []
    encoded_q = urllib.parse.quote(f"{query} when:30d")
    rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
    # Haber ve alakasız duyuruları elemek için kara liste
    spam_words = [
        "dolandırıcılık", "dolandiricilik", "tuzağ", "tuzag", "sahte", "uyarı", "uyari",
        "son gün yarın", "yarın bitiyor", "gazetesi", "haber ", "köşe yazısı", "yalanladı",
        "yalanlama", "ihale", "konser", "festival", "etkinlik", "kurs", "atölye"
    ]
    try:
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:limit]:
            title = entry.get("title", "").strip()
            link = entry.get("link", "").strip()
            if not title or not link:
                continue
            low_title = title.lower()
            if any(bad in low_title for bad in spam_words):
                print(f"Haber/uyarı filtrelendi: {title}")
                continue
            details = infer_job_details(title, default_category=default_category)
            jobs.append({
                "jobKey": make_job_key(label, link),
                "category": details["category"],
                "institution": label,
                "title": title,
                "city": details["city"],
                "deadline": "Resmî İlanda",
                "source": source_domain,
                "url": link,
                "minEducation": "ortaogretim",
                "allowedDepartments": ["genel", "sofor", "muhasebe", "buro"],
                "kpssRequired": details["kpssRequired"],
                "kpssType": details["kpssType"],
                "minKpssScore": details["minKpssScore"],
                "requiredLicenses": details["requiredLicenses"],
                "requiredCertificates": details["requiredCertificates"],
                "minAge": details["minAge"],
                "maxAge": details["maxAge"],
            })
    except Exception as e:
        print(f"{label} tarama hatası: {e}")
    return jobs


def fetch_izmir_bb_direct() -> list:
    """İzmir Büyükşehir Belediyesi resmî duyuru sayfasını doğrudan tarar."""
    jobs = []
    base_url = "https://www.izmir.bel.tr"
    try:
        res = requests.get(f"{base_url}/tr/Duyurular/18", headers=HEADERS, timeout=15)
        if res.status_code != 200:
            print(f"İzmir BB yanıt kodu: {res.status_code}")
            return jobs
        soup = BeautifulSoup(res.text, "html.parser")
        for a in soup.select("a[href*='/Duyurular/']"):
            text = a.get_text(" ", strip=True)
            href = a.get("href", "").strip()
            if not text or not href:
                continue
            low = text.lower()
            # Sadece gerçek iş alımı / istihdam duyurularını al
            must_have = ["personel alım", "işçi alım", "memur alım", "şoför alım", "zabıta alım", "mülakat", "kadro", "istihdam", "iş başvurusu"]
            exclude = ["ihale", "festival", "konser", "su kesinti", "toplantı", "anma", "kutlama", "otobüs", "metro", "tramvay", "kurs", "atölye"]
            if not any(k in low for k in must_have) or any(e in low for e in exclude):
                continue
            if href.startswith("/"):
                href = base_url + href
            details = infer_job_details(text, default_category="Belediye")
            jobs.append({
                "jobKey": make_job_key("izmir_bb", href),
                "category": "Belediye",
                "institution": "İzmir Büyükşehir Belediyesi",
                "title": text,
                "city": "İzmir",
                "deadline": "İlan Detayında",
                "source": "izmir.bel.tr",
                "url": href,
                "minEducation": "ortaogretim",
                "allowedDepartments": ["genel", "sofor", "muhasebe", "buro"],
                "kpssRequired": details["kpssRequired"],
                "kpssType": details["kpssType"],
                "minKpssScore": details["minKpssScore"],
                "requiredLicenses": details["requiredLicenses"],
                "requiredCertificates": details["requiredCertificates"],
                "minAge": details["minAge"],
                "maxAge": details["maxAge"],
            })
            if len(jobs) >= 10:
                break
    except Exception as e:
        print(f"İzmir BB doğrudan tarama hatası: {e}")
    return jobs


def fetch_new_jobs() -> list:
    all_jobs = []
    # 1. Doğrudan İzmir BB (çalışırsa ekler)
    all_jobs.extend(fetch_izmir_bb_direct())

    # 2. Resmî .gov.tr / .bel.tr site: filtreli akışlar (403/404 engeline takılmaz)
    all_jobs.extend(fetch_official_site_feed(
        query="site:iskur.gov.tr (kurum dışı OR işçi OR personel OR alım)",
        label="İŞKUR Resmî İlanları",
        source_domain="iskur.gov.tr",
        default_category="Belediye",
        limit=8
    ))
    all_jobs.extend(fetch_official_site_feed(
        query="site:kamuilan.sbb.gov.tr",
        label="Kamu İlan Portalı (SBB)",
        source_domain="kamuilan.sbb.gov.tr",
        default_category="Kamu",
        limit=8
    ))
    all_jobs.extend(fetch_official_site_feed(
        query="site:isealimkariyerkapisi.cbiko.gov.tr",
        label="Kariyer Kapısı (CBİKO)",
        source_domain="isealimkariyerkapisi.cbiko.gov.tr",
        default_category="Kamu",
        limit=8
    ))
    all_jobs.extend(fetch_official_site_feed(
        query='site:izmir.bel.tr ("personel alımı" OR "işçi alımı" OR "memur alımı" OR "şoför alımı" OR "iş ilanı") -ihale -konser -etkinlik -kurs',
        label="İzmir Büyükşehir Belediyesi",
        source_domain="izmir.bel.tr",
        default_category="Belediye",
        limit=6
    ))

    print(f"Toplam taranan resmî ilan sayısı: {len(all_jobs)}")
    return all_jobs


# ============================================================
# 5. ANA ÇALIŞMA AKIŞI
# ============================================================
def main():
    print("Otomatik resmî ilan tarama başlatıldı...")
    new_jobs = fetch_new_jobs()
    jobs_ref = db.collection("jobs")
    users_ref = db.collection("users")

    users = [doc.to_dict() for doc in users_ref.stream()]
    print(f"Toplam kayıtlı kullanıcı sayısı: {len(users)}")

    for job in new_jobs:
        job_key = job["jobKey"]
        doc_ref = jobs_ref.document(job_key)

        if doc_ref.get().exists:
            continue

        job["createdAt"] = firestore.SERVER_TIMESTAMP
        doc_ref.set(job)
        print(f"Yeni resmî ilan kaydedildi: {job['title']} -> {job['source']}")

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

            # Yaş uygun değilse yüzde kaç olursa olsun bildirim gönderme
            profile_age = user.get("profile", {}).get("age")
            if profile_age not in (None, ""):
                try:
                    u_age = int(profile_age)
                    if job.get("maxAge") and u_age > int(job["maxAge"]):
                        print(f"Yaş sınırı nedeniyle atlandı ({user.get('fullName')}): {u_age} > {job['maxAge']}")
                        continue
                    if job.get("minAge") and u_age < int(job["minAge"]):
                        print(f"Yaş sınırı nedeniyle atlandı ({user.get('fullName')}): {u_age} < {job['minAge']}")
                        continue
                except (ValueError, TypeError):
                    pass

            if match_percent >= min_match:
                msg = (
                    f"🎯 <b>Sana Uygun Resmî İlan! (%{match_percent} Uyum)</b>\n\n"
                    f"🏛 <b>Kurum / Kaynak:</b> {job['institution']}\n"
                    f"💼 <b>İlan:</b> {job['title']}\n"
                    f"📍 <b>Şehir:</b> {job['city']} | <b>Kategori:</b> {job['category']}\n"
                    f"⏳ <b>Son Başvuru:</b> {job['deadline']}\n\n"
                    f"🔗 <a href='{job.get('url', '')}'>Resmî İlanı Aç ({job['source']})</a>"
                )
                sent = send_telegram_message(chat_id, msg)
                print(f"Bildirim ({user.get('fullName')}): {'Gönderildi' if sent else 'Hata'}")

    print("Tarama tamamlandı.")


if __name__ == "__main__":
    main()
```