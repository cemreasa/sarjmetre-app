#!/usr/bin/env python3
"""Akaryakıt pompa fiyatları (il bazında, KDV dahil TL/litre) → docs/v1/fuel.json

Kaynak: Güncel Akaryakıt Fiyatları'nın açık verisi. Dağıtım şirketlerinin EPDK'ye bildirdiği fiyatların il
ortancasıdır; "kaynak göstererek ücretsiz kullanabilirsiniz" şartıyla yayımlanır. Günde 3 küçük istek yapılır.
Dağıtım şirketlerinin kendi siteleri KULLANILMAZ: Petrol Ofisi'nin koşulları içeriğin yeniden yayımlanmasını yasaklar.
Okunamazsa ya da değerler akla yatkın değilse eski dosya olduğu gibi kalır.
"""
from __future__ import annotations

import argparse
import csv
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scrape  # noqa: E402
from common import (DOCS_V1_DIR, SCHEMA_VERSION, fold, iso, now_istanbul,  # noqa: E402
                    parse_iso, read_json, slugify, write_json_atomic)

URL = "https://guncelakaryakitfiyatlari.com/veri/iller.csv"
SOURCE = {"name": "EPDK; derleyen: Güncel Akaryakıt Fiyatları", "url": "https://guncelakaryakitfiyatlari.com"}
FUELS = ("gasoline", "diesel", "lpg")
#: Akla yatkın fiyat aralığı (TL/litre) ve iki okuma arasında kabul edilen en büyük değişim.
LIMITS = (15.0, 500.0)
MAX_CHANGE = 0.30
#: Fiyat değişmese de "son kontrol" bu kadar saatte bir yenilenir.
HEARTBEAT_HOURS = 20
ALIASES = {"afyon": "afyonkarahisar", "icel": "mersin", "urfa": "sanliurfa", "maras": "kahramanmaras"}


def _column(title: str) -> str | None:
    t = fold(title)
    if "otogaz" in t or "lpg" in t:
        return "lpg"
    if "benzin" in t:
        return "gasoline"
    if "motorin" in t:
        return "diesel"
    return None


def _number(text: str) -> float | None:
    try:
        value = float((text or "").strip().replace(",", "."))
    except ValueError:
        return None
    return round(value, 2) if LIMITS[0] <= value <= LIMITS[1] else None


def parse(text: str, known: set[str]) -> dict[str, dict[str, float]]:
    """İl kısa adı → fiyatlar. İstanbul iki satırdır; Avrupa yakası kullanılır (fark birkaç kuruş)."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        return {}
    columns: dict[str, int] = {}
    for i, title in enumerate(rows[0]):
        fuel = _column(title)
        if fuel:
            columns.setdefault(fuel, i)
    names = [i for i, title in enumerate(rows[0]) if fold(title).strip() in ("il", "il adi", "il_adi", "sehir")]
    if not names or not {"gasoline", "diesel"} <= set(columns):
        return {}
    result: dict[str, dict[str, float]] = {}
    for row in rows[1:]:
        if len(row) < len(rows[0]):
            continue
        slug = slugify(row[names[0]])
        is_european = "avrupa" in slug or "341" in row
        if slug.startswith("istanbul"):
            slug = "istanbul"
        slug = ALIASES.get(slug, slug)
        prices = {fuel: _number(row[i]) for fuel, i in columns.items()}
        prices = {fuel: value for fuel, value in prices.items() if value is not None}
        if slug in known and "gasoline" in prices and "diesel" in prices:
            if slug not in result or (slug == "istanbul" and is_european):
                result[slug] = prices
    return result


def validate(new: dict, old: dict | None) -> str | None:
    if "istanbul" not in new or "lpg" not in new["istanbul"] or len(new) < 70:
        return f"tablo eksik okundu ({len(new)} il)"
    for slug, prices in (old or {}).items():
        for fuel, before in prices.items():
            now = new.get(slug, {}).get(fuel)
            if now and before and abs(now - before) / before > MAX_CHANGE:
                return f"{slug} {fuel}: {before} → {now}, değişim akla yatkın değil"
    return None


def merge(previous: dict | None, provinces: dict, now) -> dict | None:
    """Yazılacak dosya; yazmaya gerek yoksa None."""
    same = bool(previous) and previous.get("provinces") == provinces
    if same:
        checked = parse_iso(previous.get("checkedAt"))
        if checked and (now - checked).total_seconds() < HEARTBEAT_HOURS * 3600:
            return None
    return {
        "schemaVersion": SCHEMA_VERSION,
        "updatedAt": previous["updatedAt"] if same else iso(now),
        "checkedAt": iso(now),
        "source": SOURCE,
        "provinces": provinces,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=Path, help="internet yerine bu dosyayı oku")
    ap.add_argument("--out", type=Path, default=DOCS_V1_DIR / "fuel.json")
    args = ap.parse_args(argv)
    now = now_istanbul()
    previous = read_json(args.out)
    try:
        if args.csv:
            text = args.csv.read_text("utf-8")
        else:
            if not scrape.robots_allowed(URL, {}, iso(now), parse_iso=parse_iso):
                raise scrape.ScrapeError("robots.txt bu sayfaya izin vermiyor ya da okunamadı")
            text = scrape.fetch_html(URL)
        provinces = dict(sorted(parse(text, PROVINCES).items()))
        error = validate(provinces, (previous or {}).get("provinces"))
        if error:
            raise scrape.ScrapeError(f"{error}; ilk satırlar: {text[:200]!r}")
    except scrape.ScrapeError as e:
        # Hat durmaz; dosya 3 günden eskiyince report_health haber verir.
        print(f"::warning::Akaryakıt fiyatı okunamadı: {e}")
        return 0
    feed = merge(previous, provinces, now)
    if feed is None:
        print(f"Akaryakıt: değişiklik yok ({len(provinces)} il).")
        return 0
    write_json_atomic(args.out, feed)
    print(f"Akaryakıt: {len(provinces)} il yazıldı; İstanbul {provinces['istanbul']}.")
    return 0


#: İl kısa adları (uygulamadakiyle aynı).
PROVINCES = set("""
adana adiyaman afyonkarahisar agri aksaray amasya ankara antalya ardahan artvin aydin balikesir bartin batman
bayburt bilecik bingol bitlis bolu burdur bursa canakkale cankiri corum denizli diyarbakir duzce edirne elazig
erzincan erzurum eskisehir gaziantep giresun gumushane hakkari hatay igdir isparta istanbul izmir
kahramanmaras karabuk karaman kars kastamonu kayseri kilis kirikkale kirklareli kirsehir kocaeli konya kutahya
malatya manisa mardin mersin mugla mus nevsehir nigde ordu osmaniye rize sakarya samsun sanliurfa siirt sinop
sirnak sivas tekirdag tokat trabzon tunceli usak van yalova yozgat zonguldak
""".split())


if __name__ == "__main__":
    sys.exit(main())
