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
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
ALERT_CHANNEL = os.environ.get("ALERT_CHANNEL", "ntfy").strip().lower()  # ntfy (phone) or mac
ALERT_CHANNELS = ("ntfy", "mac")
# Alert again after this many hours if a product is still in stock (0 = alert once).
# Guards against a notification that was accepted but never seen.
REALERT_HOURS = float(os.environ.get("REALERT_HOURS", "0"))
MAX_PRICE = float(os.environ.get("MAX_PRICE", "700"))   # ignore offers above this (scalpers)
BLIND_RUNS = int(os.environ.get("BLIND_RUNS", "6"))     # runs with no readable page before a warning
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

# Product pages to watch. Consoles only; bundles are fine. Darty has no Portuguese store.
PRODUCTS = {
    # Worten (verified 2026-11-28; read from __NUXT_DATA__)
    "Worten PS5 Digital 825GB": "https://www.worten.pt/produtos/consola-ps5-edicao-digital-825-gb-8591856",
    "Worten PS5 Slim Digital 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-digital-1-tb-7918505",
    "Worten PS5 Slim 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-1-tb-7918498",
    "Worten Outlet Slim Digital 1TB": "https://www.worten.pt/produtos/consola-ps5-slim-digital-outlet-caixa-aberta-1-tb-8618997",
    # Observe mode until their RETAILERS rules are verified against live HTML.
    "Fnac PS5 Slim Standard 1TB": "https://www.fnac.pt/Consola-Playstation-PS5-Slim-Standard-Consola-Consola/a11430554",
    "Fnac PS5 Slim Digital + Astro Bot": "https://www.fnac.pt/Consola-Playstation-PS5-Slim-Digital-Astro-Bot-PS5-Consola-Consola/a12574183",
    "Continente PS5 Slim Digital 1TB": "https://www.continente.pt/produto/consola-ps5-slim-edicao-digital-1-tb-playstation-7918498.html",
    "PcComponentes PS5 Slim Digital": "https://www.pccomponentes.pt/sony-playstation-5-slim-digital-chassi-e",
    "PcComponentes PS5 Slim Standard": "https://www.pccomponentes.pt/sony-playstation-5-slim-chassi-e",
    "PS Direct PS5 Digital 825GB": "https://direct.playstation.com/pt-pt/buy-consoles/playstation5-digital-edition-console-825-gb",
    "PS Direct PS5 Slim Standard": "https://direct.playstation.com/pt-pt/buy-consoles/playstation5-console-model-group-slim",
    "Amazon.es PS5 Slim Digital": "https://www.amazon.es/dp/B0CLTBHXWQ",
    "Amazon.es PS5 Slim Standard": "https://www.amazon.es/dp/B0CLT54ZNZ",
}

# Per-retailer page wording for stores other than Worten.
#   out:      phrases meaning the main product is unavailable (checked before JSON-LD,
#             because JSON-LD can claim InStock while the page says unavailable)
#   in:       regexes for the main product's buy button (used only when nothing else matched)
#   blocked:  phrases of a bot wall or captcha; the page counts as unreadable
#   verified: False = observe mode: the result is logged but never pushed and does not
#             count as readable for the blind check. Set True only after checking the rules
#             against live HTML for both an unavailable and (ideally) an available page.
# The phrases below come from search-result snippets, not from raw HTML. A phrase that
# is also a template label on every page (as Worten's "Acompanhar disponibilidade" is)
# makes that retailer always read as unavailable, so verify before trusting.
RETAILERS = {
    "fnac.pt": {
        "out": ["stock esgotado em fnac.pt"],
        "in": [r">\s*adicionar ao cesto\s*<"],
        "verified": False,
    },
    "continente.pt": {
        "out": [">indisponível<"],
        "in": [r">\s*adicionar ao carrinho\s*<"],
        "verified": False,
    },
    "pccomponentes.pt": {
        "out": ["sem stock"],
        "in": [r">\s*comprar\s*<"],
        "verified": False,
    },
    "direct.playstation.com": {
        "out": ["atualmente indisponível"],
        "in": [r">\s*adicionar ao carrinho\s*<"],
        "blocked": ["queue-it", "access denied"],
        "verified": False,
    },
    "amazon.es": {
        "out": ["no disponible.", "currently unavailable"],
        "in": [r'id="add-to-cart-button"', r'id="buy-now-button"'],
        "blocked": ["validatecaptcha", "introduce los caracteres", "enter the characters you see"],
        "verified": False,
    },
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "pt-PT,pt;q=0.9,es;q=0.8,en;q=0.7",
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


def retailer_rules(url):
    """Return the RETAILERS entry for a URL's host, or {} for an unlisted store."""
    host = urlparse(url).netloc.lower()
    for domain, rules in RETAILERS.items():
        if host == domain or host.endswith("." + domain):
            return rules
    return {}


def alerts_enabled(url):
    """False while a retailer is in observe mode (rules not yet verified)."""
    return retailer_rules(url).get("verified", True)


def read_offer(html, url=""):
    """Return (in_stock, price, source). in_stock is None when the page gives no signal.

    Worten's JSON-LD reports InStock even when the product cannot be bought online
    (observed 2026-11-28 on all four tracked pages), so Worten pages are read only
    from the product-details offer data and never fall back to JSON-LD.

    Other stores, in order: bot wall (no signal), the page saying the product is
    unavailable, JSON-LD availability, then the store's buy button.
    """
    rules = retailer_rules(url)
    text = html.lower()
    if any(marker in text for marker in rules.get("blocked", [])):
        return None, None, "blocked"
    if any(marker in text for marker in rules.get("out", [])):
        return False, None, "text"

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
    if any(re.search(pattern, text) for pattern in rules.get("in", [])):
        return True, None, "text"
    return None, None, "none"


MAC_NOTIFICATION = ('on run argv\n'
                    'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"\n'
                    'end run')


def notify_mac(title, message, url, priority):
    """Show a macOS notification; an urgent alert also opens the page in the default
    browser. Text is passed as osascript arguments, never spliced into the script."""
    try:
        done = subprocess.run(["osascript", "-e", MAC_NOTIFICATION, title, message],
                              capture_output=True, text=True, timeout=15)
        if done.returncode != 0:
            print(f"mac notification failed: {done.stderr.strip()}")
            return False
        if priority == "urgent":
            opened = subprocess.run(["open", url], capture_output=True, text=True, timeout=15)
            if opened.returncode != 0:
                print(f"mac notification shown, but could not open {url}: {opened.stderr.strip()}")
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"mac notification failed: {exc}")
        return False


def notify(title, message, url, priority="urgent", tags="video_game"):
    """Send one alert through ALERT_CHANNEL. Returns True on success; never raises, so
    one failed alert does not stop the scan. ntfy retries once on HTTP 429."""
    if ALERT_CHANNEL == "mac":
        return notify_mac(title, message, url, priority)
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


def load_state(path):
    """Read state; a missing or corrupt file (a run killed mid-write) starts fresh, and
    a key of the wrong type is dropped rather than crashing every later run."""
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f"state file unreadable, starting fresh: {exc}")
        return {}
    if not isinstance(state, dict):
        print("state file is not an object, starting fresh")
        return {}
    expected = {"products": dict, "blind_runs": int}
    for key, kind in expected.items():
        if key in state and not isinstance(state[key], kind):
            print(f"state key {key!r} has the wrong type, resetting it")
            del state[key]
    return state


def save_state(path, state):
    """Write state atomically: a temp file in the same folder, then rename."""
    fd, tmp = tempfile.mkstemp(dir=path.parent or ".", prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def alert_due(previous, now):
    """previous is False (not alerted), True (alerted, legacy) or the epoch of the last alert."""
    if not previous:
        return True
    if REALERT_HOURS <= 0:
        return False
    last = previous if isinstance(previous, (int, float)) and not isinstance(previous, bool) else 0
    return now - last >= REALERT_HOURS * 3600


def main():
    if ALERT_CHANNEL not in ALERT_CHANNELS:
        sys.exit(f"Unknown ALERT_CHANNEL {ALERT_CHANNEL!r}; use one of {', '.join(ALERT_CHANNELS)}.")
    if "--test" in sys.argv:
        sent = notify("PS5 scanner test", "Alerts are working.", "https://ntfy.sh",
                      priority="default", tags="white_check_mark")
        print("test alert sent" if sent else "test alert FAILED")

    state = load_state(STATE_FILE)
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

        in_stock, price, source = read_offer(html, url)
        observe = not alerts_enabled(url)
        print(f"{stamp} {name}: http={status} bytes={len(html)} signal={source} "
              f"in_stock={in_stock} price={price}{' (observe only)' if observe else ''}")
        if in_stock is None or observe:
            time.sleep(2)
            continue
        readable += 1

        buyable = in_stock and (price is None or price <= MAX_PRICE)
        previous = products.get(name, False)
        recorded = previous if buyable else False
        now = time.time()
        if buyable and alert_due(previous, now):
            price_txt = f"EUR {price:.2f}" if price is not None else "price unknown"
            hint = " Tap to open." if ALERT_CHANNEL == "ntfy" else ""
            sent = notify("PS5 in stock", f"{name} at {price_txt}.{hint}", url)
            # A failed alert is not recorded, so the next run alerts again.
            recorded = now if sent else (previous or False)
            print(f"{stamp} {name}: {'ALERT SENT' if sent else 'ALERT FAILED, retry next run'}")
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

    save_state(STATE_FILE, state)


if __name__ == "__main__":
    main()
