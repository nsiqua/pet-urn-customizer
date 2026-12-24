"""Licensing, EUR Commission tiers, Master/Licensee mode gate, and Stripe Checkout paywall."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

WORKSPACE_DIR = Path(__file__).resolve().parent
DEFAULT_TIERS: list[dict[str, Any]] = [
    {"max_kg": 6.0, "amount_eur": 3.22, "label": "Up to 6 kg"},
    {"max_kg": 10.0, "amount_eur": 4.29, "label": "6–10 kg"},
    {"max_kg": 15.0, "amount_eur": 5.49, "label": "10–15 kg"},
    {"max_kg": 25.0, "amount_eur": 6.99, "label": "15–25 kg"},
    {"max_kg": 35.0, "amount_eur": 8.99, "label": "25–35 kg"},
    {"max_kg": 50.0, "amount_eur": 11.49, "label": "35–50 kg"},
    {"max_kg": None, "amount_eur": 13.99, "label": "Above 50 kg"},
]
# Temporary one-off override for pre-update Etsy sale (remove after Licensee completes the 25 kg Poodle order)
TEMPORARY_MODEL_OVERRIDES: list[dict[str, Any]] = [
    {"model": "poodle", "min_kg": 15.01, "max_kg": 25.0, "amount_eur": 5.76, "label": "15–25 kg (Temp Poodle Promo)"},
]
_TIER_PROBE_WEIGHTS: tuple[float, ...] = (1.0, 6.0, 10.0, 15.0, 25.0, 35.0, 50.0, 65.0)
_VALID_KEY_PREFIXES = ("rk_live_", "rk_test_")
_SESSION_ID_RE = re.compile(r"^cs_(?:test|live)_[A-Za-z0-9]+$")
_MAX_PENDING_ORDERS = 256
_RECEIPT_TTL_SECONDS = 86400


class LicenseError(ValueError):
    """Raised when licensing configuration or Stripe payment verification fails."""


def compute_commission_eur(
    weight_kg: float,
    tiers: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Return EUR commission amount, integer cents, currency, and tier label for `(weight_kg, model)`."""
    w = round(float(weight_kg), 2)
    model_norm = re.sub(r"[^a-z0-9]+", "_", str(model or "").lower()).strip("_")
    chosen: dict[str, Any] | None = None
    if model_norm:
        for ov in TEMPORARY_MODEL_OVERRIDES:
            if model_norm == ov["model"] and (float(ov["min_kg"]) - 1e-9) <= w <= (float(ov["max_kg"]) + 1e-9):
                chosen = ov
                break
    if chosen is None:
        active_tiers = tiers or DEFAULT_TIERS
        chosen = active_tiers[-1]
        for tier in active_tiers:
            limit = tier.get("max_kg")
            if limit is None or w <= float(limit) + 1e-9:
                chosen = tier
                break
    eur = round(float(chosen["amount_eur"]), 2)
    return {
        "amountEur": eur,
        "amountCents": int(round(eur * 100)),
        "currency": "eur",
        "tierLabel": str(chosen["label"]),
    }


def compute_order_hash(model: str, weight_kg: float, clean_text: str, font: str = "Arial") -> str:
    """Compute a deterministic SHA-256 fingerprint binding a Stripe payment to `(model, weight, text)`."""
    canonical = f"{str(model).strip().lower()}|{round(float(weight_kg), 2):.2f}|{clean_text.strip()}"
    if font != "Arial":  # Preserve existing Arial receipts.
        canonical = f"font:{font}|{canonical}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_valid_stripe_key(key: str) -> bool:
    k = (key or "").strip()
    return any(k.startswith(pfx) for pfx in _VALID_KEY_PREFIXES) and "PASTE_YOUR_" not in k and len(k) > 16


def _entry_timestamp(rec: dict[str, Any]) -> int:
    for field in ("paidAt", "verifiedAt", "createdAt"):
        val = rec.get(field)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return 0


def _parse_paid_at(data: dict[str, Any], now_ts: int) -> int:
    raw = data.get("created")
    if raw is None:
        return now_ts
    try:
        ts = int(raw)
    except (TypeError, ValueError) as exc:
        raise LicenseError("Invalid Stripe session timestamp.") from exc
    if ts <= 0:
        raise LicenseError("Invalid Stripe session timestamp.")
    return ts


class LicenseManager:
    """Manages Master/Licensee mode locking, Stripe Checkout creation, and local payment verification."""

    def __init__(
        self,
        workspace_dir: Path = WORKSPACE_DIR,
        stripe_config_path: Path | None = None,
        master_key_path: Path | None = None,
        paid_sessions_path: Path | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.stripe_config_path = stripe_config_path or (self.workspace_dir / "stripe_config.json")
        self.master_key_path = master_key_path or (self.workspace_dir / "master.key")
        self.paid_sessions_path = paid_sessions_path or (self.workspace_dir / ".paid_sessions.json")
        self._lock = threading.Lock()
        self.is_master_host = self._has_master_key()
        self._app_mode = "master" if self.is_master_host else "licensee"
        self._pending_orders: dict[str, dict[str, Any]] = {}

    def _has_master_key(self) -> bool:
        try:
            return self.master_key_path.is_file() and bool(self.master_key_path.read_text("utf-8").strip())
        except OSError:
            return False

    @property
    def app_mode(self) -> str:
        with self._lock:
            return "master" if (self.is_master_host and self._app_mode == "master") else "licensee"

    def set_mode(self, mode: str) -> str:
        """Toggle between `'master'` and `'licensee'` on an authorized Master host only."""
        target = str(mode or "").strip().lower()
        if target not in ("master", "licensee"):
            raise LicenseError("Mode must be 'master' or 'licensee'.")
        if not self._has_master_key():
            raise PermissionError("Master mode is restricted to the authorized master workstation.")
        with self._lock:
            self.is_master_host = True
            self._app_mode = target
            return self._app_mode

    def _load_stripe_config(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {"stripe_api_key": "", "currency": "eur", "tiers": DEFAULT_TIERS}
        if self.stripe_config_path.is_file():
            try:
                loaded = json.loads(self.stripe_config_path.read_text("utf-8-sig"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        env_key = os.environ.get("STRIPE_API_KEY", "").strip()
        if env_key:
            cfg["stripe_api_key"] = env_key
        return cfg

    def _require_stripe_key(self) -> tuple[str, dict[str, Any]]:
        cfg = self._load_stripe_config()
        key = str(cfg.get("stripe_api_key", "")).strip()
        if not _is_valid_stripe_key(key):
            raise LicenseError(
                "Stripe API key is not configured yet. Add your Stripe restricted key (rk_live_ or rk_test_) "
                "to stripe_config.json and retry."
            )
        return key, cfg

    @staticmethod
    def _resolve_effective_tiers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
        """Auto-upgrade legacy or under-priced `stripe_config.json` tiers to `DEFAULT_TIERS`."""
        raw = cfg.get("tiers")
        if not isinstance(raw, list) or not raw:
            return [dict(t) for t in DEFAULT_TIERS]
        try:
            for probe_w in _TIER_PROBE_WEIGHTS:
                if compute_commission_eur(probe_w, raw)["amountCents"] < compute_commission_eur(probe_w, DEFAULT_TIERS)["amountCents"]:
                    return [dict(t) for t in DEFAULT_TIERS]
        except (TypeError, ValueError, KeyError, AttributeError):
            return [dict(t) for t in DEFAULT_TIERS]
        return raw

    def commission_for_weight(self, weight_kg: float, model: str | None = None) -> dict[str, Any]:
        cfg = self._load_stripe_config()
        tiers = self._resolve_effective_tiers(cfg)
        return compute_commission_eur(weight_kg, tiers, model=model)

    def status_summary(self) -> dict[str, Any]:
        cfg = self._load_stripe_config()
        key = str(cfg.get("stripe_api_key", "")).strip()
        tiers = self._resolve_effective_tiers(cfg)
        return {
            "appMode": self.app_mode,
            "isMasterHost": self._has_master_key(),
            "stripeConfigured": _is_valid_stripe_key(key),
            "stripeTestMode": key.startswith("rk_test_"),
            "currency": "eur",
            "commissionTiers": tiers,
            "commissionOverrides": [dict(ov) for ov in TEMPORARY_MODEL_OVERRIDES],
            "activePaidOrders": self.active_paid_orders(),
        }

    def _load_paid_cache(self) -> dict[str, dict[str, Any]]:
        if not self.paid_sessions_path.is_file():
            return {}
        try:
            data = json.loads(self.paid_sessions_path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _prune_expired_cache(cache: dict[str, dict[str, Any]], now_ts: int) -> bool:
        expired = [
            sid for sid, rec in cache.items()
            if not isinstance(rec, dict) or _entry_timestamp(rec) <= 0 or (now_ts - _entry_timestamp(rec)) > _RECEIPT_TTL_SECONDS
        ]
        for sid in expired:
            del cache[sid]
        return bool(expired)

    def _save_paid_cache(self, cache: dict[str, dict[str, Any]]) -> None:
        tmp = self.paid_sessions_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        os.replace(tmp, self.paid_sessions_path)

    def _stripe_request(self, path: str, key: str, form_data: dict[str, str] | None = None) -> dict[str, Any]:
        url = f"https://api.stripe.com{path}"
        encoded = urllib.parse.urlencode(form_data).encode("utf-8") if form_data is not None else None
        req = urllib.request.Request(url, data=encoded, method="POST" if encoded is not None else "GET")
        req.add_header("Authorization", f"Bearer {key}")
        if encoded is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            msg = f"Stripe Checkout request rejected (HTTP {exc.code})."
            try:
                err_body = json.loads(exc.read().decode("utf-8"))
                err_code = str(err_body.get("error", {}).get("code") or "")
                if err_code:
                    msg = f"Stripe Checkout error ({err_code}, HTTP {exc.code})."
            except Exception:
                pass
            raise LicenseError(msg) from exc
        except (OSError, ValueError) as exc:
            raise LicenseError("Could not reach Stripe Checkout. Check your internet connection and retry.") from exc

    def create_checkout_session(
        self,
        model: str,
        model_label: str,
        weight_kg: float,
        clean_text: str,
        origin_url: str,
        font: str = "Arial",
    ) -> dict[str, Any]:
        """Create a Stripe Hosted Checkout Session for the exact EUR commission & order."""
        key, cfg = self._require_stripe_key()
        tiers = self._resolve_effective_tiers(cfg)
        comm = compute_commission_eur(weight_kg, tiers, model=model)
        order_hash = compute_order_hash(model, weight_kg, clean_text, font)
        origin = origin_url.rstrip("/")

        engrave_desc = f'Engraving: "{clean_text}"' if clean_text else "No engraving (plain base)"
        payload = {
            "mode": "payment",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": "eur",
            "line_items[0][price_data][unit_amount]": str(comm["amountCents"]),
            "line_items[0][price_data][product_data][name]": f"Pet Urn License — {model_label}",
            "line_items[0][price_data][product_data][description]": (
                f'{engrave_desc} · Weight: {float(weight_kg):g} kg ({comm["tierLabel"]})'
            ),
            "metadata[order_hash]": order_hash,
            "metadata[model]": model,
            "metadata[weight_kg]": f"{round(float(weight_kg), 2):.2f}",
            "metadata[font]": font,
            "success_url": f"{origin}/?stripe_session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{origin}/?stripe_cancelled=1",
        }
        if clean_text:
            payload["metadata[text]"] = clean_text
        data = self._stripe_request("/v1/checkout/sessions", key, form_data=payload)
        session_id = str(data.get("id") or "")
        checkout_url = str(data.get("url") or "")
        if not session_id or not checkout_url:
            raise LicenseError("Stripe did not return a valid Checkout Session URL.")

        now_ts = int(time.time())
        with self._lock:
            while len(self._pending_orders) >= _MAX_PENDING_ORDERS:
                self._pending_orders.pop(next(iter(self._pending_orders)))
            self._pending_orders[session_id] = {
                "model": model,
                "weightKg": round(float(weight_kg), 2),
                "text": clean_text,
                "font": font,
                "orderHash": order_hash,
                **comm,
            }
            cache = self._load_paid_cache()
            self._prune_expired_cache(cache, now_ts)
            cache[session_id] = {
                "status": "pending",
                "sessionId": session_id,
                "orderHash": order_hash,
                "model": model,
                "weightKg": round(float(weight_kg), 2),
                "text": clean_text,
                "font": font,
                "amountCents": int(comm["amountCents"]),
                "amountEur": float(comm["amountEur"]),
                "currency": "eur",
                "createdAt": now_ts,
            }
            self._save_paid_cache(cache)
        return {
            "sessionId": session_id,
            "checkoutUrl": checkout_url,
            **comm,
        }

    def fetch_checkout_session_status(self, session_id: str) -> dict[str, Any]:
        """Fetch a Checkout Session status & metadata from Stripe after redirect."""
        sid = str(session_id or "").strip()
        if not _SESSION_ID_RE.match(sid):
            raise LicenseError("Invalid Stripe session ID.")
        key, _ = self._require_stripe_key()
        data = self._stripe_request(f"/v1/checkout/sessions/{urllib.parse.quote(sid)}", key)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        paid = data.get("payment_status") == "paid" and data.get("status") in (None, "complete")
        with self._lock:
            pending = dict(self._pending_orders.get(sid, {}))
        model = str(meta.get("model") or pending.get("model") or "")
        text = str(meta.get("text") or pending.get("text") or "")
        font = meta.get("font") or pending.get("font") or "Arial"
        raw_w = meta.get("weight_kg") or pending.get("weightKg") or 4.5
        try:
            weight_kg = round(float(raw_w), 2)
            amt_cents = int(data.get("amount_total") or 0)
        except (TypeError, ValueError) as exc:
            raise LicenseError("Invalid Stripe Checkout session numeric fields.") from exc
        now_ts = int(time.time())
        paid_at = _parse_paid_at(data, now_ts)
        expires_at_ms = (paid_at + _RECEIPT_TTL_SECONDS) * 1000
        expired = bool(paid and (now_ts - paid_at) > _RECEIPT_TTL_SECONDS)
        if expired:
            paid = False
        currency = str(data.get("currency") or "eur").lower()
        if paid and model and currency == "eur":
            expected_hash = compute_order_hash(model, weight_kg, text, font)
            meta_hash = str(meta.get("order_hash") or "")
            comm_cents = int(self.commission_for_weight(weight_kg, model=model)["amountCents"])
            floor_cents = int(compute_commission_eur(weight_kg, DEFAULT_TIERS, model=model)["amountCents"])
            req_cents = max(comm_cents, floor_cents)
            if meta_hash and hmac.compare_digest(meta_hash, expected_hash) and amt_cents >= req_cents:
                with self._lock:
                    cache = self._load_paid_cache()
                    self._prune_expired_cache(cache, now_ts)
                    cache[sid] = {
                        "status": "paid",
                        "sessionId": sid,
                        "orderHash": expected_hash,
                        "model": model,
                        "weightKg": weight_kg,
                        "text": text,
                        "font": font,
                        "amountCents": amt_cents,
                        "amountEur": round(amt_cents / 100.0, 2),
                        "currency": "eur",
                        "paidAt": paid_at,
                        "verifiedAt": now_ts,
                    }
                    self._save_paid_cache(cache)
        return {
            "sessionId": sid,
            "paid": bool(paid),
            "expired": expired,
            "expiresAtMs": expires_at_ms,
            "model": model,
            "weightKg": weight_kg,
            "text": text,
            "font": font,
            "amountCents": amt_cents,
            "amountEur": round(amt_cents / 100.0, 2),
            "currency": currency,
        }

    def active_paid_orders(self) -> list[dict[str, Any]]:
        """Return unexpired (<24h) paid receipts persisted locally for UI & reload recovery."""
        now_ts = int(time.time())
        with self._lock:
            cache = self._load_paid_cache()
            if self._prune_expired_cache(cache, now_ts):
                self._save_paid_cache(cache)
            out: list[tuple[int, dict[str, Any]]] = []
            for sid, rec in cache.items():
                if (
                    not isinstance(rec, dict)
                    or str(rec.get("status") or "") != "paid"
                    or str(rec.get("currency") or "").lower() != "eur"
                    or not str(rec.get("orderHash") or "").strip()
                ):
                    continue
                m = str(rec.get("model") or "").strip().lower()
                t = " ".join(str(rec.get("text") or "").split())
                if not m:
                    continue
                try:
                    w = round(float(rec.get("weightKg") or 4.5), 2)
                    amt_eur = float(rec.get("amountEur") or 0.0)
                except (TypeError, ValueError):
                    continue
                paid_ts = _entry_timestamp(rec)
                out.append((paid_ts, {
                    "sessionId": str(rec.get("sessionId") or sid),
                    "model": m,
                    "weightKg": w,
                    "text": t,
                    "font": rec.get("font") or "Arial",
                    "orderKey": f"{m}|{w:.2f}|{t}",
                    "amountEur": amt_eur,
                    "expiresAtMs": (paid_ts + _RECEIPT_TTL_SECONDS) * 1000,
                }))
        out.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in out]

    def find_reusable_paid_session(self, model: str, weight_kg: float, clean_text: str, font: str = "Arial") -> dict[str, Any] | None:
        """Return an active (<24h) paid receipt for `(model, weight_kg, clean_text)`, reconciling pending checkouts."""
        comm = self.commission_for_weight(weight_kg, model=model)
        floor_comm = compute_commission_eur(weight_kg, DEFAULT_TIERS, model=model)
        required_cents = max(int(comm["amountCents"]), int(floor_comm["amountCents"]))
        expected_hash = compute_order_hash(model, weight_kg, clean_text, font)
        now_ts = int(time.time())
        pending_sids: list[tuple[int, str]] = []
        with self._lock:
            cache = self._load_paid_cache()
            if self._prune_expired_cache(cache, now_ts):
                self._save_paid_cache(cache)
            for sid, rec in cache.items():
                if not isinstance(rec, dict):
                    continue
                if not hmac.compare_digest(str(rec.get("orderHash", "")), expected_hash):
                    continue
                ts = _entry_timestamp(rec)
                if ts <= 0 or (now_ts - ts) > _RECEIPT_TTL_SECONDS:
                    continue
                status = str(rec.get("status") or "paid")
                if (
                    status == "paid"
                    and int(rec.get("amountCents", 0)) >= required_cents
                    and str(rec.get("currency", "")).lower() == "eur"
                ):
                    return {"alreadyPaid": True, "expiresAtMs": (ts + _RECEIPT_TTL_SECONDS) * 1000, **rec}
                if status == "pending":
                    pending_sids.append((ts, str(rec.get("sessionId") or sid)))

        for _, sid in sorted(pending_sids, key=lambda pair: pair[0], reverse=True)[:5]:
            try:
                verified = self.verify_paid_session_for_order(sid, model, weight_kg, clean_text, font)
                return {"alreadyPaid": True, **verified}
            except LicenseError:
                continue
        return None

    def verify_paid_session_for_order(
        self,
        session_id: str,
        model: str,
        weight_kg: float,
        clean_text: str,
        font: str = "Arial",
    ) -> dict[str, Any]:
        """Verify Stripe Checkout payment is complete, un-tampered, <24h old, and bound to `(model, weight_kg, clean_text)`."""
        sid = str(session_id or "").strip()
        if not _SESSION_ID_RE.match(sid):
            raise LicenseError("Payment required before downloading. Click Pay & Download 3MF.")

        comm = self.commission_for_weight(weight_kg, model=model)
        floor_comm = compute_commission_eur(weight_kg, DEFAULT_TIERS, model=model)
        required_cents = max(int(comm["amountCents"]), int(floor_comm["amountCents"]))
        required_eur = round(required_cents / 100.0, 2)
        expected_hash = compute_order_hash(model, weight_kg, clean_text, font)

        now_ts = int(time.time())
        with self._lock:
            cache = self._load_paid_cache()
            rec = cache.get(sid)
            if rec is not None and str(rec.get("status") or "paid") == "paid":
                paid_ts = _entry_timestamp(rec)
                if paid_ts <= 0 or (now_ts - paid_ts) > _RECEIPT_TTL_SECONDS:
                    del cache[sid]
                    self._save_paid_cache(cache)
                elif (
                    hmac.compare_digest(str(rec.get("orderHash", "")), expected_hash)
                    and int(rec.get("amountCents", 0)) >= required_cents
                    and str(rec.get("currency", "")).lower() == "eur"
                ):
                    return {"paid": True, "expiresAtMs": (paid_ts + _RECEIPT_TTL_SECONDS) * 1000, **rec}
                else:
                    raise LicenseError("This payment receipt belongs to a different urn configuration or weight.")

        key, _ = self._require_stripe_key()
        data = self._stripe_request(f"/v1/checkout/sessions/{urllib.parse.quote(sid)}", key)
        if data.get("payment_status") != "paid" or data.get("status") not in (None, "complete"):
            raise LicenseError("Stripe payment has not been completed yet.")
        if str(data.get("currency") or "").lower() != "eur":
            raise LicenseError("Unexpected payment currency from Stripe.")
        try:
            amt_total = int(data.get("amount_total") or 0)
        except (TypeError, ValueError) as exc:
            raise LicenseError("Invalid Stripe payment amount.") from exc
        if amt_total < required_cents:
            raise LicenseError(
                f"Paid amount (€{amt_total / 100:.2f}) is less than required commission (€{required_eur:.2f})."
            )
        meta_hash = str((data.get("metadata") or {}).get("order_hash") or "")
        if not hmac.compare_digest(meta_hash, expected_hash):
            raise LicenseError("Urn model, weight, or name changed after payment. Please pay for the current configuration.")
        paid_at = _parse_paid_at(data, now_ts)
        if (now_ts - paid_at) > _RECEIPT_TTL_SECONDS:
            raise LicenseError("This payment receipt expired after 24 hours. Please complete a new checkout.")

        receipt = {
            "status": "paid",
            "sessionId": sid,
            "orderHash": expected_hash,
            "model": model,
            "weightKg": round(float(weight_kg), 2),
            "text": clean_text,
            "font": font,
            "amountCents": amt_total,
            "amountEur": round(amt_total / 100.0, 2),
            "currency": "eur",
            "paidAt": paid_at,
            "verifiedAt": now_ts,
        }
        with self._lock:
            cache = self._load_paid_cache()
            self._prune_expired_cache(cache, now_ts)
            cache[sid] = receipt
            self._save_paid_cache(cache)
        return {"paid": True, "expiresAtMs": (paid_at + _RECEIPT_TTL_SECONDS) * 1000, **receipt}
