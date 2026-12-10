"""Gerekli Şeyler One Piece Türkçe cilt tarayıcısı (GitHub Actions'ta otomatik çalışır).

Çıktı: stok.json  (telefondaki uygulama bu dosyayı okur)
Kullanım:  python tara.py            (normal)
           python tara.py --tarayici (gerçek tarayıcı/Playwright ile zorla)
"""
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

BASE = "https://www.gerekliseyler.com.tr"
ARAMA = "one piece"
MAX_SAYFA = 25
EK_DENEME = 3  # en yüksek bulunan cildin üstünde kaç numara daha denensin (yakında/ön sipariş için)

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5",
    "Accept": "text/html,application/xhtml+xml",
}

CILT_RE = re.compile(r"one\s*piece\s*(\d+)\s*\.?\s*cilt", re.I)
SLUG_CILT_RE = re.compile(r"^one-piece-(\d+)-cilt", re.I)
URUN_RE = re.compile(r"/urun/([^/?#\"']+)")
FIYAT_RE = re.compile(r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*TL")
YAKINDA_KELIMELER = ("yakında", "yakinda", "ön sipariş", "on siparis", "ön satış", "önsipariş")


class TaramaHatasi(Exception):
    """Kullanıcıya olduğu gibi gösterilecek, anlaşılır hata."""


class _Engel(Exception):
    pass


def _engel_mi(metin):
    kucuk = metin[:4000].lower()
    return len(metin) < 6000 and any(k in kucuk for k in ("just a moment", "cloudflare", "captcha", "access denied"))


def _fiyat(s):
    return float(s.replace(".", "").replace(",", "."))


class Getirici:
    """Önce hızlı 'requests' ile dener; engellenirse Playwright'a geçer."""

    def __init__(self, zorla=False):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.pw_modu = False
        self._pw = self._browser = self._ctx = None
        if zorla:
            self._pw_baslat()

    def _pw_baslat(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise TaramaHatasi(
                "Site doğrudan isteği engelledi; gerçek tarayıcı modu için playwright gerekli.")
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=True)
        except Exception:
            raise TaramaHatasi("Playwright kurulu ama tarayıcısı yok (playwright install chromium).")
        self._ctx = self._browser.new_context(user_agent=HEADERS["User-Agent"], locale="tr-TR")
        self.pw_modu = True

    def getir(self, url):
        """HTML döndürür; sayfa yoksa (404) None."""
        if not self.pw_modu:
            try:
                r = self.s.get(url, timeout=25)
                if r.status_code == 404:
                    return None
                if r.status_code in (403, 429, 503) or _engel_mi(r.text):
                    raise _Engel()
                r.raise_for_status()
                r.encoding = "utf-8"
                return r.text
            except _Engel:
                self._pw_baslat()
            except requests.RequestException as e:
                raise TaramaHatasi(f"Siteye ulaşılamadı (internet bağlantınızı kontrol edin): {e}")
        sayfa = self._ctx.new_page()
        try:
            yanit = sayfa.goto(url, wait_until="domcontentloaded", timeout=45000)
            if yanit is not None and yanit.status == 404:
                return None
            sayfa.wait_for_timeout(1200)
            return sayfa.content()
        except Exception as e:
            raise TaramaHatasi(f"Tarayıcı modunda sayfa açılamadı: {e}")
        finally:
            sayfa.close()

    def kapat(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


def kartlari_bul(soup):
    """Liste sayfasındaki her ürün kartını (kapsayıcı elemanı) bulup alanlarını çıkarır."""
    linkler = {}
    for a in soup.find_all("a", href=True):
        m = URUN_RE.search(a["href"])
        if m:
            linkler.setdefault(m.group(1), []).append(a)

    kartlar = []
    for slug, aler in linkler.items():
        kap = aler[0]
        # Kartın kapsayıcısı: yalnızca bu ürüne link veren en geniş ata eleman
        while kap.parent is not None and kap.parent.name not in ("body", "html", "[document]"):
            ust = kap.parent
            slugs = {URUN_RE.search(x["href"]).group(1) for x in ust.find_all("a", href=True) if URUN_RE.search(x["href"])}
            if len(slugs) > 1:
                break
            kap = ust

        baslik = ""
        for a in aler:
            if a.get("title"):
                baslik = a["title"].strip()
                break
        if not baslik:
            for a in aler:
                t = a.get_text(" ", strip=True)
                if t:
                    baslik = t
                    break
        img = kap.find("img")
        if not baslik and img is not None:
            baslik = (img.get("alt") or "").strip()

        m = CILT_RE.search(baslik) or None
        no = int(m.group(1)) if m else None
        if no is None:
            ms = SLUG_CILT_RE.match(slug)
            no = int(ms.group(1)) if ms else None
        if no is None:
            continue

        gorsel = None
        if img is not None:
            for ozellik in ("data-src", "data-original", "data-lazy", "src"):
                v = img.get(ozellik)
                if v and not v.startswith("data:"):
                    gorsel = urljoin(BASE, v)
                    break

        metin = kap.get_text(" ", strip=True)
        kucuk = metin.casefold()
        fiyatlar = [_fiyat(x) for x in FIYAT_RE.findall(metin)]
        if "tükendi" in kucuk or "tukendi" in kucuk or "stokta yok" in kucuk:
            stok_kart = "tukendi"
        elif "sepete ekle" in kucuk:
            stok_kart = "var"
        else:
            stok_kart = None
        kartlar.append({
            "slug": slug, "no": no, "baslik": baslik,
            "fiyat": min(fiyatlar) if fiyatlar else None,
            "liste_fiyati": max(fiyatlar) if len(fiyatlar) > 1 else None,
            "gorsel": gorsel, "stok_kart": stok_kart,
            "yakinda": any(k in kucuk for k in YAKINDA_KELIMELER),
        })
    return kartlar


def detay_oku(html):
    """Ürün sayfasından başlık, kapak, fiyat ve (en güvenilir) stok bilgisini çıkarır."""
    soup = BeautifulSoup(html, "html.parser")
    d = {"baslik": None, "gorsel": None, "fiyat": None, "stok": None, "kaynak": None}
    h1 = soup.find("h1")
    if h1:
        d["baslik"] = h1.get_text(" ", strip=True)
    og = soup.find("meta", attrs={"property": "og:image"})
    if og and og.get("content"):
        d["gorsel"] = urljoin(BASE, og["content"])

    m = re.search(r"schema\.org/(InStock|OutOfStock|SoldOut|Discontinued|PreOrder|PreSale|BackOrder|LimitedAvailability)",
                  html, re.I)
    if m:
        a = m.group(1).lower()
        if a in ("instock", "limitedavailability", "backorder"):
            d["stok"] = "var"
        elif a in ("preorder", "presale"):
            d["stok"] = "yakinda"
        else:
            d["stok"] = "tukendi"
        d["kaynak"] = "urun-sayfasi-schema"

    fm = soup.find("meta", attrs={"itemprop": "price"})
    adaylar = [fm.get("content")] if fm and fm.get("content") else []
    pm = re.search(r'"price"\s*:\s*"?([\d.]+)"?', html)
    if pm:
        adaylar.append(pm.group(1))
    for a in adaylar:
        try:
            v = float(a)
            if 5 < v < 5000:
                d["fiyat"] = v
                break
        except ValueError:
            pass

    # Schema yoksa son çare: "Benzer Ürünler" bölümünden önceki metne bak
    d["metin_sinyali"] = None
    govde = soup.get_text(" ", strip=True).casefold()
    kes = govde.find("benzer ürünler")
    if kes > 0:
        govde = govde[:kes]
    if any(k in govde for k in ("tükendi", "stokta yok", "gelince haber")):
        d["metin_sinyali"] = "tukendi"
    elif "hemen al" in govde:
        d["metin_sinyali"] = "var"
    return d


def _temiz_ad(baslik, no):
    if baslik:
        b = re.sub(r"\s+", " ", baslik).strip()
        b = re.sub(r"(\d+)\.\s*Cilt", r"\1. Cilt", b, flags=re.I)
        if CILT_RE.search(b):
            return b
    return f"One Piece {no}. Cilt"


def tara(zorla=False):
    """Taramayı yapar, cilt listesi döndürür. Hata olursa TaramaHatasi fırlatır."""
    g = Getirici(zorla)
    try:
        # 1) Arama sayfaları
        bulunan = {}
        gorulen = set()
        for sayfa in range(1, MAX_SAYFA + 1):
            url = f"{BASE}/arama/{quote(ARAMA)}" + (f"?tp={sayfa}" if sayfa > 1 else "")
            html = g.getir(url)
            if html is None:
                break
            kartlar = kartlari_bul(BeautifulSoup(html, "html.parser"))
            tum_slug = {k["slug"] for k in kartlar}
            if not (tum_slug - gorulen):
                break
            gorulen |= tum_slug
            for k in kartlar:
                bulunan.setdefault(k["no"], k)
            time.sleep(0.4)

        if not bulunan:
            raise TaramaHatasi(
                "Sitede hiç One Piece cildi bulunamadı. Site yapısı değişmiş ya da erişim engellenmiş olabilir. "
                "Eski stok.json korundu.")

        # 2) Aramada görünmeyen numaralar için doğrudan ürün adresini dene
        for n in range(1, max(bulunan) + EK_DENEME + 1):
            if n not in bulunan:
                bulunan[n] = {"slug": f"one-piece-{n}-cilt", "no": n, "baslik": "", "fiyat": None,
                              "liste_fiyati": None, "gorsel": None, "stok_kart": None,
                              "yakinda": False, "deneme": True}

        # 3) Ürün sayfalarından stok/kapak doğrulaması
        def isle(kart):
            time.sleep(0.15)
            html = g.getir(f"{BASE}/urun/{kart['slug']}")
            return kart, html

        girdiler = sorted(bulunan.values(), key=lambda k: k["no"])
        if g.pw_modu:
            sonuclar = [isle(k) for k in girdiler]
        else:
            with ThreadPoolExecutor(max_workers=4) as ex:
                sonuclar = list(ex.map(isle, girdiler))

        liste = []
        for kart, html in sonuclar:
            d = detay_oku(html) if html else None
            if kart.get("deneme"):
                if not d or not d["baslik"] or not CILT_RE.search(d["baslik"]):
                    continue  # böyle bir ürün yok
            if d and d["stok"]:
                stok, kaynak = d["stok"], d["kaynak"]
            elif kart["stok_kart"]:
                stok, kaynak = kart["stok_kart"], "liste-karti"
            elif d and d["metin_sinyali"]:
                stok, kaynak = d["metin_sinyali"], "urun-sayfasi-metin"
            else:
                stok, kaynak = "bilinmiyor", "-"
            yakinda = kart["yakinda"] or stok == "yakinda"
            fiyat = (d["fiyat"] if d and d["fiyat"] else None) or kart["fiyat"]
            liste_f = kart["liste_fiyati"]
            if liste_f and fiyat and liste_f < fiyat:
                liste_f = None
            liste.append({
                "no": kart["no"],
                "ad": _temiz_ad((d or {}).get("baslik") or kart["baslik"], kart["no"]),
                "fiyat": fiyat, "liste_fiyati": liste_f,
                "stok": stok, "stok_kaynagi": kaynak,
                "url": f"{BASE}/urun/{kart['slug']}",
                "gorsel": (d["gorsel"] if d and d["gorsel"] else None) or kart["gorsel"],
                "yakinda": 1 if yakinda else 0,
            })
        if not liste:
            raise TaramaHatasi("Ürün sayfaları okunamadı. Eski stok.json korundu.")
        return {"ciltler": liste, "tarayici_modu": "gercek-tarayici" if g.pw_modu else "dogrudan-istek"}
    finally:
        g.kapat()


# ----------------------------------------------------------------- ana program
def main():
    import datetime
    import os
    import sys

    zorla = "--tarayici" in sys.argv
    yol = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stok.json")
    try:
        with open(yol, encoding="utf-8") as f:
            eski = json.load(f)
    except (OSError, ValueError):
        eski = {}
    eski_c = {c["no"]: c for c in eski.get("ciltler", [])}

    try:
        sonuc = tara(zorla)
    except TaramaHatasi as e:
        print("HATA:", e)
        sys.exit(1)

    simdi = datetime.datetime.now(datetime.timezone.utc)
    bugun = simdi.date().isoformat()
    yeni = {}
    for c in sonuc["ciltler"]:
        c["ilk_gorulme"] = eski_c.get(c["no"], {}).get("ilk_gorulme") or bugun
        yeni[c["no"]] = c
    for no, c in eski_c.items():  # artık sitede görünmeyenleri sil(me), "yok" olarak işaretle
        if no not in yeni:
            c["stok"], c["stok_kaynagi"] = "yok", "taramada-bulunamadi"
            yeni[no] = c
    cikti = {
        "uretildi": simdi.replace(microsecond=0).isoformat(),
        "baslangic": eski.get("baslangic") or bugun,   # ilk tarama günü (yeni cilt tespiti için)
        "mod": sonuc["tarayici_modu"],
        "ciltler": [yeni[n] for n in sorted(yeni)],
    }
    os.makedirs(os.path.dirname(yol), exist_ok=True)
    with open(yol, "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, indent=1)
    print(f"Tamam: {len(cikti['ciltler'])} cilt yazıldı ({cikti['mod']}).")


if __name__ == "__main__":
    main()
