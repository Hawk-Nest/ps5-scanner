"""Tests for read_offer and notify. Run: python -m unittest discover -s tests"""
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ps5_scanner  # noqa: E402


class Reactive:
    def __init__(self, value):
        self.value = value


def devalue(root):
    """Encode plain data the way Nuxt 3 writes __NUXT_DATA__: a flat array of indexed nodes."""
    data = []

    def add(value):
        index = len(data)
        data.append(None)
        if isinstance(value, Reactive):
            data[index] = ["Reactive", add(value.value)]
        elif isinstance(value, dict):
            data[index] = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            data[index] = [add(item) for item in value]
        else:
            data[index] = value
        return index

    add(root)
    return data


def offer(final, in_stock):
    return {"price": {"original": final, "final": final}, "stock": {"is_in_stock": in_stock}}


def worten_page(main_offers, addon_offers=(), jsonld_availability="http://schema.org/InStock"):
    payload = {
        "vueQuery": Reactive({"queries": [{
            "queryHash": '["/worten-api/products/details",{"query":{"id":["X"]}}]',
            "state": Reactive({"data": {"offersData": {"offers": list(main_offers)}}}),
        }]}),
        "recommendations": [{"productDetails": {"offersData": {"offers": list(addon_offers)}}}],
    }
    jsonld = json.dumps({"@type": "Product", "offers": {"availability": jsonld_availability,
                                                        "price": "499.99"}})
    return (f'<script type="application/ld+json">{jsonld}</script>'
            f'<script type="application/json" id="__NUXT_DATA__">{json.dumps(devalue(payload))}</script>')


class ReadOfferTest(unittest.TestCase):
    def test_out_of_stock_main_offer_wins_over_jsonld_instock(self):
        html = worten_page([offer("499.99", False)])
        self.assertEqual(ps5_scanner.read_offer(html), (False, 499.99, "worten"))

    def test_in_stock_addons_do_not_make_the_console_buyable(self):
        html = worten_page([offer("499.99", False)], addon_offers=[offer("14.99", True)])
        self.assertEqual(ps5_scanner.read_offer(html), (False, 499.99, "worten"))

    def test_in_stock_main_offer_is_buyable(self):
        html = worten_page([offer("522.47", True)])
        self.assertEqual(ps5_scanner.read_offer(html), (True, 522.47, "worten"))

    def test_price_comes_from_the_cheapest_in_stock_offer(self):
        html = worten_page([offer("449.99", False), offer("899.00", True), offer("650.00", True)])
        self.assertEqual(ps5_scanner.read_offer(html), (True, 650.0, "worten"))

    def test_worten_page_without_offer_data_is_blind_not_jsonld(self):
        html = ('<script type="application/ld+json">{"availability": "InStock"}</script>'
                '<script type="application/json" id="__NUXT_DATA__">[{"other": 1}, 2]</script>')
        self.assertEqual(ps5_scanner.read_offer(html), (None, None, "none"))

    def test_non_nuxt_page_falls_back_to_jsonld(self):
        html = '<script type="application/ld+json">{"availability": "https://schema.org/OutOfStock", "price": "549"}</script>'
        self.assertEqual(ps5_scanner.read_offer(html), (False, 549.0, "jsonld"))

    def test_empty_offer_list_is_out_of_stock(self):
        self.assertEqual(ps5_scanner.read_offer(worten_page([])), (False, None, "worten"))

    def test_page_with_no_signal(self):
        self.assertEqual(ps5_scanner.read_offer("<html></html>"), (None, None, "none"))

    def test_malformed_nuxt_json_is_ignored(self):
        html = '<script type="application/json" id="__NUXT_DATA__">[{broken</script>'
        self.assertEqual(ps5_scanner.read_offer(html), (None, None, "none"))


FNAC = "https://www.fnac.pt/Consola/a1"
AMAZON = "https://www.amazon.es/dp/X"


class RetailerRulesTest(unittest.TestCase):
    def test_visible_unavailable_text_beats_jsonld_instock(self):
        html = ('<script type="application/ld+json">{"availability": "https://schema.org/InStock"}</script>'
                '<p>Stock esgotado em fnac.pt</p>')
        self.assertEqual(ps5_scanner.read_offer(html, FNAC), (False, None, "text"))

    def test_jsonld_used_when_no_unavailable_text(self):
        html = '<script type="application/ld+json">{"availability": "https://schema.org/InStock", "price": "549.99"}</script>'
        self.assertEqual(ps5_scanner.read_offer(html, FNAC), (True, 549.99, "jsonld"))

    def test_buy_button_used_only_as_last_resort(self):
        self.assertEqual(ps5_scanner.read_offer("<button> Adicionar ao cesto </button>", FNAC),
                         (True, None, "text"))

    def test_captcha_page_is_unreadable(self):
        html = '<form action="/errors/validateCaptcha"><input id="add-to-cart-button"></form>'
        self.assertEqual(ps5_scanner.read_offer(html, AMAZON), (None, None, "blocked"))

    def test_rules_do_not_leak_to_other_stores(self):
        self.assertEqual(ps5_scanner.read_offer("<p>Stock esgotado em fnac.pt</p>", "https://example.test/p"),
                         (None, None, "none"))

    def test_unverified_retailers_are_observe_only(self):
        self.assertFalse(ps5_scanner.alerts_enabled(FNAC))
        self.assertTrue(ps5_scanner.alerts_enabled("https://www.worten.pt/produtos/x"))
        self.assertTrue(ps5_scanner.alerts_enabled("https://example.test/p"))

    def test_every_product_url_is_worten_or_a_listed_retailer(self):
        for name, url in ps5_scanner.PRODUCTS.items():
            host = ps5_scanner.urlparse(url).netloc
            self.assertTrue(host.endswith("worten.pt") or ps5_scanner.retailer_rules(url), name)


class NotifyTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ps5_scanner, "NTFY_TOPIC", "topic")
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def http_error(code):
        return urllib.error.HTTPError("https://ntfy.sh/topic", code, "error", {}, io.BytesIO())

    def test_retries_once_on_429_then_succeeds(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.http_error(429), mock.MagicMock()]) as urlopen, \
             mock.patch("time.sleep") as sleep:
            self.assertTrue(ps5_scanner.notify("t", "m", "u"))
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()

    def test_returns_false_instead_of_raising(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.http_error(429), self.http_error(429)]), \
             mock.patch("time.sleep"):
            self.assertFalse(ps5_scanner.notify("t", "m", "u"))
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertFalse(ps5_scanner.notify("t", "m", "u"))

    def test_no_topic_skips_push(self):
        with mock.patch.object(ps5_scanner, "NTFY_TOPIC", ""), mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(ps5_scanner.notify("t", "m", "u"))
        urlopen.assert_not_called()


class MacNotifyTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ps5_scanner, "ALERT_CHANNEL", "mac")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_urgent_alert_shows_notification_and_opens_page_without_ntfy(self):
        done = mock.MagicMock(returncode=0)
        with mock.patch("subprocess.run", return_value=done) as run, \
             mock.patch("urllib.request.urlopen") as urlopen:
            self.assertTrue(ps5_scanner.notify("PS5 in stock", "Worten at EUR 599.99", "https://shop.test/p"))
        urlopen.assert_not_called()
        notification, opener = (c.args[0] for c in run.call_args_list)
        self.assertEqual(notification[0], "osascript")
        self.assertEqual(notification[-2:], ["PS5 in stock", "Worten at EUR 599.99"])
        self.assertEqual(opener, ["open", "https://shop.test/p"])

    def test_non_urgent_alert_does_not_open_page(self):
        with mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=0)) as run:
            self.assertTrue(ps5_scanner.notify("t", "m", "https://x.test", priority="default"))
        self.assertEqual(run.call_count, 1)

    def test_osascript_failure_returns_false(self):
        with mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=1, stderr="boom")):
            self.assertFalse(ps5_scanner.notify("t", "m", "u"))

    def test_missing_osascript_returns_false_instead_of_raising(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("osascript")):
            self.assertFalse(ps5_scanner.notify("t", "m", "u"))

    def test_failed_browser_open_is_logged_but_notification_counts(self):
        results = [mock.MagicMock(returncode=0), mock.MagicMock(returncode=1, stderr="no browser")]
        with mock.patch("subprocess.run", side_effect=results), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertTrue(ps5_scanner.notify("t", "m", "https://x.test"))
        self.assertIn("could not open", out.getvalue())

    def test_unknown_channel_stops_the_run(self):
        with mock.patch.object(ps5_scanner, "ALERT_CHANNEL", "mc"), \
             mock.patch.object(sys, "argv", ["ps5_scanner.py"]):
            with self.assertRaises(SystemExit):
                ps5_scanner.main()


class StateFileTest(unittest.TestCase):
    def test_corrupt_state_starts_fresh_instead_of_crashing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            state_file.write_text('{"products": {"Wor')
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(ps5_scanner.load_state(state_file), {})

    def test_save_is_atomic_and_leaves_no_temp_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            ps5_scanner.save_state(state_file, {"products": {"A": True}})
            self.assertEqual(ps5_scanner.load_state(state_file), {"products": {"A": True}})
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["state.json"])

    def test_wrong_shape_state_is_repaired(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            state_file.write_text('{"products": [], "blind_runs": "x"}')
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(ps5_scanner.load_state(state_file), {})


class MainTest(unittest.TestCase):
    def test_realert_after_window_while_still_in_stock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with mock.patch.object(ps5_scanner, "REALERT_HOURS", 6), mock.patch("time.time", return_value=100_000):
                state_file.write_text(json.dumps({"products": {"Console": 100_000 - 3600}}))
                self.assertEqual(self.run_main(state_file, notify_result=True).call_count, 0)
                self.assertEqual(json.loads(state_file.read_text())["products"]["Console"], 100_000 - 3600)
                state_file.write_text(json.dumps({"products": {"Console": 100_000 - 7 * 3600}}))
                self.assertEqual(self.run_main(state_file, notify_result=True).call_count, 1)
                self.assertEqual(json.loads(state_file.read_text())["products"]["Console"], 100_000)

    def test_no_realert_when_window_is_off(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            state_file.write_text(json.dumps({"products": {"Console": True}}))
            with mock.patch.object(ps5_scanner, "REALERT_HOURS", 0):
                self.assertEqual(self.run_main(state_file, notify_result=True).call_count, 0)

    def run_main(self, state_file, notify_result):
        page = worten_page([offer("499.99", True)])
        with mock.patch.object(ps5_scanner, "STATE_FILE", state_file), \
             mock.patch.object(ps5_scanner, "PRODUCTS", {"Console": "https://example.test/p"}), \
             mock.patch.object(ps5_scanner, "fetch", return_value=(200, page)), \
             mock.patch.object(ps5_scanner, "notify", return_value=notify_result) as notify, \
             mock.patch("time.sleep"), mock.patch.object(sys, "argv", ["ps5_scanner.py"]), \
             mock.patch("sys.stdout", new_callable=io.StringIO):
            ps5_scanner.main()
        return notify

    def test_failed_alert_is_retried_next_run(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            self.run_main(state_file, notify_result=False)
            self.assertFalse(json.loads(state_file.read_text())["products"]["Console"])
            self.assertEqual(self.run_main(state_file, notify_result=True).call_count, 1)
            self.assertTrue(json.loads(state_file.read_text())["products"]["Console"])
            self.assertEqual(self.run_main(state_file, notify_result=True).call_count, 0)

    def test_observe_mode_never_alerts_and_does_not_count_as_readable(self):
        import tempfile
        page = '<script type="application/ld+json">{"availability": "https://schema.org/InStock", "price": "499"}</script>'
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with mock.patch.object(ps5_scanner, "STATE_FILE", state_file), \
                 mock.patch.object(ps5_scanner, "PRODUCTS", {"Fnac": FNAC}), \
                 mock.patch.object(ps5_scanner, "fetch", return_value=(200, page)), \
                 mock.patch.object(ps5_scanner, "BLIND_RUNS", 99), \
                 mock.patch.object(ps5_scanner, "notify", return_value=True) as notify, \
                 mock.patch("time.sleep"), mock.patch.object(sys, "argv", ["ps5_scanner.py"]), \
                 mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                ps5_scanner.main()
            notify.assert_not_called()
            self.assertIn("(observe only)", out.getvalue())
            state = json.loads(state_file.read_text())
            self.assertNotIn("Fnac", state["products"])
            self.assertEqual(state["blind_runs"], 1)


if __name__ == "__main__":
    unittest.main()
