# ps5-scanner

Checks PS5 product pages at Worten and other Portuguese and Spanish retailers and pushes an ntfy alert to the phone when one becomes buyable at or below EUR 700.

## Where it runs

- **Claude cloud scheduled task (current):** hourly, the minimum interval for cloud scheduled tasks. Worten answers these runs with HTTP 200 (verified 2026-11-28).
- **GitHub Actions (`.github/workflows/scan.yml`, disabled):** Worten (Cloudflare) returns HTTP 403 to GitHub runners for every product (observed 2026-11-28), so the workflow is kept disabled. It needs the repository secret `NTFY_TOPIC`.

Run locally: `NTFY_TOPIC=<topic> python3 ps5_scanner.py --test`. Tests: `python3 -m unittest discover -s tests`.

## How stock is read

- Worten pages: the main product's offer in the page's Nuxt data (`__NUXT_DATA__`, query `/worten-api/products/details`), field `stock.is_in_stock` and price `price.final`. Add-on offers (controllers, games) are ignored.
- Worten's JSON-LD is not used: it reports `InStock` even when the product cannot be bought online (observed 2026-11-28 on all four pages). The "Acompanhar disponibilidade" text is not used either: it is present on every page as a template label.
- Other retailers (Fnac, Continente, PcComponentes, PlayStation Direct, Amazon.es), per `RETAILERS` in `ps5_scanner.py`, in order: a bot wall or captcha (no signal), the page saying the product is unavailable, schema.org JSON-LD `availability`, then the store's buy button.
- New retailers start in observe mode (`"verified": False`): each run logs their result with `(observe only)`, but they never push and do not count as readable for the blind check. Their wording comes from search snippets, not raw HTML; switch a retailer to `True` only after checking its rules against live pages.
- Darty has no Portuguese store. Radio Popular is not covered yet (no product URL found).

## Reading the log

- `signal=worten`, `signal=jsonld` or `signal=text`: detection works; the line shows `in_stock` and `price`.
- `signal=blocked`: the store showed a bot wall or captcha to the runner.
- `signal=none`: the page gives no flag (on Worten, the offer data has moved); that product is not being monitored.
- `HTTP 403`: the store blocks the runner's IP.
- `ntfy push failed: HTTP 429`: ntfy rate limit; the scanner retries once after 10 s and carries on.

## Behaviour

- With a carried `state.json` (GitHub Actions cache), alerts fire only on a change from unavailable to buyable, and one "scanner is blind" push is sent after 6 unreadable runs in a row.
- Without it (cloud scheduled task), every run that finds a product buyable alerts again, so an in-stock product pushes once an hour until bought. The cloud task sets `BLIND_RUNS=1`, so every run with no readable page sends a "scanner is blind" push.
- A push that fails is not recorded as sent, so the next run alerts again.
- Stop after buying: disable the cloud scheduled task at https://claude.ai/code/routines.
