"""Operatör fiyat sayfaları için indirme + etiket-çapalı fiyat çıkarımı (yalnızca standart kütüphane).

Tasarım: sayfa HTML'i etiketlerden arındırılmış düz metne çevrilir; her şarj tipi (AC/DC) için
yapılandırmadaki etiket (regex) bulunur, etiketten sonraki pencerede (varsayılan 160 karakter, diğer
tipin etiketinde kesilir) birim içeren ilk fiyat ("10,99 TL/kWh", "₺9.90", "(TL/kWh)9,99",
"12,99₺ / kWh - 16,49₺ / kWh" gibi) alınır. Aralık varsa en yüksek değer de okunur.
"""
from __future__ import annotations

import gzip
import re
import urllib.error
import urllib.parse
import urllib.request
import os
import zlib
from html.parser import HTMLParser
from typing import Any
from urllib import robotparser

from common import fold

# Kendimizi açıkça tanıtırız: ad + depo adresi (site sahibi bize ulaşabilsin).
_REPO = os.environ.get("GITHUB_REPOSITORY", "")
USER_AGENT = "SarjmetreBot/1.0" + (f" (+https://github.com/{_REPO})" if _REPO else "")
ROBOTS_TOKEN = "Sarjmetre"
TIMEOUT_S = 20
MAX_BYTES = 5 * 1024 * 1024
MIN_PRICE, MAX_PRICE = 3.0, 40.0
#: Üst uç, alt ucun en çok bu katı olabilir (bilinen en geniş gerçek aralık 1,5 kat). Uygulama üst ucu büyük yazar.
MAX_RANGE_RATIO = 1.75


class ScrapeError(Exception):
    pass


# --------------------------------------------------------------------------------------
# HTML → metin
# --------------------------------------------------------------------------------------

_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head", "iframe", "canvas"}
_BLOCK_TAGS = {
    "p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "li", "ul", "ol",
    "table", "thead", "tbody", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr",
    "dl", "dt", "dd", "form", "label", "button", "option", "select", "figure", "figcaption", "blockquote",
}


class _TextExtractor(HTMLParser):
    def __init__(self, include_scripts: bool = False):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.include_scripts = include_scripts

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS and not (self.include_scripts and tag == "script"):
            self.skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(" \n ")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append(" \n ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and not (self.include_scripts and tag == "script"):
            self.skip_depth = max(0, self.skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append(" \n ")

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)


def html_to_text(html: str, include_scripts: bool = False) -> str:
    """Etiketleri atar, varlıkları çözer, boşlukları tekleştirir (tek satır metin)."""
    if "<" not in html:
        return normalize_text(html)
    parser = _TextExtractor(include_scripts=include_scripts)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # bozuk HTML: kaba yedek
        return normalize_text(re.sub(r"<[^>]+>", " ", html))
    return normalize_text("".join(parser.parts))


def normalize_text(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    text = text.replace("\u20ba", "₺")
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------------------------------------------
# İndirme
# --------------------------------------------------------------------------------------


def _decode_body(raw: bytes, headers) -> str:
    enc = (headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw = gzip.decompress(raw)
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    charset = None
    ctype = headers.get("Content-Type") or ""
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    else:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def fetch_html(url: str, timeout: float = TIMEOUT_S) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.6,en;q=0.5",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ScrapeError("sayfa çok büyük (>5 MB)")
            return _decode_body(raw, resp.headers)
    except urllib.error.HTTPError as e:
        raise ScrapeError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ScrapeError(f"bağlantı hatası: {reason}") from e


def robots_allowed(url: str, cache: dict, now_iso: str, max_age_hours: float = 24.0,
                   parse_iso=None) -> bool:
    """robots.txt'ye saygı ("Sarjmetre" ya da "*" kuralları). Sonuç URL başına 24 saat önbelleklenir
    (cache = state['robots']; yalnızca karar saklanır). robots.txt yoksa izin var, okunamıyorsa yok sayılır."""
    entry = cache.get(url)
    if entry and parse_iso:
        checked, now = parse_iso(entry.get("checkedAt")), parse_iso(now_iso)
        if checked and now and (now - checked).total_seconds() < max_age_hours * 3600:
            return bool(entry.get("allowed", True))
    parts = urllib.parse.urlsplit(url)
    allowed = True
    # Geçici hata (zaman aşımı, 5xx) o çalıştırmada okumayı engeller ama 24 saat hatırlanmaz.
    transient = False
    try:
        req = urllib.request.Request(f"{parts.scheme}://{parts.netloc}/robots.txt",
                                     headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as resp:
            lines = _decode_body(resp.read(512 * 1024), resp.headers).splitlines()
        rp = robotparser.RobotFileParser()
        rp.parse(lines)
        allowed = rp.can_fetch(ROBOTS_TOKEN, url)
    except urllib.error.HTTPError as e:
        # robots.txt yoksa (404 vb.) izin var; erişim reddi ya da sunucu hatasında okumayız.
        allowed = e.code not in (401, 403) and e.code < 500
        transient = e.code >= 500 or e.code == 429
    except Exception:
        allowed = False
        transient = True
    if transient:
        return allowed
    cache[url] = {"checkedAt": now_iso, "allowed": allowed}
    return allowed


# --------------------------------------------------------------------------------------
# Fiyat çıkarımı
# --------------------------------------------------------------------------------------

NUM_RE = re.compile(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?)(?!\d|[.,]\d)")
PRE_UNIT_RE = re.compile(r"(?:₺|\bTL|\bTRY|kWh\s*\)|\))\s*$", re.IGNORECASE)
POST_UNIT_RE = re.compile(r"^\s*(?:₺|TL\b|TRY\b|/\s*kWh|kWh\b)", re.IGNORECASE)
POWER_RE = re.compile(r"^\s*kW(?!h)", re.IGNORECASE)
RANGE_RE = re.compile(
    r"^\s*(?:₺|TL|TRY)?\s*(?:/\s*kWh)?\s*(?:-|–|—|~|ile|ila)\s*(?:₺\s*)?"
    r"(\d{1,2}(?:[.,]\d{1,2})?)(?!\d|[.,]\d)",
    re.IGNORECASE,
)
#: Aralık işaretinden hemen önce ilk sayının kendi birimi ya da ikinci sayının önünde ₺ var mı?
OWN_UNIT_RE = re.compile(r"^\s*(?:₺|TL\b|TRY\b|/\s*kWh|kWh\b)", re.IGNORECASE)
NOT_PRICE_RE = re.compile(r"^\s*(?:saat|sa\b|dk|dak|gun|gün|%|ay\b|adet|:)", re.IGNORECASE)

DEFAULT_STOP = {"ac": r"\bdc\b", "dc": r"\bac\b"}


def parse_number(token: str) -> float:
    return round(float(token.replace(",", ".")), 2)


def first_price(segment: str) -> tuple[float, float | None] | None:
    """Segmentteki birimli ilk fiyatı (ve varsa aralığın üst ucunu) döndürür."""
    for m in NUM_RE.finditer(segment):
        after = segment[m.end():]
        if POWER_RE.match(after):
            continue  # "22 kW", "3.4 kW" gibi güç değerleri
        value = parse_number(m.group(1))
        pre_ok = bool(PRE_UNIT_RE.search(segment[max(0, m.start() - 12):m.start()]))
        rng = RANGE_RE.match(after)
        if rng:
            hi = parse_number(rng.group(1))
            tail = after[rng.end():]
            # "₺12,99/kWh - 24 saat açık" aralık değildir: ikinci sayının kendi birimi olmalı. Birim yalnızca
            # başta yazıyorsa ("(TL/kWh) 12,99 - 16,49") ikinci sayı kuruşlu olmalı.
            has_lira = "₺" in rng.group(0)[-len(rng.group(1)) - 3:]
            has_unit = bool(POST_UNIT_RE.match(tail)) or (has_lira and not NOT_PRICE_RE.match(tail))
            shared_unit = (pre_ok and not OWN_UNIT_RE.match(after) and re.search(r"[.,]\d", rng.group(1))
                           and not NOT_PRICE_RE.match(tail))
            if (has_unit or shared_unit) and not POWER_RE.match(tail):
                if MIN_PRICE <= value <= MAX_PRICE and value <= hi <= MAX_PRICE:
                    return value, (hi if hi > value else None)
        if pre_ok or POST_UNIT_RE.match(after):
            if MIN_PRICE <= value <= MAX_PRICE:
                return value, None
    return None


def extract_type(text: str, spec: dict, kind: str) -> tuple[float, float | None] | None:
    """`text` katlanmış (fold) metindir; etiketler ve durdurma deseni de katlanarak aranır."""
    labels = [fold(lbl) for lbl in (spec.get("labels") or [])]
    window = int(spec.get("window", 160))
    stop_src = spec.get("stop", DEFAULT_STOP.get(kind))
    stop = re.compile(fold(stop_src), re.IGNORECASE) if stop_src else None
    mode = spec.get("mode", "first")
    for label in labels:
        found: list[tuple[float, float | None]] = []
        for m in re.finditer(label, text, re.IGNORECASE):
            seg = text[m.end(): m.end() + window]
            if stop:
                s = stop.search(seg)
                if s:
                    seg = seg[: s.start()]
            price = first_price(seg)
            if price:
                if mode == "first":
                    return price
                found.append(price)
        if found:  # mode == "collect": tüm eşleşmelerden min…max
            lo = min(p[0] for p in found)
            hi = max(max(p[0], p[1] or p[0]) for p in found)
            return lo, (hi if hi > lo else None)
    return None


def extract_prices(text: str, scraper: dict) -> dict[str, Any]:
    """{'ac': (price, max)|None, 'dc': …}. Beklenen tip bulunamazsa ScrapeError."""
    text = fold(text)
    if "kwh" not in text:
        raise ScrapeError("sayfada 'kWh' geçmiyor (içerik JS ile yükleniyor olabilir)")
    out: dict[str, Any] = {}
    for kind in ("ac", "dc"):
        spec = scraper.get(kind)
        if spec is False or spec is None:
            out[kind] = None  # operatör bu tipi sunmuyor / kazınmıyor
            continue
        price = extract_type(text, spec, kind)
        if price is None:
            raise ScrapeError(f"{kind.upper()} fiyatı bulunamadı (etiketler: {spec.get('labels')})")
        out[kind] = price
    for kind in ("ac", "dc"):
        if out[kind] and out[kind][1] and out[kind][1] > out[kind][0] * MAX_RANGE_RATIO:
            raise ScrapeError(f"şüpheli aralık: {kind.upper()} {out[kind][0]}–{out[kind][1]} (manuel onay gerekli)")
    if out.get("ac") and out.get("dc") and out["ac"][0] > out["dc"][0] * 1.5:
        raise ScrapeError(f"şüpheli: AC ({out['ac'][0]}) DC'den ({out['dc'][0]}) çok yüksek")
    return out
