#!/usr/bin/env python3
"""PS5 stock scanner for GitHub Actions.

Checks retailer product pages and pushes an ntfy alert when a product changes
from unavailable to buyable at or below MAX_PRICE. State is kept in state.json,
which the workflow carries between runs through the Actions cache.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MAX_PRICE = float(os.environ.get("MAX_PRICE", "700"))   # ignore offers above this (scalpers)
BLIND_RUNS = int(os.environ.get("BLIND_RUNS", "6"))     # runs with no readable page before a warning
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

# Add more product URLs here (PlayStation Direct, Fnac, Darty, Radio Popular).
PRODUCTS = {
    "Worten PS5 Digital 825GB": "https://www.worten.pt/produtos/consola-ps5-edicao-digital-825-gb-8591856",
    "Worten PS5 Slim Digital 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-digital-1-tb-7918505",
    "Worten PS5 Slim 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-1-tb-7918498",
    "Worten Outlet Slim Digital 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-digital-outlet-caixa-aberta-1-tb-8618997",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "pt-PT,pt;q=0.9",
}

IN_STOCK = ("InStock", "LimitedAvailability", "OnlineOnly", "InStoreOnly")


def fetch(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def to_price(value):
    if value is None:
        return None
    try:
        return float(str(value).replace("€", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def jsonld_nodes(html):
    """Yield every dict inside the page's schema.org JSON-LD blocks."""
    pattern = r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>'
    for block in re.findall(pattern, html, re.S | re.I):
        try:
            stack = [json.loads(block.strip())]
        except json.JSONDecodeError:
            continue
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                stack.extend(node.values())


def read_offer(html):
    """Return (in_stock, price, source). in_stock is None when the page gives no signal."""
    for node in jsonld_nodes(html):
        avail = str(node.get("availability", ""))
        if avail:
            price = to_price(node.get("price") or node.get("lowPrice"))
            return avail.endswith(IN_STOCK), price, "jsonld"
    # Fallback: availability embedded in the page's app data rather than JSON-LD.
    match = re.search(r'"availability"\s*:\s*"([^"]+)"', html)
    if match:
        price_match = re.search(r'"price"\s*:\s*"?([\d.,]+)', html)
        price = to_price(price_match.group(1)) if price_match else None
        return match.group(1).endswith(IN_STOCK), price, "embedded"
    # Last resort: Worten's visible wording. The black "Acompanhar disponibilidade"
    # button means out of stock; a red "Comprar" button means buyable. An
    # "Adicionar" button is ignored: it belongs to add-ons such as controllers.
    text = html.lower()
    if "indisponível online" in text or "acompanhar disponibilidade" in text:
        return False, None, "text"
    if re.search(r">\s*comprar\s*<", text):
        return True, None, "text"
    return None, None, "none"


def notify(title, message, url, priority="urgent", tags="video_game"):
    if not NTFY_TOPIC:
        print("NTFY_TOPIC is not set; skipping push", file=sys.stderr)
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Click": url, "Priority": priority, "Tags": tags},
    )
    urllib.request.urlopen(req, timeout=20)


def main():
    if "--test" in sys.argv:
        notify("PS5 scanner test", "Alerts from GitHub Actions are working.", "https://ntfy.sh",
               priority="default", tags="white_check_mark")
        print("test push sent")

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    products = state.setdefault("products", {})
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    readable = 0

    for name, url in PRODUCTS.items():
        try:
            status, html = fetch(url)
        except urllib.error.HTTPError as exc:
            print(f"{stamp} {name}: HTTP {exc.code} (store may be blocking cloud IPs)")
            continue
        except Exception as exc:  # network, timeout, TLS
            print(f"{stamp} {name}: fetch error: {exc}")
            continue

        in_stock, price, source = read_offer(html)
        print(f"{stamp} {name}: http={status} bytes={len(html)} signal={source} "
              f"in_stock={in_stock} price={price}")
        if in_stock is None:
            continue
        readable += 1

        buyable = in_stock and (price is None or price <= MAX_PRICE)
        if buyable and not products.get(name):
            price_txt = f"EUR {price:.2f}" if price is not None else "price unknown"
            notify("PS5 in stock", f"{name} at {price_txt}. Tap to open.", url)
            print(f"{stamp} {name}: ALERT SENT")
        products[name] = buyable
        time.sleep(2)  # be polite to the store

    # Health check: warn once if no page has been readable for BLIND_RUNS runs in a row.
    if readable == 0:
        state["blind_runs"] = state.get("blind_runs", 0) + 1
        if state["blind_runs"] == BLIND_RUNS:
            notify("PS5 scanner is blind",
                   f"No store page readable for {BLIND_RUNS} runs. Check the Actions log.",
                   "https://github.com", priority="high", tags="warning")
    else:
        if state.get("blind_runs", 0) >= BLIND_RUNS:
            notify("PS5 scanner recovered", "Store pages are readable again.",
                   "https://github.com", priority="default", tags="white_check_mark")
        state["blind_runs"] = 0

    STATE_FILE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
