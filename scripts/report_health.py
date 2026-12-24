#!/usr/bin/env python3
"""health.json → alerts doluysa tek bir GitHub Issue açar/günceller, sorun bitince kapatır.

GitHub, depo sahibine e-posta ve bildirim gönderir. Aynı durum için tekrar yazmaz.
Ortam: GITHUB_TOKEN, GITHUB_REPOSITORY (GitHub Actions verir). Token yoksa yalnızca ekrana yazar.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DOCS_V1_DIR, now_istanbul, parse_iso, read_json  # noqa: E402

TITLE = "Şarjmetre: fiyat verisi ilginizi bekliyor"


def signature(alerts: list[str]) -> str:
    """Gün sayısı ya da saat her değiştiğinde yeniden bildirim gitmesin."""
    return "|".join(sorted({re.sub(r"\d+ gün içinde", "yakında", a).split(" — ")[0] for a in alerts}))


def body(alerts: list[str]) -> str:
    lines = "\n".join(f"* {a}" for a in alerts)
    return (f"{lines}\n\nDüzeltmek için `data/prices_manual.json` dosyasını güncelleyin (README §2). "
            f"Sorun bitince bu kayıt kendiliğinden kapanır.\n\n<!-- imza:{signature(alerts)} -->")


def sync(alerts: list[str], api) -> str:
    """api(method, path, data) → JSON. Yapılan işi döndürür: none | opened | updated | closed"""
    found = [i for i in api("GET", "/issues?state=open&per_page=100", None)
             if i["title"] == TITLE and "pull_request" not in i]
    if not alerts:
        for issue in found:
            api("POST", f"/issues/{issue['number']}/comments", {"body": "Sorun kalmadı, kapatılıyor."})
            api("PATCH", f"/issues/{issue['number']}", {"state": "closed"})
        return "closed" if found else "none"
    if not found:
        api("POST", "/issues", {"title": TITLE, "body": body(alerts)})
        return "opened"
    issue = found[0]
    if f"<!-- imza:{signature(alerts)} -->" in (issue.get("body") or ""):
        return "none"
    api("PATCH", f"/issues/{issue['number']}", {"body": body(alerts)})
    api("POST", f"/issues/{issue['number']}/comments", {"body": "Durum değişti; güncel liste yukarıda."})
    return "updated"


def fuel_alerts(feed: dict | None, now) -> list[str]:
    checked = parse_iso((feed or {}).get("checkedAt"))
    if checked and (now - checked).days < 3:
        return []
    return ["akaryakit: yakıt fiyatları 3 gündür okunamıyor (scripts/fetch_fuel.py)."]


def main() -> int:
    alerts = (read_json(DOCS_V1_DIR / "health.json") or {}).get("alerts") or []
    alerts += fuel_alerts(read_json(DOCS_V1_DIR / "fuel.json"), now_istanbul())
    print("\n".join(alerts) or "Sorun yok.")
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return 0

    def api(method, path, data):
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}", method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "SarjmetreBot/1.0"})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read() or b"null")

    print("Issue:", sync(alerts, api))
    return 0


if __name__ == "__main__":
    sys.exit(main())
