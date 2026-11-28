# ps5-scanner

Checks Worten PS5 product pages from GitHub Actions and pushes an ntfy alert to the phone when one becomes buyable at or below EUR 700.

## Setup

1. Repository secret `NTFY_TOPIC`: the ntfy topic subscribed in the phone app.
2. Actions tab: run `ps5-scanner` manually once with "Send a test push" ticked. The phone should buzz, and the log should show one line per product.

## Reading the log

- `signal=jsonld` or `signal=embedded`: the page publishes a stock flag; detection works.
- `signal=none`: the page gives no flag; that product cannot be monitored as configured.
- `HTTP 403`: the store blocks GitHub's cloud IPs. Observed on the first run (2026-11-28): Worten (Cloudflare) returned 403 to the runner for all four products, while the same request from a home connection returned 200.

## Behaviour

- Schedule: every 15 minutes, best effort. GitHub can delay scheduled runs.
- Alerts fire only on a change from unavailable to buyable, so one restock gives one push.
- If no page is readable for 6 runs in a row, one "scanner is blind" push is sent.
- Stop: disable the workflow in the Actions tab after buying.
- GitHub pauses scheduled workflows in public repos after 60 days without repo activity.
