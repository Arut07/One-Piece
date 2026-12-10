"""Gerekli Şeyler One Piece Türkçe cilt tarayıcısı (GitHub Actions'ta otomatik çalışır).

Çıktılar:
  stok.json   -> her cildin güncel durumu + künye bilgileri + yayınevi tanıtım yazısı
  gecmis.json -> her cildin stok/fiyat geçmişi (yalnızca DEĞİŞİKLİK olunca satır eklenir, en fazla 2 yıl)
Kullanım:  python tara.py            (normal)
           python tara.py --tarayici (gerçek tarayıcı/Playwright ile zorla)
"""
import datetime
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

BASE = "https://www.gerekliseyler.com.tr"
ARAMA = "one piece"
MAX_SAYFA = 25
EK_DENEME = 3          # en yüksek bulunan cildin üstünde kaç numara daha denensin (yakında/ön sipariş için)
GECMIS_GUN = 730       # geçmişte tutulacak süre (2 yıl)

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5",
    "Accept": "text/html,application/xhtml+xml",
}

CILT_RE = re.compile(r"one\s*piece\s*(\d+)\s*\.?\s*cilt", re.I)
URUN_RE = re.compile(r"/urun/([^/?#\"']+)")
FIYAT_RE = re.compile(r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*TL")
YAKINDA_KELIMELER = ("yakında", "yakinda", "ön sipariş", "on siparis", "ön satış", "önsipariş")
# Ürün sayfasında / kartta görünen düğme yazıları (satırın TAMAMI bu olmalı; yorumlarla karışmasın diye)
UI_TUKENDI = {"gelince haber ver", "tükendi", "tukendi", "stokta yok", "stokta bulunmamaktadır"}
UI_VAR = {"sepete ekle", "hemen al"}
UI_YAKINDA = {"ön sipariş", "ön sipariş ver", "önsipariş", "yakında", "çok yakında"}


class TaramaHatasi(Exception):
    """Anlaşılır hata mesajı (GitHub Actions günlüğünde görünür)."""


class _Engel(Exception):
    pass


def slug_no(slug):
    """one-piece-43 / one-piece-43-cilt / one-piece-43-cilt-2  ->  43"""
    m = re.match(r"^one-piece-(\d+)(?:-cilt.*)?$", slug, re.I)
    return int(m.group(1)) if m else None


def baslik_no(baslik):
    m = CILT_RE.search(baslik or "")
    return int(m.group(1)) if m else None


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
            raise TaramaHatasi("Site doğrudan isteği engelledi; gerçek tarayıcı modu için playwright gerekli.")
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
                raise TaramaHatasi(f"Siteye ulaşılamadı: {e}")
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
    """Liste sayfasındaki her ürün kartını bulup alanlarını çıkarır."""
    linkler = {}
    for a in soup.find_all("a", href=True):
        m = URUN_RE.search(a["href"])
        if m:
            linkler.setdefault(m.group(1), []).append(a)

    kartlar = []
    for slug, aler in linkler.items():
        kap = aler[0]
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

        no = baslik_no(baslik) or slug_no(slug)
        if no is None:
            continue
        if "one piece" not in baslik.casefold() and slug_no(slug) is None:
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
        metin_t = re.sub(r"[\d.,]+\s*TL\s*den başlayan taksitlerle!*", "", metin, flags=re.I)
        fiyatlar = [_fiyat(x) for x in FIYAT_RE.findall(metin_t)]
        if any(k in kucuk for k in ("tükendi", "tukendi", "stokta yok", "gelince haber")):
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
    """Ürün sayfasından başlık, kapak, fiyat, stok ve künye bilgilerini çıkarır."""
    soup = BeautifulSoup(html, "html.parser")
    d = {"baslik": None, "gorsel": None, "fiyat": None, "liste_fiyati": None, "stok": None, "kaynak": None,
         "ui": None, "isbn": None, "sayfa": None, "boyut": None, "kagit": None, "kapak_turu": None,
         "aciklama": None}
    h1 = soup.find("h1")
    if h1:
        d["baslik"] = h1.get_text(" ", strip=True)
    og = soup.find("meta", attrs={"property": "og:image"})
    if og and og.get("content"):
        d["gorsel"] = urljoin(BASE, og["content"])

    satirlar = [s.strip() for s in soup.get_text("\n", strip=True).split("\n") if s.strip()]
    kes = next((i for i, s in enumerate(satirlar) if s.casefold().startswith("benzer ürünler")), None)
    ana = satirlar[:kes] if kes else satirlar

    # 1) Sayfada görünen düğmeler (en güvenilir sinyal)
    kucukler = [s.casefold() for s in ana]
    if any(k in UI_TUKENDI for k in kucukler):
        d["ui"] = "tukendi"
    elif any(k in UI_YAKINDA for k in kucukler):
        d["ui"] = "yakinda"
    elif any(k in UI_VAR for k in kucukler):
        d["ui"] = "var"

    # 2) schema.org stok bilgisi (yedek)
    m = re.search(r"schema\.org/(InStock|OutOfStock|SoldOut|Discontinued|PreOrder|PreSale|BackOrder|LimitedAvailability)",
                  html, re.I)
    if m:
        a = m.group(1).lower()
        d["stok"] = ("var" if a in ("instock", "limitedavailability", "backorder")
                     else "yakinda" if a in ("preorder", "presale") else "tukendi")
        d["kaynak"] = "urun-sayfasi-schema"

    # Fiyat: başlıktan "Ürün Bilgisi" sekmesine kadar olan satırlardaki TL değerleri (taksit satırı hariç)
    bas = 0
    if h1:
        ht = h1.get_text(" ", strip=True)
        bas = next((i for i, s in enumerate(ana) if s == ht), 0)
    bitis = next((i for i, s in enumerate(ana) if i > bas and s.casefold() == "ürün bilgisi"), len(ana))
    fiyatlar = []
    for s in ana[bas:bitis]:
        if "taksit" in s.casefold():
            continue
        fiyatlar += [_fiyat(x) for x in FIYAT_RE.findall(s)]
    fiyatlar = [f for f in fiyatlar if 5 < f < 5000]
    if fiyatlar:
        d["fiyat"] = min(fiyatlar)
        d["liste_fiyati"] = max(fiyatlar) if len(set(fiyatlar)) > 1 else None
    else:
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

    # Künye
    def sonraki(etiket):
        for i, s in enumerate(ana):
            if s.casefold() == etiket and i + 1 < len(ana):
                return ana[i + 1]
        return None

    d["isbn"] = sonraki("barkod kodu") or sonraki("stok kodu")
    esle = {"cilt bilgisi": "kapak_turu", "kağıt bilgisi": "kagit", "sayfa sayısı": "sayfa", "kitap boyutları": "boyut"}
    for s in ana:
        mm = re.match(r"^(cilt bilgisi|kağıt bilgisi|sayfa sayısı|kitap boyutları)\s*:\s*(.+)$", s, re.I)
        if mm:
            d[esle[mm.group(1).casefold()]] = mm.group(2).strip()
    if d["sayfa"]:
        sm = re.search(r"\d+", d["sayfa"])
        d["sayfa"] = int(sm.group(0)) if sm else None

    # Yayınevi tanıtım yazısı: "Ürün Bilgisi" etiketi ile "Cilt Bilgisi:" satırı arası
    ilk = next((i for i, s in enumerate(ana) if re.match(r"^cilt bilgisi\s*:", s, re.I)), None)
    if ilk is not None:
        j, parcalar = ilk - 1, []
        while j >= 0 and ana[j].casefold() != "ürün bilgisi" and len(parcalar) < 6:
            parcalar.insert(0, ana[j])
            j -= 1
        d["aciklama"] = " ".join(parcalar).strip() or None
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
        bulunan, gorulen = {}, set()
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
            raise TaramaHatasi("Sitede hiç One Piece cildi bulunamadı. Site yapısı değişmiş ya da erişim "
                               "engellenmiş olabilir. Eski stok.json korundu.")

        # 2) Aramada çıkmayan numaralar: farklı adres biçimlerini dene (ör. /urun/one-piece-43),
        #    olmazsa site içi aramayla bul.
        def adres_bul(n):
            for slug in (f"one-piece-{n}-cilt", f"one-piece-{n}"):
                html = g.getir(f"{BASE}/urun/{slug}")
                time.sleep(0.15)
                if html is not None:
                    d = detay_oku(html)
                    if baslik_no(d["baslik"]) == n:
                        return slug, html
            html = g.getir(f"{BASE}/arama/{quote(f'one piece {n}.cilt')}")
            time.sleep(0.15)
            if html:
                for k in kartlari_bul(BeautifulSoup(html, "html.parser")):
                    if k["no"] == n:
                        return k["slug"], None
            return None, None

        for n in range(1, max(bulunan) + EK_DENEME + 1):
            if n in bulunan:
                continue
            slug, html = adres_bul(n)
            if slug:
                bulunan[n] = {"slug": slug, "no": n, "baslik": "", "fiyat": None, "liste_fiyati": None,
                              "gorsel": None, "stok_kart": None, "yakinda": False, "_html": html}

        # 3) Ürün sayfalarından stok/kapak/künye
        def isle(kart):
            html = kart.get("_html")
            if html is None:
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
            if d and d["ui"]:
                stok, kaynak = d["ui"], "urun-sayfasi-dugme"
            elif d and d["stok"]:
                stok, kaynak = d["stok"], d["kaynak"]
            elif kart["stok_kart"]:
                stok, kaynak = kart["stok_kart"], "liste-karti"
            else:
                stok, kaynak = "bilinmiyor", "-"
            yakinda = kart["yakinda"] or stok == "yakinda"
            fiyat = (d["fiyat"] if d and d["fiyat"] else None) or kart["fiyat"]
            liste_f = (d["liste_fiyati"] if d and d["fiyat"] else None) or kart["liste_fiyati"]
            if liste_f and fiyat and liste_f <= fiyat:
                liste_f = None
            dd = d or {}
            liste.append({
                "no": kart["no"],
                "ad": _temiz_ad(dd.get("baslik") or kart["baslik"], kart["no"]),
                "fiyat": fiyat, "liste_fiyati": liste_f,
                "stok": stok, "stok_kaynagi": kaynak,
                "url": f"{BASE}/urun/{kart['slug']}",
                "gorsel": dd.get("gorsel") or kart["gorsel"],
                "yakinda": 1 if yakinda else 0,
                "isbn": dd.get("isbn"), "sayfa": dd.get("sayfa"), "boyut": dd.get("boyut"),
                "kagit": dd.get("kagit"), "kapak_turu": dd.get("kapak_turu"),
                "aciklama": dd.get("aciklama"),
            })
        if not liste:
            raise TaramaHatasi("Ürün sayfaları okunamadı. Eski stok.json korundu.")
        return {"ciltler": liste, "tarayici_modu": "gercek-tarayici" if g.pw_modu else "dogrudan-istek"}
    finally:
        g.kapat()


# ------------------------------------------------------------------- geçmiş
def gecmis_guncelle(gecmis, ciltler, simdi):
    """Her cilt için (stok, fiyat) değiştiyse geçmişe satır ekler. Satır: [zaman, stok, fiyat, liste_fiyati]"""
    seri = gecmis.setdefault("seri", {})
    zaman = simdi.replace(microsecond=0).isoformat()
    esik = (simdi - datetime.timedelta(days=GECMIS_GUN)).replace(microsecond=0).isoformat()
    for c in ciltler:
        h = seri.setdefault(str(c["no"]), [])
        fiyat, liste = c["fiyat"], c["liste_fiyati"]
        if fiyat is None and h:                       # fiyat okunamadıysa öncekini koru (gürültü olmasın)
            fiyat, liste = h[-1][2], h[-1][3]
        kayit = [zaman, c["stok"], fiyat, liste]
        if not h or (h[-1][1], h[-1][2]) != (kayit[1], kayit[2]):
            h.append(kayit)
        while len(h) > 1 and h[1][0] < esik:          # 2 yıldan eski satırları at (bir tanesi referans kalır)
            h.pop(0)
    return gecmis


# ----------------------------------------------------------------- ana program
def _oku(yol, varsayilan):
    try:
        with open(yol, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return varsayilan


def main():
    zorla = "--tarayici" in sys.argv
    klasor = os.path.dirname(os.path.abspath(__file__))
    yol_stok = os.path.join(klasor, "stok.json")
    yol_gecmis = os.path.join(klasor, "gecmis.json")
    eski = _oku(yol_stok, {})
    gecmis = _oku(yol_gecmis, {"surum": 1, "seri": {}})
    eski_c = {c["no"]: c for c in eski.get("ciltler", [])}

    try:
        sonuc = tara(zorla)
    except TaramaHatasi as e:
        print("HATA:", e)
        sys.exit(1)

    simdi = datetime.datetime.now(datetime.timezone.utc)
    bugun = simdi.date().isoformat()
    ayrinti = ("isbn", "sayfa", "boyut", "kagit", "kapak_turu", "aciklama")
    yeni = {}
    for c in sonuc["ciltler"]:
        o = eski_c.get(c["no"], {})
        c["ilk_gorulme"] = o.get("ilk_gorulme") or bugun
        for k in ayrinti:                              # bu taramada okunamayan künyeyi eskisinden koru
            if c.get(k) is None and o.get(k) is not None:
                c[k] = o[k]
        yeni[c["no"]] = c
    for no, c in eski_c.items():                       # artık sitede görünmeyenleri "yok" işaretle
        if no not in yeni:
            c["stok"], c["stok_kaynagi"] = "yok", "taramada-bulunamadi"
            yeni[no] = c

    gecmis_guncelle(gecmis, list(yeni.values()), simdi)
    cikti = {
        "uretildi": simdi.replace(microsecond=0).isoformat(),
        "baslangic": eski.get("baslangic") or bugun,
        "mod": sonuc["tarayici_modu"],
        "ciltler": [yeni[n] for n in sorted(yeni)],
    }
    with open(yol_stok, "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, indent=1)
    gecmis["surum"] = 1
    with open(yol_gecmis, "w", encoding="utf-8") as f:
        json.dump(gecmis, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Tamam: {len(cikti['ciltler'])} cilt yazıldı ({cikti['mod']}).")


if __name__ == "__main__":
    main()
