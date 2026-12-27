"""Build the public site without embedding a payment SDK or collecting user data."""

import os
import re
import shutil
from pathlib import Path

WEB = Path(__file__).parent / "web"
SELLER = r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.gumroad\.com"


def build(destination):
    page = (WEB / "index.html").read_text()
    seller = None
    for key, path, label, placeholder in (
        ("GUMROAD_RECEIPT_URL", r"/l/[a-zA-Z0-9_-]+", "Get Update Receipt", "Sales are not open yet."),
        ("GUMROAD_COFFEE_URL", "/coffee", "Buy a coffee", "Tips are not open yet."),
    ):
        url = os.environ.get(key)
        if not url:
            continue
        match = re.fullmatch(SELLER + path, url)
        if not match or (seller and match[1] != seller):
            raise ValueError(f"Check {key} and the Gumroad seller")
        seller = match[1]
        marker = f'<span class="store-note">{placeholder}</span>'
        if page.count(marker) != 1:
            raise ValueError(f"Missing or duplicate placement for {key}")
        page = page.replace(marker, f'<a class="store-button" href="{url}" rel="noreferrer">{label} ↗</a>')

    destination.mkdir(parents=True, exist_ok=True)
    (destination / "index.html").write_text(page)
    for asset in ("styles.css", "app.js"):
        shutil.copyfile(WEB / asset, destination / asset)


if __name__ == "__main__":
    build(Path("dist/site"))
