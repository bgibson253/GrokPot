"""Frozen Backend preflight contract, without importing Backend or making calls."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import doctor
import preflight_check


def healthy():
    return {"ok": True, "offline": True, "tiers": [
        {"tier": tier, "spec": "mock:example", "ok": True,
         "credential_available": True, "model_known": True,
         "pricing": {"input_per_m": 0, "output_per_m": 0, "source": "catalog"},
         "route": {"requested": "mock:example", "economy_fallback": False,
                   "candidates": [], "eligible_specs": ["mock:example"]}}
        for tier in doctor.TIERS]}


class PreflightContractTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(doctor, "environment", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def snapshot(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preflight.json"
            path.write_text(json.dumps(data))
            with mock.patch.object(preflight_check.request, "build_opener", side_effect=AssertionError("network forbidden")), contextlib.redirect_stdout(io.StringIO()) as output:
                code = doctor.main(["--preflight", str(path)])
        return code, output.getvalue()

    def test_zero_prices_are_known_and_credentials_remain_unverified(self):
        code, output = self.snapshot(healthy())
        self.assertEqual(code, 0)
        self.assertIn("input 0, output 0", output)
        self.assertIn("credential validity, credit and availability remain unverified", output)
        self.assertIn("no provider calls", output)

    def test_unknown_prices_and_model_are_incomplete(self):
        data = healthy()
        data["tiers"][0].update(model_known=False, pricing={"input_per_m": None, "output_per_m": None, "source": "unknown"})
        code, output = self.snapshot(data)
        self.assertEqual(code, 3)
        self.assertIn("null prices are not treated as free", output)
        self.assertIn("absent from the cached catalog", output)

    def test_ineligible_and_invalid_routes_fail_without_raw_error(self):
        for invalid in (False, True):
            data = healthy()
            data["ok"] = False
            data["tiers"][0]["ok"] = False
            if invalid:
                data["tiers"][0].update(pricing=None, route=None, error="hidden-key")
            code, output = self.snapshot(data)
            self.assertEqual(code, 2)
            self.assertNotIn("hidden-key", output)

    def test_malformed_contracts_never_pass_or_throw(self):
        variants = [[], {}, dict(healthy(), offline=False), dict(healthy(), tiers=[]),
                    dict(healthy(), ok=False), dict(healthy(), tiers=healthy()["tiers"][:-1])]
        for value in (True, -1, float("nan"), float("inf"), 10 ** 1000, "hidden-price"):
            data = healthy()
            data["tiers"][0]["pricing"]["input_per_m"] = value
            variants.append(data)
        for field, value in (("tier", []), ("ok", 1), ("pricing", []), ("route", None)):
            data = healthy()
            data["tiers"][0][field] = value
            variants.append(data)
        data = healthy()
        data["tiers"].append(copy.deepcopy(data["tiers"][0]))
        variants.append(data)
        for data in variants:
            with self.subTest(data=data):
                self.assertEqual(preflight_check.inspect(data)[0][0], 5)

    def test_explicit_fetch_uses_only_get_preflight_with_no_proxy_or_redirect(self):
        with mock.patch.object(preflight_check.request, "build_opener") as opener, mock.patch.object(preflight_check.request, "ProxyHandler", wraps=preflight_check.request.ProxyHandler) as proxy, mock.patch.dict(os.environ, {"AGENTDESK_DOCTOR_API_TOKEN": "private-token"}), contextlib.redirect_stdout(io.StringIO()) as output:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(healthy()).encode()
            self.assertEqual(doctor.main(["--backend-preflight", "--api-url", "http://127.0.0.1:8765"]), 0)
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.full_url, "http://127.0.0.1:8765/api/models/preflight")
            self.assertIsNone(req.data)
            self.assertEqual(req.get_header("Authorization"), "Bearer private-token")
            proxy.assert_called_once_with({})
            self.assertIs(opener.call_args.args[1], preflight_check.NoRedirect)
        self.assertIsNone(preflight_check.NoRedirect().redirect_request(None, None, None, None, None, None))
        self.assertNotIn("private-token", output.getvalue())

    def test_fetch_auth_transport_redirect_and_size_fail_closed(self):
        for error, expected in ((HTTPError("test", 401, "hidden", {}, None), 2),
                                (HTTPError("test", 302, "hidden", {}, None), 5),
                                (TimeoutError(), 5)):
            with mock.patch.object(preflight_check.request, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                data, failure = preflight_check.fetch("http://127.0.0.1:8765", 1)
                self.assertIsNone(data)
                self.assertEqual(failure[0], expected)
                self.assertNotIn("hidden", str(failure))
        with mock.patch.object(preflight_check.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b"x" * (preflight_check.MAX_RESPONSE + 1)
            self.assertEqual(preflight_check.fetch("http://127.0.0.1:8765", 1)[1][0], 5)

    def test_invalid_scope_or_url_is_rejected_before_network(self):
        options = (("--backend-preflight",),
                   ("--backend-preflight", "--api-url", "https://remote.example:8765"),
                   ("--backend-preflight", "--api-url", "http://127.0.0.1:8765/path"),
                   ("--preflight", "unused", "--api-url", "http://127.0.0.1:8765"),
                   ("--backend-preflight", "--config", "unused"),
                   ("--backend-preflight", "--probe"),
                   ("--backend-preflight", "--environment-only"))
        with mock.patch.object(preflight_check.request, "build_opener", side_effect=AssertionError("network forbidden")):
            for args in options:
                with self.subTest(args=args), self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                    doctor.main(list(args))
                self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
