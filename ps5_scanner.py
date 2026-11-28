#!/usr/bin/env python3
"""PS5 stock scanner.

Checks retailer product pages and pushes an ntfy alert when a product changes
from unavailable to buyable at or below MAX_PRICE. State is kept in state.json;
the GitHub workflow carries it between runs through the Actions cache. Without
a carried state.json (for example a Claude cloud scheduled task), every run that
finds a product buyable alerts again.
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


NUXT_WRAPPERS = ("Reactive", "ShallowReactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef")
WORTEN_DETAILS_QUERY = "/worten-api/products/details"


def as_dict(value):
    return value if isinstance(value, dict) else {}


def nuxt_payload(html):
    """Return the page's __NUXT_DATA__ array (Nuxt 3 devalue format), or None."""
    match = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def nuxt_value(data, ref, depth=0):
    """Resolve a devalue reference (an index into the payload array) into plain data."""
    if depth > 40 or isinstance(ref, bool) or not isinstance(ref, int) or not 0 <= ref < len(data):
        return None
    node = data[ref]
    if isinstance(node, list):
        if len(node) == 2 and node[0] in NUXT_WRAPPERS:
            return nuxt_value(data, node[1], depth + 1)
        return [nuxt_value(data, item, depth + 1) for item in node]
    if isinstance(node, dict):
        return {key: nuxt_value(data, item, depth + 1) for key, item in node.items()}
    return node


def worten_offers(html):
    """Return the main product's offers from Worten's product-details query, or None.

    Add-ons (controllers, games) come from a separate recommendations module and
    are deliberately not read here.
    """
    data = nuxt_payload(html)
    if data is None:
        return None
    for node in data:
        if not isinstance(node, dict) or "queryHash" not in node or "state" not in node:
            continue
        query = nuxt_value(data, node["queryHash"])
        if not isinstance(query, str) or WORTEN_DETAILS_QUERY not in query:
            continue
        state = as_dict(nuxt_value(data, node["state"]))
        offers = as_dict(as_dict(state.get("data")).get("offersData")).get("offers")
        if isinstance(offers, list):
            return [offer for offer in offers if isinstance(offer, dict)]
    return None


def read_offer(html):
    """Return (in_stock, price, source). in_stock is None when the page gives no signal.

    Worten's JSON-LD reports InStock even when the product cannot be bought online
    (observed 2026-11-28 on all four tracked pages), so Worten pages are read only
    from the product-details offer data and never fall back to JSON-LD.
    """
    offers = worten_offers(html)
    if offers is not None:   # an empty list means no offer at all: not buyable
        stocked = [o for o in offers if as_dict(o.get("stock")).get("is_in_stock") is True]
        prices = [to_price(as_dict(o.get("price")).get("final")) for o in (stocked or offers)]
        prices = [p for p in prices if p is not None]
        return bool(stocked), (min(prices) if prices else None), "worten"
    if nuxt_payload(html) is not None:
        return None, None, "none"   # Worten page whose offer data moved: report blind, not a guess
    for node in jsonld_nodes(html):
        avail = str(node.get("availability", ""))
        if avail:
            price = to_price(node.get("price") or node.get("lowPrice"))
            return avail.endswith(IN_STOCK), price, "jsonld"
    return None, None, "none"


def notify(title, message, url, priority="urgent", tags="video_game"):
    """Send one ntfy push. Returns True on success; never raises, so one failed push
    does not stop the scan. Retries once on HTTP 429 (ntfy rate limit)."""
    if not NTFY_TOPIC:
        print("NTFY_TOPIC is not set; skipping push", file=sys.stderr)
        return False
    for attempt in (1, 2):
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Click": url, "Priority": priority, "Tags": tags},
        )
        try:
            urllib.request.urlopen(req, timeout=20).close()
            return True
        except urllib.error.HTTPError as exc:
            print(f"ntfy push failed: HTTP {exc.code}")
            if exc.code != 429 or attempt == 2:
                return False
            time.sleep(10)
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"ntfy push failed: {exc}")
            return False
    return False


def main():
    if "--test" in sys.argv:
        sent = notify("PS5 scanner test", "Alerts are working.", "https://ntfy.sh",
                      priority="default", tags="white_check_mark")
        print("test push sent" if sent else "test push FAILED")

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
        recorded = buyable
        if buyable and not products.get(name):
            price_txt = f"EUR {price:.2f}" if price is not None else "price unknown"
            recorded = notify("PS5 in stock", f"{name} at {price_txt}. Tap to open.", url)
            # A failed push is not recorded, so the next run alerts again.
            print(f"{stamp} {name}: {'ALERT SENT' if recorded else 'ALERT FAILED, retry next run'}")
        products[name] = recorded
        time.sleep(2)  # be polite to the store

    # Health check: warn once if no page has been readable for BLIND_RUNS runs in a row.
    if readable == 0:
        state["blind_runs"] = state.get("blind_runs", 0) + 1
        if state["blind_runs"] == BLIND_RUNS:
            notify("PS5 scanner is blind",
                   f"No store page readable for {BLIND_RUNS} run(s). Check the scanner run log.",
                   "https://claude.ai/code/routines", priority="high", tags="warning")
    else:
        if state.get("blind_runs", 0) >= BLIND_RUNS:
            notify("PS5 scanner recovered", "Store pages are readable again.",
                   "https://github.com", priority="default", tags="white_check_mark")
        state["blind_runs"] = 0

    STATE_FILE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
