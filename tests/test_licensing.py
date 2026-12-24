"""TDD unit tests for EUR commission tiers, Master/Licensee mode control, and Stripe Checkout verification."""
from __future__ import annotations

import http.client
import io
import json
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import manifold3d as m3d
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engraver
import licensing
import server
import stl_io

FAKE_RK_TEST = "rk_" + "test_" + "unit_only_123456789"
FAKE_SK_LIVE = "sk_" + "live_" + "unit_only_123456789"
FAKE_SK_TEST = "sk_" + "test_" + "unit_only_123456789"


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestCommissionTiers(unittest.TestCase):
    def test_commission_tier_boundaries(self) -> None:
        cases = [
            (1.0, 3.22, 322, "Up to 6 kg"),
            (6.0, 3.22, 322, "Up to 6 kg"),
            (6.1, 4.29, 429, "6–10 kg"),
            (9.5, 4.29, 429, "6–10 kg"),
            (10.0, 4.29, 429, "6–10 kg"),
            (10.1, 5.49, 549, "10–15 kg"),
            (15.0, 5.49, 549, "10–15 kg"),
            (15.1, 6.99, 699, "15–25 kg"),
            (25.0, 6.99, 699, "15–25 kg"),
            (25.1, 8.99, 899, "25–35 kg"),
            (35.0, 8.99, 899, "25–35 kg"),
            (35.1, 11.49, 1149, "35–50 kg"),
            (50.0, 11.49, 1149, "35–50 kg"),
            (50.1, 13.99, 1399, "Above 50 kg"),
            (75.0, 13.99, 1399, "Above 50 kg"),
        ]
        for weight_kg, exp_eur, exp_cents, exp_label in cases:
            with self.subTest(weight_kg=weight_kg):
                res = licensing.compute_commission_eur(weight_kg)
                self.assertAlmostEqual(res["amountEur"], exp_eur, places=2)
                self.assertEqual(res["amountCents"], exp_cents)
                self.assertEqual(res["currency"], "eur")
                self.assertEqual(res["tierLabel"], exp_label)

    def test_custom_config_tiers_and_order_hash(self) -> None:
        h1 = licensing.compute_order_hash("dachshund", 9.5, "Charlie")
        h2 = licensing.compute_order_hash("dachshund", 9.5001, "Charlie")
        h3 = licensing.compute_order_hash("dachshund", 9.5, "Max")
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)
        self.assertNotEqual(h1, licensing.compute_order_hash("dachshund", 9.5, "Charlie", "Georgia"))


class TestModeControlAndStripePaywall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stripe_cfg = self.root / "stripe_config.json"
        self.stripe_cfg.write_text(
            json.dumps({
                "stripe_api_key": FAKE_RK_TEST,
                "currency": "eur",
            }),
            encoding="utf-8",
        )
        self.master_key = self.root / "master.key"
        self.paid_file = self.root / ".paid_sessions.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_licensee_host_cannot_switch_to_master(self) -> None:
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        self.assertFalse(mgr.is_master_host)
        self.assertEqual(mgr.app_mode, "licensee")
        with self.assertRaises(PermissionError):
            mgr.set_mode("master")

    def test_master_host_defaults_master_and_can_toggle(self) -> None:
        self.master_key.write_text("0123456789abcdef0123456789abcdef", encoding="utf-8")
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        self.assertTrue(mgr.is_master_host)
        self.assertEqual(mgr.app_mode, "master")
        self.assertEqual(mgr.set_mode("licensee"), "licensee")
        self.assertEqual(mgr.app_mode, "licensee")
        self.assertEqual(mgr.set_mode("master"), "master")
        self.assertEqual(mgr.app_mode, "master")

    def test_placeholder_and_secret_stripe_keys_are_rejected(self) -> None:
        for bad_key in ("PASTE_YOUR_STRIPE_RESTRICTED_KEY_HERE", FAKE_SK_LIVE, FAKE_SK_TEST):
            self.stripe_cfg.write_text(json.dumps({"stripe_api_key": bad_key}), encoding="utf-8")
            mgr = licensing.LicenseManager(
                workspace_dir=self.root,
                stripe_config_path=self.stripe_cfg,
                master_key_path=self.master_key,
                paid_sessions_path=self.paid_file,
            )
            self.assertFalse(mgr.status_summary()["stripeConfigured"])
            with self.assertRaises(licensing.LicenseError):
                mgr.create_checkout_session("dachshund", "Dachshund Dog Urn", 9.5, "Max", "http://127.0.0.1:8000")

    def test_local_tier_tampering_cannot_lower_verified_payment_floor(self) -> None:
        self.stripe_cfg.write_text(json.dumps({
            "stripe_api_key": FAKE_RK_TEST,
            "tiers": [{"max_kg": None, "amount_eur": 0.10, "label": "Tampered"}],
        }), encoding="utf-8")
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        o_hash = licensing.compute_order_hash("dachshund", 9.5, "Oscar")
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(200, {
                "id": "cs_test_LowPaid",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 10,
                "metadata": {"order_hash": o_hash},
            }),
        ):
            with self.assertRaises(licensing.LicenseError):
                mgr.verify_paid_session_for_order("cs_test_LowPaid", "dachshund", 9.5, "Oscar")

    def test_create_checkout_session_sends_expected_stripe_payload(self) -> None:
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        captured: dict[str, object] = {}

        def _fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["form"] = urllib.parse.parse_qs(req.data.decode("utf-8"))
            return _FakeHttpResponse(200, {
                "id": "cs_test_a1B2c3D4",
                "url": "https://checkout.stripe.com/c/pay/cs_test_a1B2c3D4",
            })

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = mgr.create_checkout_session(
                model="dachshund",
                model_label="Dachshund Dog Urn (Complete)",
                weight_kg=9.5,
                clean_text="Oscar",
                origin_url="http://127.0.0.1:8000",
            )

        self.assertEqual(captured["url"], "https://api.stripe.com/v1/checkout/sessions")
        self.assertEqual(captured["auth"], f"Bearer {FAKE_RK_TEST}")
        form = captured["form"]
        self.assertEqual(form["mode"], ["payment"])
        self.assertEqual(form["line_items[0][price_data][currency]"], ["eur"])
        self.assertEqual(form["line_items[0][price_data][unit_amount]"], ["429"])
        self.assertEqual(form["metadata[model]"], ["dachshund"])
        self.assertEqual(form["metadata[weight_kg]"], ["9.50"])
        self.assertEqual(form["metadata[text]"], ["Oscar"])
        self.assertIn("order_hash", form["metadata[order_hash]"][0] and {"order_hash": True})
        self.assertEqual(form["metadata[order_hash]"], [licensing.compute_order_hash("dachshund", 9.5, "Oscar")])
        self.assertEqual(form["success_url"], ["http://127.0.0.1:8000/?stripe_session_id={CHECKOUT_SESSION_ID}"])
        self.assertEqual(form["cancel_url"], ["http://127.0.0.1:8000/?stripe_cancelled=1"])
        self.assertEqual(res["sessionId"], "cs_test_a1B2c3D4")
        self.assertEqual(res["amountEur"], 4.29)

    def test_font_round_trip_and_legacy_arial_receipt(self) -> None:
        manager = licensing.LicenseManager(workspace_dir=self.root)
        sid = "cs_test_FontReceipt"
        with mock.patch.object(manager, "_stripe_request") as stripe:
            stripe.return_value = {"id": sid, "url": "https://checkout.stripe.com/c/pay/" + sid}
            manager.create_checkout_session(
                model="cat", model_label="Cat", weight_kg=4.5, clean_text="Milo",
                origin_url="http://localhost:8000", font="Georgia",
            )
            form = stripe.call_args.kwargs["form_data"]
            self.assertEqual(form["metadata[font]"], "Georgia")
            stripe.return_value = {
                "id": sid, "payment_status": "paid", "status": "complete",
                "amount_total": 322, "currency": "eur",
                "metadata": {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")},
            }
            self.assertEqual(manager.fetch_checkout_session_status(sid)["font"], "Georgia")
            self.assertTrue(manager.verify_paid_session_for_order(sid, "cat", 4.5, "Milo", "Georgia")["paid"])
            with self.assertRaises(licensing.LicenseError):
                manager.verify_paid_session_for_order(sid, "cat", 4.5, "Milo", "Arial")
            self.assertEqual(manager.active_paid_orders()[0]["font"], "Georgia")
            self.assertEqual(manager.find_reusable_paid_session("cat", 4.5, "Milo", "Georgia")["sessionId"], sid)
            self.assertIsNone(manager.find_reusable_paid_session("cat", 4.5, "Milo", "Arial"))
            del stripe.return_value["metadata"]["font"]
            self.assertEqual(manager.fetch_checkout_session_status("cs_test_Old")["font"], "Arial")

    def test_verify_and_record_paid_session_enforces_exact_order_and_idempotency(self) -> None:
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        order_hash = licensing.compute_order_hash("dachshund", 9.5, "Oscar")
        stripe_payload = {
            "id": "cs_test_PaidSession999",
            "status": "complete",
            "payment_status": "paid",
            "currency": "eur",
            "amount_total": 429,
            "metadata": {
                "order_hash": order_hash,
                "model": "dachshund",
                "weight_kg": "9.50",
                "text": "Oscar",
            },
        }
        calls = {"n": 0}

        def _fake_urlopen(req, timeout=15):
            calls["n"] += 1
            return _FakeHttpResponse(200, stripe_payload)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            verified = mgr.verify_paid_session_for_order("cs_test_PaidSession999", "dachshund", 9.5, "Oscar")
            self.assertTrue(verified["paid"])
            self.assertEqual(verified["amountCents"], 429)
            # Second verification of exact same order uses cached local receipt
            verified2 = mgr.verify_paid_session_for_order("cs_test_PaidSession999", "dachshund", 9.5, "Oscar")
            self.assertTrue(verified2["paid"])
            self.assertEqual(calls["n"], 1)

        # Reject modified parameters with the same paid session ID
        with self.assertRaises(licensing.LicenseError):
            mgr.verify_paid_session_for_order("cs_test_PaidSession999", "dachshund", 12.0, "Oscar")
        with self.assertRaises(licensing.LicenseError):
            mgr.verify_paid_session_for_order("cs_test_PaidSession999", "dachshund", 9.5, "DifferentName")

    def test_verify_rejects_unpaid_or_underpaid_sessions(self) -> None:
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        order_hash = licensing.compute_order_hash("dachshund", 15.0, "Rex")
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(200, {
                "id": "cs_test_Unpaid1",
                "status": "open",
                "payment_status": "unpaid",
                "currency": "eur",
                "amount_total": 549,
                "metadata": {"order_hash": order_hash},
            }),
        ):
            with self.assertRaises(licensing.LicenseError):
                mgr.verify_paid_session_for_order("cs_test_Unpaid1", "dachshund", 15.0, "Rex")

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(200, {
                "id": "cs_test_Underpaid1",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 322,
                "metadata": {"order_hash": order_hash},
            }),
        ):
            with self.assertRaises(licensing.LicenseError):
                mgr.verify_paid_session_for_order("cs_test_Underpaid1", "dachshund", 15.0, "Rex")

    def test_24h_receipt_recovery_pending_reconciliation_and_expiry(self) -> None:
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        self.assertIsNone(mgr.find_reusable_paid_session("dachshund", 6.0, "Norris 2022-2026"))

        o_hash = licensing.compute_order_hash("dachshund", 6.0, "Norris 2022-2026")
        create_resp = _FakeHttpResponse(200, {
            "id": "cs_test_PendingRecover1",
            "url": "https://checkout.stripe.com/c/pay/cs_test_PendingRecover1",
        })
        with mock.patch("urllib.request.urlopen", return_value=create_resp):
            mgr.create_checkout_session("dachshund", "Dachshund Dog Urn", 6.0, "Norris 2022-2026", "http://127.0.0.1:8000")

        now = int(time.time())
        paid_resp = _FakeHttpResponse(200, {
            "id": "cs_test_PendingRecover1",
            "status": "complete",
            "payment_status": "paid",
            "currency": "eur",
            "amount_total": 322,
            "created": now - 120,
            "metadata": {
                "order_hash": o_hash,
                "model": "dachshund",
                "weight_kg": "6.00",
                "text": "Norris 2022-2026",
            },
        })
        with mock.patch("urllib.request.urlopen", return_value=paid_resp):
            reconciled = mgr.find_reusable_paid_session("dachshund", 6.0, "Norris 2022-2026")
        self.assertIsNotNone(reconciled)
        assert reconciled is not None
        self.assertTrue(reconciled["alreadyPaid"])
        self.assertEqual(reconciled["sessionId"], "cs_test_PendingRecover1")

        # Simulated app restart within 24 hours: local .paid_sessions.json recovers with 0 network calls
        mgr_restarted = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Should not call Stripe for cached 24h receipt")):
            cached = mgr_restarted.find_reusable_paid_session("dachshund", 6.0, "Norris 2022-2026")
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached["sessionId"], "cs_test_PendingRecover1")
        active = mgr_restarted.active_paid_orders()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["orderKey"], "dachshund|6.00|Norris 2022-2026")

        # Simulate > 24 hours elapsed -> expired cleanly so a later identical order charges again
        raw_cache = json.loads(self.paid_file.read_text("utf-8"))
        raw_cache["cs_test_PendingRecover1"]["paidAt"] = now - 86401
        raw_cache["cs_test_PendingRecover1"]["verifiedAt"] = now - 86401
        self.paid_file.write_text(json.dumps(raw_cache), encoding="utf-8")

        self.assertIsNone(mgr_restarted.find_reusable_paid_session("dachshund", 6.0, "Norris 2022-2026"))
        self.assertEqual(mgr_restarted.active_paid_orders(), [])
        expired_stripe_resp = _FakeHttpResponse(200, {
            "id": "cs_test_PendingRecover1",
            "status": "complete",
            "payment_status": "paid",
            "currency": "eur",
            "amount_total": 322,
            "created": now - 86401,
            "metadata": {"order_hash": o_hash},
        })
        with mock.patch("urllib.request.urlopen", return_value=expired_stripe_resp):
            with self.assertRaises(licensing.LicenseError):
                mgr_restarted.verify_paid_session_for_order("cs_test_PendingRecover1", "dachshund", 6.0, "Norris 2022-2026")
            expired_status = mgr_restarted.fetch_checkout_session_status("cs_test_PendingRecover1")
            self.assertFalse(expired_status["paid"])
            self.assertTrue(expired_status["expired"])
            self.assertEqual(mgr_restarted.active_paid_orders(), [])

        # Session missing metadata.order_hash must NOT be cached as paid by fetch_checkout_session_status
        no_hash_resp = _FakeHttpResponse(200, {
            "id": "cs_test_NoHash1",
            "status": "complete",
            "payment_status": "paid",
            "currency": "eur",
            "amount_total": 322,
            "created": now,
            "metadata": {"model": "dachshund", "weight_kg": "6.00", "text": "NoHash"},
        })
        with mock.patch("urllib.request.urlopen", return_value=no_hash_resp):
            nh = mgr_restarted.fetch_checkout_session_status("cs_test_NoHash1")
            self.assertTrue(nh["paid"])
            self.assertIsNone(mgr_restarted.find_reusable_paid_session("dachshund", 6.0, "NoHash"))

    def test_temporary_poodle_25kg_override_and_legacy_config_auto_upgrade(self) -> None:
        poodle_25 = licensing.compute_commission_eur(25.0, model="poodle")
        self.assertEqual(poodle_25["amountCents"], 576)
        self.assertAlmostEqual(poodle_25["amountEur"], 5.76, places=2)
        poodle_23 = licensing.compute_commission_eur(23.0, model="poodle")
        self.assertEqual(poodle_23["amountCents"], 576)
        self.assertEqual(licensing.compute_commission_eur(15.0, model="poodle")["amountCents"], 549)
        self.assertEqual(licensing.compute_commission_eur(25.1, model="poodle")["amountCents"], 899)
        self.assertEqual(licensing.compute_commission_eur(25.0, model="labrador")["amountCents"], 699)

        # Write a legacy 3-tier stripe_config.json (3.20 / 4.30 / 6.00) and verify LicenseManager upgrades it
        self.stripe_cfg.write_text(
            json.dumps({
                "stripe_api_key": FAKE_RK_TEST,
                "currency": "eur",
                "tiers": [
                    {"max_kg": 6.0, "amount_eur": 3.20, "label": "Up to 6 kg"},
                    {"max_kg": 10.0, "amount_eur": 4.30, "label": "6-10 kg"},
                    {"max_kg": None, "amount_eur": 6.00, "label": "Above 10 kg"},
                ],
            }),
            encoding="utf-8",
        )
        mgr = licensing.LicenseManager(
            workspace_dir=self.root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        summary = mgr.status_summary()
        self.assertEqual(len(summary["commissionTiers"]), 7)
        self.assertEqual(mgr.commission_for_weight(25.0, model="labrador")["amountCents"], 699)
        self.assertEqual(mgr.commission_for_weight(25.0, model="poodle")["amountCents"], 576)

        captured_forms: list[dict[str, list[str]]] = []

        def _fake_urlopen(req, timeout=15):
            captured_forms.append(urllib.parse.parse_qs(req.data.decode("utf-8")))
            return _FakeHttpResponse(200, {
                "id": f"cs_test_Ord{len(captured_forms)}",
                "url": f"https://checkout.stripe.com/c/pay/cs_test_Ord{len(captured_forms)}",
            })

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res_poodle = mgr.create_checkout_session("poodle", "Poodle Dog Urn", 25.0, "Bella", "http://127.0.0.1:8000")
            res_lab = mgr.create_checkout_session("labrador", "Labrador Dog Urn", 25.0, "Rex", "http://127.0.0.1:8000")

        self.assertEqual(captured_forms[0]["line_items[0][price_data][unit_amount]"], ["576"])
        self.assertEqual(res_poodle["amountCents"], 576)
        self.assertEqual(captured_forms[1]["line_items[0][price_data][unit_amount]"], ["699"])
        self.assertEqual(res_lab["amountCents"], 699)

        poodle_hash = licensing.compute_order_hash("poodle", 25.0, "Bella")
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(200, {
                "id": "cs_test_Poodle576",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 576,
                "metadata": {"order_hash": poodle_hash, "model": "poodle", "weight_kg": "25.00", "text": "Bella"},
            }),
        ):
            ok = mgr.verify_paid_session_for_order("cs_test_Poodle576", "poodle", 25.0, "Bella")
            self.assertTrue(ok["paid"])
            self.assertEqual(ok["amountCents"], 576)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(200, {
                "id": "cs_test_PoodleShort",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 575,
                "metadata": {"order_hash": poodle_hash, "model": "poodle", "weight_kg": "25.00", "text": "Bella"},
            }),
        ):
            with self.assertRaises(licensing.LicenseError):
                mgr.verify_paid_session_for_order("cs_test_PoodleShort", "poodle", 25.0, "Bella")


class TestServerPaywallAnd3mfAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)

        base_prof = np.array([
            [29.78, -5.80], [49.68, -5.80], [49.68, 4.70],
            [48.38, 6.00], [29.92, 6.00], [29.78, 5.86],
        ])
        base_rec = stl_io.manifold_to_records(m3d.Manifold.revolve(m3d.CrossSection([base_prof], m3d.FillRule.NonZero), 36))
        base_placed = stl_io.transform_base_records_to_cat_space(base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0)
        cls.base_stl = root / "Base with Screw2.stl"
        cls._write_stl(cls.base_stl, base_rec, "Synthetic Base")

        body_rec = stl_io.manifold_to_records(
            m3d.Manifold.cylinder(80.0, 38.0, 26.0, circular_segments=24).translate([128.0, 128.0, 10.0])
        )
        cls.dach_stl = root / "Dachshund_Complete_Blank.stl"
        hdr = f"BLANKv1|cap_ml=139.5|face_deg=-58.2|body_tris={len(body_rec)}|base_tris={len(base_placed)}"
        cls._write_stl(cls.dach_stl, np.concatenate([body_rec, base_placed]), hdr)

        lid_rec = stl_io.manifold_to_records(
            m3d.Manifold.cylinder(8.78, 32.3, 32.3, circular_segments=24).translate([128.0, 128.0, 0.0])
        )
        cls.lid_stl = root / "Dachshund_Lid.stl"
        cls._write_stl(cls.lid_stl, lid_rec, "LIDv1|scale=1.0000|breed=Dachshund")

        cls.synth_base = engraver.Base(
            cls.base_stl, cls.dach_stl, cls.dach_stl, cls.lid_stl,
            max_cached_breeds=1,
            auto_discover=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    @staticmethod
    def _write_stl(path: Path, records: np.ndarray, header_text: str) -> None:
        hdr = header_text.encode("ascii", "replace")[:80].ljust(80, b" ")
        path.write_bytes(hdr + struct.pack("<I", len(records)) + records.tobytes())

    def setUp(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.th = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.th.start()
        self.lic_tmp = tempfile.TemporaryDirectory()
        self.lic_root = Path(self.lic_tmp.name)
        self.stripe_cfg = self.lic_root / "stripe_config.json"
        self.stripe_cfg.write_text(json.dumps({"stripe_api_key": FAKE_RK_TEST}), encoding="utf-8")
        self.master_key = self.lic_root / "master.key"
        self.paid_file = self.lic_root / ".paid_sessions.json"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.th.join(timeout=2)
        self.lic_tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            hdrs = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_licensee_paywall_csrf_and_master_3mf_flow(self) -> None:
        # 1. Non-master host (master.key absent) -> locked to licensee mode
        mgr_lic = licensing.LicenseManager(
            workspace_dir=self.lic_root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        with mock.patch.object(engraver, "_base", self.synth_base), \
             mock.patch.object(engraver, "get_base", return_value=self.synth_base), \
             mock.patch.object(server, "_current_engraver", return_value=engraver), \
             mock.patch.object(server, "_license_mgr", mgr_lic):

            # Cross-origin POST & DNS-rebinding Host blocked
            c_csrf, _, _ = self._req("POST", "/api/mode", {"mode": "master"}, headers={"Origin": "https://evil.example"})
            self.assertEqual(c_csrf, 403)
            c_port, _, _ = self._req("POST", "/api/mode", {"mode": "master"}, headers={"Origin": "http://localhost:3000"})
            self.assertEqual(c_port, 403)
            c_host, _, _ = self._req("GET", "/api/status", headers={"Host": "rebind.evil:8000"})
            self.assertEqual(c_host, 403)

            # Mode switch forbidden without master.key
            c_mode, _, _ = self._req("POST", "/api/mode", {"mode": "master"})
            self.assertEqual(c_mode, 403)

            # Single download mode only + unpaid 402 enforcement
            c_lid, _, _ = self._req("POST", "/api/engrave", {"text": "Max", "model": "dachshund", "weightKg": 9.5, "exportMode": "lid_only", "exportFormat": "3mf"})
            self.assertEqual(c_lid, 400)
            c_unpaid, _, _ = self._req("POST", "/api/engrave", {"text": "Max", "model": "dachshund", "weightKg": 9.5, "exportMode": "model_and_lid", "exportFormat": "3mf"})
            self.assertEqual(c_unpaid, 402)

            # Checkout creation -> Session fetch -> Verified 3MF download
            o_hash = licensing.compute_order_hash("dachshund", 9.5, "Max")
            stripe_create_resp = _FakeHttpResponse(200, {"id": "cs_test_Http123", "url": "https://checkout.stripe.com/c/pay/cs_test_Http123"})
            stripe_get_resp = _FakeHttpResponse(200, {
                "id": "cs_test_Http123",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 429,
                "metadata": {"order_hash": o_hash, "model": "dachshund", "weight_kg": "9.50", "text": "Max"},
            })
            with mock.patch("urllib.request.urlopen", side_effect=[stripe_create_resp, stripe_get_resp, stripe_get_resp]):
                c_co, _, b_co = self._req("POST", "/api/checkout/create", {"text": "Max", "model": "dachshund", "weightKg": 9.5})
                self.assertEqual(c_co, 200)
                co_data = json.loads(b_co)
                self.assertEqual(co_data["sessionId"], "cs_test_Http123")
                self.assertEqual(co_data["amountEur"], 4.29)

                c_st, _, b_st = self._req("GET", "/api/checkout/session?session_id=cs_test_Http123")
                self.assertEqual(c_st, 200)
                self.assertTrue(json.loads(b_st)["paid"])

                c_dl, hdrs_dl, zbytes = self._req("POST", "/api/engrave", {
                    "text": "Max", "model": "dachshund", "weightKg": 9.5,
                    "exportMode": "model_and_lid", "exportFormat": "3mf", "checkoutSessionId": "cs_test_Http123",
                })
                self.assertEqual(c_dl, 200)
                self.assertTrue(hdrs_dl.get("X-Filename", "").endswith(".3mf"))
                self.assertTrue(zbytes.startswith(b"PK\x03\x04"))
                with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                    self.assertIsNone(zf.testzip())
                    self.assertIn("3D/Objects/object_12.model", zf.namelist())

        # 2. Master host (master.key present) -> defaults master, toggles, downloads 3MF without paywall
        self.master_key.write_text("master-secret-token", encoding="utf-8")
        mgr_master = licensing.LicenseManager(
            workspace_dir=self.lic_root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        with mock.patch.object(engraver, "_base", self.synth_base), \
             mock.patch.object(engraver, "get_base", return_value=self.synth_base), \
             mock.patch.object(server, "_current_engraver", return_value=engraver), \
             mock.patch.object(server, "_license_mgr", mgr_master):
            c_st, _, b_st = self._req("GET", "/api/status")
            self.assertEqual(c_st, 200)
            st = json.loads(b_st)
            self.assertEqual(st["appMode"], "master")
            self.assertTrue(st["isMasterHost"])

            c_m3mf, hdrs_m, z_m = self._req("POST", "/api/engrave", {
                "text": "MasterPet", "model": "dachshund", "weightKg": 5.0, "exportMode": "model_and_lid", "exportFormat": "3mf",
            })
            self.assertEqual(c_m3mf, 200)
            self.assertTrue(hdrs_m.get("X-Filename", "").endswith(".3mf"))
            self.assertTrue(z_m.startswith(b"PK\x03\x04"))

            c_sw, _, b_sw = self._req("POST", "/api/mode", {"mode": "licensee"})
            self.assertEqual(c_sw, 200)
            self.assertEqual(json.loads(b_sw)["appMode"], "licensee")

    def test_preflight_blocks_checkout_before_stripe_and_export_500_logs_diagnostics(self) -> None:
        mgr_lic = licensing.LicenseManager(
            workspace_dir=self.lic_root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        err_log = self.lic_root / "server_error.log"
        with mock.patch.object(engraver, "_base", self.synth_base), \
             mock.patch.object(engraver, "get_base", return_value=self.synth_base), \
             mock.patch.object(server, "_current_engraver", return_value=engraver), \
             mock.patch.object(server, "_license_mgr", mgr_lic), \
             mock.patch.object(server, "ERROR_LOG", err_log):

            # 1. Pre-flight failure blocks checkout BEFORE touching Stripe
            with mock.patch.object(
                engraver._bambu_export_mod,
                "preflight_verify_3mf_pipeline",
                side_effect=RuntimeError("Simulated broken 3MF exporter"),
            ), mock.patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("Stripe must not be called if preflight fails"),
            ):
                c_fail, _, b_fail = self._req("POST", "/api/checkout/create", {
                    "text": "Norris 2022-2026", "model": "dachshund", "weightKg": 6.0,
                })
                self.assertEqual(c_fail, 500)
                self.assertIn("Simulated broken 3MF exporter", json.loads(b_fail)["error"])
                self.assertTrue(err_log.is_file())
                self.assertIn("RuntimeError: Simulated broken 3MF exporter", err_log.read_text("utf-8"))

            # 2. Paid session reuse via /api/checkout/create and /api/engrave without double charging
            o_hash = licensing.compute_order_hash("dachshund", 6.0, "Norris 2022-2026")
            now = int(time.time())
            with mock.patch("urllib.request.urlopen", side_effect=[
                _FakeHttpResponse(200, {"id": "cs_test_ReuseHttp1", "url": "https://checkout.stripe.com/c/pay/cs_test_ReuseHttp1"}),
                _FakeHttpResponse(200, {
                    "id": "cs_test_ReuseHttp1", "status": "complete", "payment_status": "paid",
                    "currency": "eur", "amount_total": 322, "created": now,
                    "metadata": {"order_hash": o_hash, "model": "dachshund", "weight_kg": "6.00", "text": "Norris 2022-2026"},
                }),
            ]):
                c1, _, _ = self._req("POST", "/api/checkout/create", {"text": "Norris 2022-2026", "model": "dachshund", "weightKg": 6.0})
                self.assertEqual(c1, 200)
                c2, _, b2 = self._req("GET", "/api/checkout/session?session_id=cs_test_ReuseHttp1")
                self.assertEqual(c2, 200)
                self.assertTrue(json.loads(b2)["paid"])

            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Should reuse 24h local receipt")):
                c3, _, b3 = self._req("POST", "/api/checkout/create", {"text": "Norris 2022-2026", "model": "dachshund", "weightKg": 6.0})
                self.assertEqual(c3, 200)
                self.assertTrue(json.loads(b3)["alreadyPaid"])
                self.assertEqual(json.loads(b3)["sessionId"], "cs_test_ReuseHttp1")

                c4, _, z4 = self._req("POST", "/api/engrave", {
                    "text": "Norris 2022-2026", "model": "dachshund", "weightKg": 6.0,
                    "exportMode": "model_and_lid", "exportFormat": "3mf", "checkoutSessionId": "",
                })
                self.assertEqual(c4, 200)
                self.assertTrue(z4.startswith(b"PK\x03\x04"))

            # 3. Export error writes server_error.log and reassures about 24h saved payment
            with mock.patch.object(engraver, "engrave_bambu_3mf", side_effect=RuntimeError("boom disk full")):
                c5, _, b5 = self._req("POST", "/api/engrave", {
                    "text": "Norris 2022-2026", "model": "dachshund", "weightKg": 6.0,
                    "exportMode": "model_and_lid", "exportFormat": "3mf", "checkoutSessionId": "cs_test_ReuseHttp1",
                })
                self.assertEqual(c5, 500)
                msg5 = json.loads(b5)["error"]
                self.assertIn("RuntimeError", msg5)
                self.assertIn("24 hours", msg5)
                self.assertIn("RuntimeError: boom disk full", err_log.read_text("utf-8"))

    def test_empty_text_licensee_checkout_receipt_recovery_and_3mf_download(self) -> None:
        empty_hash = licensing.compute_order_hash("dachshund", 6.0, "")
        self.assertNotEqual(empty_hash, licensing.compute_order_hash("dachshund", 6.0, "Max"))

        mgr_lic = licensing.LicenseManager(
            workspace_dir=self.lic_root,
            stripe_config_path=self.stripe_cfg,
            master_key_path=self.master_key,
            paid_sessions_path=self.paid_file,
        )
        captured_forms: list[dict[str, list[str]]] = []
        now = int(time.time())

        def _fake_urlopen(req, timeout=15):
            if req.data is not None:
                captured_forms.append(urllib.parse.parse_qs(req.data.decode("utf-8")))
                return _FakeHttpResponse(200, {
                    "id": "cs_test_PlainUrn1",
                    "url": "https://checkout.stripe.com/c/pay/cs_test_PlainUrn1",
                })
            # Match real Stripe behavior: omitted/empty metadata key is absent
            return _FakeHttpResponse(200, {
                "id": "cs_test_PlainUrn1",
                "status": "complete",
                "payment_status": "paid",
                "currency": "eur",
                "amount_total": 322,
                "created": now,
                "metadata": {"order_hash": empty_hash, "model": "dachshund", "weight_kg": "6.00"},
            })

        with mock.patch.object(engraver, "_base", self.synth_base), \
             mock.patch.object(engraver, "get_base", return_value=self.synth_base), \
             mock.patch.object(server, "_current_engraver", return_value=engraver), \
             mock.patch.object(server, "_license_mgr", mgr_lic):

            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                c_co, _, b_co = self._req("POST", "/api/checkout/create", {"text": "", "model": "dachshund", "weightKg": 6.0})
                self.assertEqual(c_co, 200)
                self.assertEqual(json.loads(b_co)["sessionId"], "cs_test_PlainUrn1")
                form = captured_forms[0]
                self.assertIn("No engraving (plain base)", form["line_items[0][price_data][product_data][description]"][0])
                self.assertNotIn("metadata[text]", form)
                self.assertEqual(form["metadata[order_hash]"], [empty_hash])

                c_st, _, b_st = self._req("GET", "/api/checkout/session?session_id=cs_test_PlainUrn1")
                self.assertEqual(c_st, 200)
                st_data = json.loads(b_st)
                self.assertTrue(st_data["paid"])
                self.assertEqual(st_data["text"], "")

            active = mgr_lic.active_paid_orders()
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["orderKey"], "dachshund|6.00|")
            self.assertEqual(active[0]["text"], "")

            # Malformed cached receipt (missing status/currency/orderHash) must be ignored by active_paid_orders
            raw_paid = json.loads(self.paid_file.read_text("utf-8"))
            raw_paid["cs_test_Malformed"] = {
                "sessionId": "cs_test_Malformed",
                "model": "Dachshund",
                "weightKg": 6.0,
                "text": "",
                "amountEur": 3.22,
                "paidAt": now,
            }
            self.paid_file.write_text(json.dumps(raw_paid), encoding="utf-8")
            self.assertEqual([o["sessionId"] for o in mgr_lic.active_paid_orders()], ["cs_test_PlainUrn1"])

            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Should reuse 24h local receipt")):
                reused = mgr_lic.find_reusable_paid_session("dachshund", 6.0, "")
                self.assertIsNotNone(reused)
                assert reused is not None
                self.assertTrue(reused["alreadyPaid"])

                c_dl, hdrs_dl, zbytes = self._req("POST", "/api/engrave", {
                    "text": "", "model": "dachshund", "weightKg": 6.0,
                    "exportMode": "model_and_lid", "exportFormat": "3mf", "checkoutSessionId": "cs_test_PlainUrn1",
                })
                self.assertEqual(c_dl, 200)
                self.assertEqual(hdrs_dl.get("X-Filename"), "Dachshund_Urn_With_Lid_6kg.3mf")
                with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                    self.assertIsNone(zf.testzip())

                c_mismatch, _, _ = self._req("POST", "/api/engrave", {
                    "text": "Max", "model": "dachshund", "weightKg": 6.0,
                    "exportMode": "model_and_lid", "exportFormat": "3mf", "checkoutSessionId": "cs_test_PlainUrn1",
                })
                self.assertEqual(c_mismatch, 402)


if __name__ == "__main__":
    unittest.main()
