"""Şarjmetre veri hattı — ortak yardımcılar (yalnızca Python standart kütüphanesi).

* Sözleşme (CONTRACT.md §4) anahtar/slug kuralları
* Türkçe'ye duyarlı büyük/küçük harf, katlama (fold) ve alfabetik sıralama
* ISO 8601 zaman ("2026-12-19T01:30:00+03:00", kesirsiz, Europe/Istanbul = sabit UTC+03:00)
* Zaman damgası alanlarını hariç tutan içerik hash'i
* Atomik JSON yazımı (büyük dosyalar için kompakt, satır başına bir kayıt)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1

#: Türkiye 2016'dan beri yaz saati uygulamıyor: Europe/Istanbul = sabit UTC+03:00.
ISTANBUL_TZ = timezone(timedelta(hours=3), "Europe/Istanbul")

#: İçerik hash'inden hariç tutulan zaman damgası alanları (CONTRACT.md §3, §6).
TIMESTAMP_KEYS = frozenset(
    {"generatedAt", "updatedAt", "pricesUpdatedAt", "stationsUpdatedAt", "checkedAt"}
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
DOCS_V1_DIR = REPO_ROOT / "docs" / "v1"

# --------------------------------------------------------------------------------------
# Türkçe metin işlemleri
# --------------------------------------------------------------------------------------

_TR_ASCII = str.maketrans(
    {
        "ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u",
        "â": "a", "î": "i", "û": "u",
        "Ç": "c", "Ğ": "g", "I": "i", "İ": "i", "Ö": "o", "Ş": "s", "Ü": "u",
        "Â": "a", "Î": "i", "Û": "u",
    }
)


def tr_lower(text: str) -> str:
    """Türkçe küçük harf: I→ı, İ→i (Python'un lower()'ı 'İ'yi 'i̇' yapar)."""
    return text.replace("I", "ı").replace("İ", "i").lower()


def tr_upper(text: str) -> str:
    """Türkçe büyük harf: i→İ, ı→I."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def tr_title(text: str) -> str:
    """Türkçe baş harfleri büyük ("wat mobilite" → "Wat Mobilite")."""
    out = []
    for word in re.split(r"(\s+)", text):
        if not word or word.isspace():
            out.append(word)
            continue
        out.append(tr_upper(word[0]) + tr_lower(word[1:]))
    return "".join(out)


def fold(text: str) -> str:
    """ASCII'ye katlanmış küçük harf metin (aksanlar silinir, Türkçe harfler eşlenir)."""
    if not text:
        return ""
    s = tr_lower(text).translate(_TR_ASCII)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def slugify(text: str) -> str:
    """CONTRACT.md §4: küçük harf; ç→c ğ→g ı→i İ→i ö→o ş→s ü→u â→a î→i û→u;
    harf/rakam dışı her şey '-', art arda '-' tekleşir, baş/son '-' atılır."""
    s = re.sub(r"[^a-z0-9]+", "-", fold(text))
    return s.strip("-")


def compact(text: str) -> str:
    """Karşılaştırma anahtarı: katlanmış, yalnızca [a-z0-9]. "E-ŞARJ" == "eşarj" → "esarj"."""
    return re.sub(r"[^a-z0-9]+", "", fold(text))


def collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip()


# Türk alfabesi sırası (q, w, x Latin konumlarında).
_TR_ALPHABET = "abcçdefgğhıijklmnoöpqrsştuüvwxyz"
_TR_ORDER = {ch: i for i, ch in enumerate(_TR_ALPHABET)}
_TR_ORDER.update({"â": _TR_ORDER["a"], "î": _TR_ORDER["i"], "û": _TR_ORDER["u"]})


def tr_sort_key(text: str) -> tuple:
    """Türkçe alfabetik sıralama anahtarı ("Çankaya" "Cihanbeyli"den sonra gelir).
    Rakamlar harflerden önce, boşluk/noktalama en önce."""
    key = []
    for ch in tr_lower(text):
        if ch in _TR_ORDER:
            key.append((2, _TR_ORDER[ch]))
        elif ch.isdigit():
            key.append((1, ord(ch)))
        elif ch.isalpha():
            key.append((2, 100 + ord(ch)))
        else:
            key.append((0, ord(ch)))
    return (tuple(key), text)


# --------------------------------------------------------------------------------------
# Zaman
# --------------------------------------------------------------------------------------


def now_istanbul() -> datetime:
    return datetime.now(ISTANBUL_TZ).replace(microsecond=0)


def iso(dt: datetime) -> str:
    """"2026-12-19T01:30:00+03:00" — saniye hassasiyetinde, kesirsiz, saat dilimli."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ISTANBUL_TZ)
    return dt.astimezone(ISTANBUL_TZ).replace(microsecond=0).isoformat()


ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$")


def parse_iso(value: Any) -> datetime | None:
    """ISO 8601 zaman ya da "YYYY-MM-DD" tarih → saat dilimli datetime. Geçersizse None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=ISTANBUL_TZ)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=ISTANBUL_TZ)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        y, m, d = (int(x) for x in text.split("-"))
        return datetime(y, m, d, tzinfo=ISTANBUL_TZ)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ISTANBUL_TZ)
    return dt.replace(microsecond=0)


def normalize_iso(value: Any) -> str | None:
    dt = parse_iso(value)
    return iso(dt) if dt else None


# --------------------------------------------------------------------------------------
# JSON, hash, atomik yazım
# --------------------------------------------------------------------------------------


def strip_keys(obj: Any, keys: Iterable[str] = TIMESTAMP_KEYS) -> Any:
    keys = frozenset(keys)
    if isinstance(obj, dict):
        return {k: strip_keys(v, keys) for k, v in obj.items() if k not in keys}
    if isinstance(obj, list):
        return [strip_keys(v, keys) for v in obj]
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(*objs: Any, exclude: Iterable[str] = TIMESTAMP_KEYS, length: int = 8) -> str:
    """Zaman damgası alanları hariç içerik hash'i (kısa hex). İçerik değişmedikçe sabittir."""
    h = hashlib.sha256()
    for obj in objs:
        h.update(canonical_json(strip_keys(obj, exclude)).encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()[:length]


def read_json(path: Path | str, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    with p.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def dumps_pretty(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def dumps_compact(obj: Any, line_list_key: str | None = None) -> str:
    """Kompakt JSON. `line_list_key` verilirse o dizinin her öğesi ayrı satıra yazılır
    (geçerli JSON; git diff'leri okunur kalır, boyut neredeyse kompakt ile aynı)."""
    sep = (",", ":")
    if not line_list_key or not isinstance(obj, dict) or not isinstance(obj.get(line_list_key), list):
        return json.dumps(obj, ensure_ascii=False, separators=sep) + "\n"
    head = {k: v for k, v in obj.items() if k != line_list_key}
    parts = []
    for k, v in head.items():
        parts.append(json.dumps(k, ensure_ascii=False) + ":" + json.dumps(v, ensure_ascii=False, separators=sep))
    items = obj[line_list_key]
    body = ",\n".join(json.dumps(it, ensure_ascii=False, separators=sep) for it in items)
    list_part = json.dumps(line_list_key, ensure_ascii=False) + ":[" + ("\n" + body + "\n" if items else "") + "]"
    # Anahtar sırasını koru: liste anahtarı orijinal konumunda.
    ordered = []
    for k in obj.keys():
        if k == line_list_key:
            ordered.append(list_part)
        else:
            ordered.append(parts.pop(0))
    return "{" + ",".join(ordered) + "}\n"


def write_text_atomic(path: Path | str, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path: Path | str, obj: Any, *, compact_json: bool = False,
                      line_list_key: str | None = None) -> None:
    text = dumps_compact(obj, line_list_key) if compact_json else dumps_pretty(obj)
    json.loads(text)  # kendi kendini doğrula
    write_text_atomic(path, text)


# --------------------------------------------------------------------------------------
# Günlük / GitHub Actions açıklamaları
# --------------------------------------------------------------------------------------


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def gh_warning(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)


def gh_error(msg: str) -> None:
    print(f"::error::{msg}", flush=True)


# --------------------------------------------------------------------------------------
# meta.json — iki iş akışı da günceller; her biri yalnızca kendi alanlarını değiştirir.
# --------------------------------------------------------------------------------------

META_KEYS = (
    "schemaVersion", "generatedAt", "pricesVersion", "pricesUpdatedAt", "historyVersion",
    "stationsVersion", "stationsUpdatedAt", "publicStationCount", "operatorCount",
)


def stations_version_from_disk(docs_v1: Path) -> str | None:
    regions = read_json(docs_v1 / "regions.json")
    if regions is None:
        return None
    objs: list[Any] = [regions]
    for city in regions.get("cities", []):
        objs.append(read_json(docs_v1 / "stations" / f"{city['slug']}.json", {}))
    return content_hash(*objs)


def update_meta(docs_v1: Path, now: datetime, **fields: Any) -> dict:
    """meta.json'u günceller: verilen alanları yazar, eksik alanları diskteki dosyalardan tamamlar."""
    meta = read_json(docs_v1 / "meta.json", {}) or {}
    meta.update({k: v for k, v in fields.items() if v is not None})
    meta["schemaVersion"] = SCHEMA_VERSION
    meta["generatedAt"] = iso(now)

    if "pricesVersion" not in meta or "pricesUpdatedAt" not in meta:
        prices = read_json(docs_v1 / "prices.json")
        if prices is not None:
            meta.setdefault("pricesVersion", content_hash(prices))
            meta.setdefault("pricesUpdatedAt", prices.get("updatedAt", iso(now)))
    if "historyVersion" not in meta:
        history = read_json(docs_v1 / "history.json")
        if history is not None:
            meta["historyVersion"] = content_hash(history)
    if "stationsVersion" not in meta or "publicStationCount" not in meta or "operatorCount" not in meta:
        regions = read_json(docs_v1 / "regions.json")
        if regions is not None:
            meta.setdefault("stationsVersion", stations_version_from_disk(docs_v1))
            meta.setdefault("stationsUpdatedAt", regions.get("updatedAt", iso(now)))
            meta.setdefault("publicStationCount", sum(c["stationCount"] for c in regions.get("cities", [])))
            meta.setdefault("operatorCount", len(regions.get("operatorDirectory", [])))

    ordered = {k: meta[k] for k in META_KEYS if k in meta}
    missing = [k for k in META_KEYS if k not in ordered]
    if missing:
        # Yalnızca ilk kurulumda (diğer hat henüz hiç çalışmadıysa) olur.
        gh_warning(f"meta.json eksik alanlarla yazıldı (diğer iş akışı henüz çalışmadı): {missing}")
    write_json_atomic(docs_v1 / "meta.json", ordered)
    return ordered
