#!/usr/bin/env python3
"""Operatörlerin resmi fiyat sayfalarını okur, elle girilen değerlerle birleştirir ve
docs/v1/prices.json, history.json, health.json, meta.json dosyalarını üretir.

Kurallar (CONTRACT.md §3.2, §3.5, §3.6, §6):
  * Fiyat asla uydurulmaz. Okuma başarısızsa önceki resmi değer `stale: true` ile taşınır;
    bilinmiyorsa null.
  * Doğrulama: 3–40 TL/kWh; önceki yayımlanmış değere göre %40'tan büyük sıçrama = başarısız
    (manuel onay gerekir); kazıyıcının İLK başarılı okuması manuel değerden %15'ten fazla saparsa
    yine başarısız (yanlış etiket eşleşmesine karşı).
    Sınırlar aralığın üst ucuna da uygulanır. %10'dan büyük değişim, art arda iki okumada aynı
    çıkmadan yayımlanmaz (`waiting`).
  * history.json ve previousPrice, uygulamada büyük yazılan fiyatı (aralıkta üst uç) izler.
  * Öncelik: manuel `override: true` > bu çalıştırmadaki resmi okuma > daha yeni olan
    (manuel değer ↔ son başarılı resmi okuma; ikincisi `stale: true` ile).
  * Çıktılar yalnızca içerik (zaman damgaları hariç) değiştiğinde ya da son yazımdan ~60 dk
    geçtiğinde (nabız) yazılır; her yazımda zaman damgaları tazelenir.

Kullanım:
  python3 scripts/fetch_prices.py                 # canlı (GitHub Actions)
  python3 scripts/fetch_prices.py --offline       # ağ yok: yalnızca manuel değerler
  python3 scripts/fetch_prices.py --fixtures DIR  # kazıyıcılar DIR/<anahtar>.html|txt dosyalarını okur
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DATA_DIR, DOCS_V1_DIR, SCHEMA_VERSION, content_hash, gh_warning, iso, log, normalize_iso,
    now_istanbul, parse_iso, read_json, tr_sort_key, update_meta, write_json_atomic,
)
import scrape  # noqa: E402

HEARTBEAT_SECONDS = 60 * 60
HEARTBEAT_TOLERANCE_SECONDS = 120  # cron gecikmeleri için küçük tolerans
MAX_JUMP_RATIO = 0.40
FIRST_READ_MAX_DEVIATION = 0.15
CONFIRM_RATIO = 0.10
HISTORY_MAX_POINTS = 200
PRICE_EPSILON = 0.004
MAX_PARALLEL_FETCHES = 8


# --------------------------------------------------------------------------------------
# Girdiler
# --------------------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("sayı bekleniyordu")
    v = round(float(str(value).replace(",", ".")), 2)
    if not (scrape.MIN_PRICE <= v <= scrape.MAX_PRICE):
        raise ValueError(f"{v} TL/kWh makul aralıkta değil ({scrape.MIN_PRICE}–{scrape.MAX_PRICE})")
    return v


#: Bu süreden uzun zamandır doğrulanmayan fiyat yayımlanmaz (yanlış fiyat göstermektense "Fiyat yok").
MANUAL_MAX_AGE_DAYS = 60
CARRIED_MAX_AGE_DAYS = 30
#: Elle girilen değer bundan eskiyse uygulamada "eski olabilir" uyarısı çıkar.
MANUAL_STALE_DAYS = 14


def is_expired(checked_at: str | None, now, max_days: int) -> bool:
    checked = parse_iso(checked_at) if checked_at else None
    return checked is None or (now - checked).total_seconds() > max_days * 86400


def read_backup(path: Path) -> dict | None:
    try:
        return read_json(path)
    except ValueError:
        return None


def load_manual(path: Path, backup: Path | None = None) -> tuple[dict[str, dict], list[str]]:
    """prices_manual.json → {anahtar: {'ac': (p,max)|None, 'dc': …, 'checkedAt': iso, …}}

    Dosya bozuksa (ör. telefondan düzeltirken fazla virgül) hat durmaz: son geçerli kopya kullanılır."""
    out: dict[str, dict] = {}
    errors: list[str] = []
    try:
        doc = read_json(path, {}) or {}
        if not isinstance(doc, dict) or not isinstance(doc.get("operators", {}), dict):
            raise ValueError("beklenen biçim: {\"operators\": {…}}")
        if backup and doc.get("operators") and read_backup(backup) != doc:
            write_json_atomic(backup, doc)
    except ValueError as exc:  # JSONDecodeError da ValueError'dır
        errors.append(f"prices_manual.json okunamadı ({exc}); son geçerli kopya kullanılıyor")
        doc = (read_backup(backup) if backup else None) or {}
    for key, e in (doc.get("operators") or {}).items():
        if key.startswith("_") or not isinstance(e, dict):
            continue
        try:
            entry: dict[str, Any] = {}
            for kind in ("ac", "dc"):
                lo, hi = _num(e.get(kind)), _num(e.get(kind + "Max"))
                if lo is None and hi is not None:
                    raise ValueError(f"{kind}Max var ama {kind} yok")
                if hi is not None and hi < lo:
                    raise ValueError(f"{kind}Max < {kind}")
                entry[kind] = (lo, hi if hi and hi > lo else None) if lo is not None else None
            if entry["ac"] is None and entry["dc"] is None:
                raise ValueError("ac ve dc ikisi de boş")
            checked = normalize_iso(e.get("checkedAt"))
            if not checked:
                raise ValueError("checkedAt eksik/geçersiz (YYYY-MM-DD ya da ISO 8601)")
            if not e.get("sourceUrl"):
                raise ValueError("sourceUrl eksik")
            entry.update({
                "checkedAt": checked, "sourceUrl": str(e["sourceUrl"]),
                "note": e.get("note") or None, "override": bool(e.get("override", False)),
                "secondary": bool(e.get("secondary", False)),
                "name": e.get("name"), "colorHex": e.get("colorHex"), "website": e.get("website"),
            })
            out[key] = entry
        except (TypeError, ValueError) as exc:
            errors.append(f"prices_manual.json → {key}: {exc}")
    return out, errors


def seed_history(data_dir: Path) -> dict:
    seed = read_json(data_dir / "history_seed.json", {}) or {}
    ops: dict[str, dict] = {}
    for key, series in (seed.get("operators") or {}).items():
        if key.startswith("_"):
            continue
        ops[key] = {}
        for kind in ("ac", "dc"):
            pts = []
            for p in series.get(kind, []):
                d = normalize_iso(p["date"])
                if d:
                    pts.append({"date": d, "price": round(float(p["price"]), 2)})
            ops[key][kind] = sorted(pts, key=lambda x: x["date"])
    return {"schemaVersion": SCHEMA_VERSION, "updatedAt": None, "operators": ops}


# --------------------------------------------------------------------------------------
# Kazıma
# --------------------------------------------------------------------------------------


def run_scraper(key: str, cfg: dict, args, state: dict, now_s: str) -> tuple[str, dict | None, str | None]:
    """→ (durum, değerler, hata). durum: ok | failed | skipped"""
    url = cfg.get("url")
    try:
        if args.offline:
            return "skipped", None, "çevrimdışı çalıştırma: kazıyıcı denenmedi"
        if args.fixtures:
            fdir = Path(args.fixtures)
            for ext in (".html", ".htm", ".txt"):
                f = fdir / f"{key}{ext}"
                if f.exists():
                    raw = f.read_text("utf-8")
                    break
            else:
                return "skipped", None, "fikstür yok"
        else:
            if cfg.get("respectRobots", True) and not scrape.robots_allowed(
                    url, state["robots"], now_s, parse_iso=parse_iso):
                return "failed", None, "robots.txt bu sayfaya izin vermiyor"
            raw = scrape.fetch_html(url)
        text = scrape.html_to_text(raw, include_scripts=bool(cfg.get("includeScripts")))
        values = scrape.extract_prices(text, cfg)
        return "ok", values, None
    except scrape.ScrapeError as e:
        return "failed", None, str(e)
    except Exception as e:  # beklenmeyen: hattı durdurma, kaydet
        return "failed", None, f"beklenmeyen hata: {type(e).__name__}: {e}"


def _top(value) -> float:
    """Uygulamanın büyük yazdığı fiyat: aralıkta üst uç."""
    return value[1] or value[0]


def _ends(value) -> tuple[tuple[str, float], tuple[str, float]]:
    return ("", value[0]), (" üst fiyat", _top(value))


def _published(point: dict) -> tuple[float, float | None]:
    return point["price"], point.get("maxPrice")


def validate_official(values: dict, prev: dict | None, manual: dict | None, never_succeeded: bool,
                      expect: dict | None = None) -> str | None:
    """Hem alt uç hem de (uygulamada büyük yazılan) üst uç aynı sınırlardan geçer."""
    for kind in ("ac", "dc"):
        new = values.get(kind)
        if not new:
            continue
        if prev and prev.get(kind):
            for (label, old), (_, value) in zip(_ends(_published(prev[kind])), _ends(new)):
                if old and abs(value - old) / old > MAX_JUMP_RATIO:
                    return (f"{kind.upper()}{label} {old:.2f} → {value:.2f} (%{(value - old) / old * 100:+.0f}): "
                            "%40'tan büyük sıçrama — manuel onay gerekli (prices_manual.json)")
        if not never_succeeded:
            continue
        # "expect": yalnızca ilk okumayı sınamak için; asla yayımlanmaz.
        if manual and manual.get(kind):
            pairs = list(zip(_ends(manual[kind]), _ends(new)))
        elif (expect or {}).get(kind):
            pairs = [(("", expect[kind]), ("", new[0]))]
        else:
            pairs = []
        for (label, ref), (_, value) in pairs:
            if abs(value - ref) / ref > FIRST_READ_MAX_DEVIATION:
                return (f"ilk okuma {kind.upper()}{label} {value:.2f}, manuel değer {ref:.2f} — %15'ten fazla fark; "
                        "etiket yanlış eşleşmiş olabilir, manuel onay gerekli (prices_manual.json)")
    return None


def needs_confirmation(values: dict, prev: dict | None) -> bool:
    """Yayındaki değerden %10'dan fazla sapan okuma, bir sonraki okumada da aynı çıkmadan yayımlanmaz."""
    for kind in ("ac", "dc"):
        new, old = values.get(kind), (prev or {}).get(kind)
        if not old:
            continue
        if not new:
            return True
        for (_, before), (_, after) in zip(_ends(_published(old)), _ends(new)):
            if abs(after - before) / before > CONFIRM_RATIO:
                return True
    return False


# --------------------------------------------------------------------------------------
# Ana akış
# --------------------------------------------------------------------------------------


def price_point(value: tuple[float, float | None] | None, series: list[dict]) -> dict | None:
    if value is None:
        return None
    price, hi = value
    prev = changed = None
    if len(series) >= 2:
        prev = series[-2]["price"]
        changed = series[-1]["date"]
    return {"price": round(price, 2), "maxPrice": round(hi, 2) if hi else None,
            "previousPrice": prev, "changedAt": changed}


FAILING_ALERT_HOURS = 24
EXPIRY_ALERT_DAYS = 10


def build_alerts(ops: list[dict], manual_errors: list[str], now) -> list[str]:
    """Bakımcının görmesi gereken durumlar (scripts/report_health.py bunlardan GitHub Issue açar)."""
    alerts = list(manual_errors)
    failed = [o for o in ops if o["status"] == "failed"]
    tried = [o for o in ops if o["status"] != "manual"]
    if len(tried) >= 4 and len(failed) * 2 > len(tried):
        alerts.append("Fiyat sayfalarının yarısından fazlası okunamıyor; genel bir sorun olabilir.")
    for o in ops:
        since = parse_iso(o["failingSince"]) if o.get("failingSince") else None
        if o["status"] == "failed" and "manuel onay" in (o["error"] or ""):
            alerts.append(f"{o['key']}: onayınız gerekiyor — {o['error']}")
        elif since and (now - since).total_seconds() >= FAILING_ALERT_HOURS * 3600:
            alerts.append(f"{o['key']}: {since:%d.%m.%Y} tarihinden beri okunamıyor — {o['error']}")
        if o["hiddenBecauseOld"]:
            alerts.append(f"{o['key']}: fiyat çok eskidi, uygulamadan kalktı.")
            continue
        limit, checked = {"manual": (MANUAL_MAX_AGE_DAYS, o["manualCheckedAt"]),
                          "carried": (CARRIED_MAX_AGE_DAYS, o["lastSuccessAt"])}.get(o["publishedFrom"], (0, None))
        if checked:
            left = limit - (now - parse_iso(checked)).days
            if left <= EXPIRY_ALERT_DAYS:
                alerts.append(f"{o['key']}: {max(left, 0)} gün içinde doğrulanmazsa fiyatı uygulamadan kalkacak.")
    return alerts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=str(DATA_DIR))
    ap.add_argument("--docs", default=str(DOCS_V1_DIR))
    ap.add_argument("--now", help="test için sabit zaman (ISO 8601)")
    ap.add_argument("--offline", action="store_true", help="ağa çıkma; yalnızca manuel değerler")
    ap.add_argument("--fixtures", help="kazıyıcılar için yerel sayfa klasörü (test)")
    ap.add_argument("--force-write", action="store_true", help="değişiklik olmasa da yaz")
    ap.add_argument("--state", help="durum dosyası (varsayılan: <data>/state/prices_state.json)")
    args = ap.parse_args(argv)

    now = parse_iso(args.now) if args.now else now_istanbul()
    now_s = iso(now)
    data_dir, docs_v1 = Path(args.data), Path(args.docs)

    registry = read_json(data_dir / "operators.json", {}) or {}
    reg_by_key = {op["key"]: op for op in registry.get("operators", [])}
    state_path = Path(args.state) if args.state else data_dir / "state" / "prices_state.json"
    manual, manual_errors = load_manual(data_dir / "prices_manual.json", state_path.parent / "prices_manual_last.json")
    for msg in manual_errors:
        gh_warning(msg)
    state = read_json(state_path, {}) or {}
    state.setdefault("operators", {})
    prev_board = read_json(docs_v1 / "prices.json") or {}
    prev_ops = {o["key"]: o for o in prev_board.get("operators", [])}
    history = read_json(docs_v1 / "history.json") or seed_history(data_dir)
    history.setdefault("operators", {})

    keys = [op["key"] for op in registry.get("operators", [])]
    keys += sorted(k for k in manual if k not in reg_by_key)
    # Operatör talep ederse operators.json'a "excluded": true yazılır: sayfası okunmaz, fiyatı yayımlanmaz.
    keys = [k for k in keys if not (reg_by_key.get(k) or {}).get("excluded")]

    # 1) Kazıyıcılar (G/Ç ağırlıklı → paralel; doğrulama sıralı)
    results: dict[str, tuple[str, dict | None, str | None]] = {}
    scrape_keys = [k for k in keys if ((reg_by_key.get(k) or {}).get("scraper") or {}).get("enabled", False)]
    state.setdefault("robots", {})
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_FETCHES) as pool:
        futures = {k: pool.submit(run_scraper, k, reg_by_key[k]["scraper"], args, state, now_s) for k in scrape_keys}
        raw_results = {k: f.result() for k, f in futures.items()}
    for key in scrape_keys:
        st = state["operators"].setdefault(key, {})
        status, values, err = raw_results[key]
        if status == "ok":
            err = validate_official(values, prev_ops.get(key), manual.get(key), not st.get("lastSuccessAt"),
                                    reg_by_key[key]["scraper"].get("expect"))
            if err:
                status, values = "failed", None
            elif needs_confirmation(values, prev_ops.get(key)):
                seen = {k: (list(v) if v else None) for k, v in values.items()}
                if st.get("pending") != seen:
                    st["pending"] = seen
                    status, values = "waiting", None
                    err = "%10'dan büyük değişim; bir sonraki okumada da aynı çıkarsa yayımlanacak"
        if status == "ok":
            st.pop("pending", None)
        results[key] = (status, values, err)
        log(f"[{status:7}] {key}: " + (err or ", ".join(
            f"{k}={v[0]}{'-' + str(v[1]) if v and v[1] else ''}" for k, v in (values or {}).items() if v)))

    # 2) Birleştirme
    board_ops, health_ops = [], []
    attempted = [r for r in results.values() if r[0] != "skipped"]
    # Sayfaların en az yarısı okunabildiyse "fiyatlar kontrol edildi" denir.
    mostly_read = sum(1 for r in attempted if r[0] != "failed") * 2 >= len(attempted)
    for key in keys:
        reg = reg_by_key.get(key) or {}
        man = manual.get(key)
        res = results.get(key)
        st = state["operators"].setdefault(key, {})
        cfg = reg.get("scraper") or {}
        values = None
        source = None
        if man and man["override"]:
            source = "manual"
        elif res and res[0] == "ok":
            source = "official"
        elif man and (not st.get("lastSuccessAt") or
                      parse_iso(man["checkedAt"]) >= parse_iso(st["lastSuccessAt"])):
            source = "manual"
        elif st.get("lastOfficial") and res:
            source = "carried"
        elif man:
            source = "manual"

        expired = False
        if source == "manual" and is_expired(man["checkedAt"], now, MANUAL_MAX_AGE_DAYS):
            source, expired = None, True
        elif source == "carried" and is_expired(st.get("lastSuccessAt"), now, CARRIED_MAX_AGE_DAYS):
            source, expired = None, True

        if source == "official":
            values = res[1]
            st["lastSuccessAt"] = now_s
            st["lastOfficial"] = {k: (list(v) if v else None) for k, v in values.items()}
            st["consecutiveFailures"] = 0
        elif source == "manual":
            values = {"ac": man["ac"], "dc": man["dc"]}
        elif source == "carried":
            values = {k: (tuple(v) if v else None) for k, v in st["lastOfficial"].items() if k in ("ac", "dc")}
        if res and res[0] == "failed":
            st["consecutiveFailures"] = int(st.get("consecutiveFailures", 0)) + 1
            st["lastError"] = res[2]
            st.setdefault("failingSince", now_s)
        elif res and res[0] in ("ok", "waiting"):
            st["lastError"] = None
            st["consecutiveFailures"] = 0
            st.pop("failingSince", None)

        health_ops.append({
            "key": key,
            "status": res[0] if res and res[0] in ("ok", "failed", "waiting") else "manual",
            "publishedFrom": source,
            "hiddenBecauseOld": expired,
            "error": res[2] if res and res[0] != "ok" else None,
            "url": cfg.get("url") or (man or {}).get("sourceUrl"),
            "lastSuccessAt": st.get("lastSuccessAt"),
            "consecutiveFailures": int(st.get("consecutiveFailures", 0)),
            "failingSince": st.get("failingSince"),
            "manualCheckedAt": man["checkedAt"] if man else None,
        })
        if source is None or values is None or (values.get("ac") is None and values.get("dc") is None):
            continue

        series_map = history["operators"].setdefault(key, {"ac": [], "dc": []})
        points = {}
        for kind in ("ac", "dc"):
            series = series_map.setdefault(kind, [])
            v = values.get(kind)
            if v is not None and (not series or abs(series[-1]["price"] - _top(v)) > PRICE_EPSILON):
                series.append({"date": now_s, "price": round(_top(v), 2)})
                del series[:-HISTORY_MAX_POINTS]
            points[kind] = price_point(v, series)

        # Durum dosyasında son yayımlanan değer ve son değişim (önceki fiyat, changedAt) izlenir.
        st["published"] = {kind: points[kind] for kind in ("ac", "dc")}

        if source == "official":
            source_url, source_type, checked, stale = cfg.get("url") or reg.get("priceSourceUrl"), "official", now_s, False
        elif source == "carried":
            source_url, source_type, checked, stale = cfg.get("url") or reg.get("priceSourceUrl"), "official", st.get("lastSuccessAt"), res[0] == "failed"
        else:
            source_url, checked = man["sourceUrl"], man["checkedAt"]
            stale = is_expired(checked, now, MANUAL_STALE_DAYS)
            # Resmî sayfa okunamadığı için haber/derleme sitesinden alınan değer → "secondary"
            source_type = "secondary" if man.get("secondary") else "manual"
        board_ops.append({
            "key": key,
            "name": reg.get("name") or (man or {}).get("name") or key,
            "colorHex": reg.get("colorHex") or (man or {}).get("colorHex"),
            "website": reg.get("website") or (man or {}).get("website"),
            "ac": points["ac"],
            "dc": points["dc"],
            "sourceUrl": source_url,
            "sourceType": source_type,
            "checkedAt": checked,
            "stale": stale,
            "note": (man or {}).get("note") or reg.get("note"),
        })

    board_ops.sort(key=lambda o: tr_sort_key(o["name"]))
    board = {"schemaVersion": SCHEMA_VERSION, "updatedAt": now_s, "currency": "TRY",
             "vatIncluded": True, "operators": board_ops}
    history_out = {"schemaVersion": SCHEMA_VERSION, "updatedAt": now_s,
                   "operators": {k: {"ac": v.get("ac", []), "dc": v.get("dc", [])}
                                 for k, v in sorted(history["operators"].items())}}
    summary = {s: sum(1 for h in health_ops if h["status"] == s) for s in ("ok", "waiting", "failed", "manual")}
    stations_state = read_json(data_dir / "state" / "stations_state.json", {}) or {}
    health = {
        "schemaVersion": SCHEMA_VERSION, "generatedAt": now_s,
        "summary": {**summary, "total": len(health_ops), "published": len(board_ops)},
        "manualFileErrors": manual_errors,
        "alerts": build_alerts(health_ops, manual_errors, now),
        "operators": health_ops,
        "stations": {k: stations_state.get(k) for k in ("lastRunAt", "lastStatus", "lastMessage",
                                                         "lastChangeAt", "publicStationCount")
                     if stations_state.get(k) is not None},
    }

    # 3) Yazma kararı (yalnızca değişiklikte ya da nabızda)
    status_sig = [(h["key"], h["status"], h["publishedFrom"]) for h in health_ops]
    status_sig.append([(k, v["pending"]) for k, v in sorted(state["operators"].items()) if v.get("pending")])
    new_hash = content_hash(board, history_out, status_sig, manual_errors)
    last_write = parse_iso(state.get("lastWriteAt"))
    elapsed = (now - last_write).total_seconds() if last_write else None
    heartbeat_due = elapsed is None or elapsed >= HEARTBEAT_SECONDS - HEARTBEAT_TOLERANCE_SECONDS
    changed = new_hash != state.get("contentHash")
    if not (changed or heartbeat_due or args.force_write):
        log(f"Değişiklik yok ({new_hash}); son yazım {int(elapsed // 60)} dk önce — yazılmadı.")
        return 0

    prices_updated = now_s if (mostly_read) \
        else (state.get("pricesUpdatedAt") or now_s)
    write_json_atomic(docs_v1 / "prices.json", board)
    write_json_atomic(docs_v1 / "history.json", history_out)
    write_json_atomic(docs_v1 / "health.json", health)
    update_meta(docs_v1, now, pricesVersion=content_hash(board), pricesUpdatedAt=prices_updated,
                historyVersion=content_hash(history_out))
    state.update({"schemaVersion": SCHEMA_VERSION, "lastWriteAt": now_s, "contentHash": new_hash,
                  "pricesUpdatedAt": prices_updated})
    write_json_atomic(state_path, state)
    log(f"Yazıldı ({'değişiklik' if changed else 'nabız'}): {len(board_ops)} operatör, "
        f"ok={summary['ok']} failed={summary['failed']} manual={summary['manual']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
