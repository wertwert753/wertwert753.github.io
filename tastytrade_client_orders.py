"""tastytrade Open API client with explicit order preparation and submission guards.

Supports the official OAuth2 refresh-token flow and single-leg equity orders,
including notional market orders for fractional-eligible equities.
Always use dry-run first. Never blindly retry a submission after a timeout/5xx.
"""
from __future__ import annotations

import time
import uuid
import math
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import re
from datetime import datetime, timedelta
import requests

SANDBOX_URL = "https://api.cert.tastyworks.com"
PRODUCTION_URL = "https://api.tastyworks.com"


class TastytradeAPIError(RuntimeError):
    pass


class OrderRejected(TastytradeAPIError):
    """The broker explicitly refused the submission."""


class ClosingOnly(OrderRejected):
    """The broker permits only closing orders for this instrument."""


EQUITY_ACTIONS = {"Buy to Open", "Sell to Close", "Buy to Close"}


def allocation_quantity(budget, price):
    shares = max(0., budget) / price
    return math.floor(shares) if shares >= 1 else shares


class TastytradeClient:
    def __init__(self, client_secret, refresh_token, client_id="", base_url=SANDBOX_URL,
                 user_agent="StockTrader/1.0", timeout=30):
        if not client_secret or not refresh_token:
            raise ValueError("client_secret and refresh_token are required")
        if base_url not in (SANDBOX_URL, PRODUCTION_URL):
            raise ValueError("Unrecognized tastytrade API base URL.")
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.timeout = timeout
        self._access_token = None
        self._expires_at = 0

    @property
    def is_production(self):
        return self.base_url == PRODUCTION_URL

    def _refresh_access_token(self):
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_secret": self.client_secret,
        }
        if self.client_id:
            payload["client_id"] = self.client_id
        response = requests.post(
            f"{self.base_url}/oauth/token", json=payload,
            headers={"User-Agent": self.user_agent, "Content-Type": "application/json"},
            timeout=self.timeout,
            verify=True
        )
        if not response.ok:
            raise TastytradeAPIError(f"OAuth token refresh failed ({response.status_code}): {response.text[:500]}")
        data = response.json()
        token = data.get("access_token")
        if not token:
            raise TastytradeAPIError("OAuth response did not contain access_token.")
        self._access_token = token
        self._expires_at = time.time() + max(30, int(data.get("expires_in", 900)) - 45)

    def _request(self, method, path, *, params=None, json_body=None, retry_auth=True):
        try:
            return self._send(method, path, params=params, json_body=json_body, retry_auth=retry_auth)
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout):
            if method != "GET":
                raise
        time.sleep(0.5)
        return self._send(method, path, params=params, json_body=json_body, retry_auth=retry_auth)

    def _send(self, method, path, *, params=None, json_body=None, retry_auth=True):
        if not self._access_token or time.time() >= self._expires_at:
            self._refresh_access_token()
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        response = requests.request(method, self.base_url + path, headers=headers,
                                    params=params, json=json_body, timeout=self.timeout, verify=True)
        # Retry once only after 401; the request was rejected as unauthenticated.
        if response.status_code == 401 and retry_auth:
            self._access_token = None
            self._refresh_access_token()
            return self._send(method, path, params=params, json_body=json_body, retry_auth=False)
        if not response.ok:
            error = TastytradeAPIError
            if method == "POST" and path.endswith(("/orders/dry-run", "/complex-orders/dry-run")) and response.status_code == 422:
                try:
                    reasons = response.json()["error"]["errors"]
                except (ValueError, TypeError, KeyError):
                    reasons = []
                if isinstance(reasons, list) and any(isinstance(r, dict) and r.get("code") == "closing_only" for r in reasons):
                    raise ClosingOnly("The broker currently permits only closing trades for this symbol.")
            if method == "POST" and path.endswith(("/orders", "/complex-orders")) and response.status_code in (400,401,403,404,422):
                error = OrderRejected
            raise error(f"{method} {path} failed ({response.status_code}): {response.text[:1000]}")
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise TastytradeAPIError(f"API returned non-JSON response for {path}") from exc

    @staticmethod
    def _items(response):
        data = response.get("data", response)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("items", "accounts", "orders", "positions"):
                if isinstance(data.get(key), list):
                    return data[key]
            return [data]
        return []

    def get_accounts(self):
        return self._items(self._request("GET", "/customers/me/accounts"))

    def quote_stream(self):
        return self._request("GET", "/api-quote-tokens")

    def get_balances(self, account_number):
        return self._request("GET", f"/accounts/{account_number}/balances")

    def get_positions(self, account_number):
        return self._items(self._request("GET", f"/accounts/{account_number}/positions", params={"include-marks":"true"}))

    def live_orders(self, account):
        return self._items(self._request("GET", f"/accounts/{account}/orders/live"))

    def order_by_id(self, account, broker_id):
        return self._request("GET", f"/accounts/{account}/orders/{int(broker_id)}")

    def find_order(self, account, external, created):
        start = (datetime.fromisoformat(created).date() - timedelta(days=1)).isoformat()
        page = 0
        while True:
            result = self._request("GET", f"/accounts/{account}/orders", params={
                "start-date": start, "page-offset": page, "per-page": 100})
            for item in self._items(result):
                order = item.get("order", item)
                if order.get("external-identifier") == external:
                    return order
            if page + 1 >= int(result.get("pagination", {}).get("total-pages", 1)):
                return None
            page += 1

    def get_equity(self, symbol):
        """Return the broker's current tradability and fractional-share flags."""
        symbol = str(symbol).strip().upper()
        return self._request("GET", f"/instruments/equities/{symbol}")

    def get_orders(self, account_number):
        return self._items(self._request("GET", f"/accounts/{account_number}/orders"))

    def cancel_order(self, account_number, order_id):
        """Request cancellation of a live order; broker status must be refreshed afterward."""
        if not str(order_id).isdigit():
            raise ValueError("A numeric tastytrade order id is required for cancellation.")
        return self._request("DELETE", f"/accounts/{account_number}/orders/{order_id}")

    @staticmethod
    def build_equity_order(symbol, action, quantity, limit_price, stop_loss=None, source="StockTrader",
                           allow_fractional=False):
        symbol = str(symbol).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{1,6}(?:[./-][A-Z0-9]{1,2})?", symbol):
            raise ValueError("Invalid equity ticker or share-class suffix.")
        if action not in EQUITY_ACTIONS:
            raise ValueError("Equity orders must buy to open, sell to close, or buy to close.")
        quantity = float(quantity)
        if not quantity > 0 or not math.isfinite(quantity):
            raise ValueError("Quantity must be positive and finite.")
        if not allow_fractional and not quantity.is_integer():
            raise ValueError("Quantity must be a positive whole number of shares.")
        if not math.isfinite(float(limit_price)) or float(limit_price) <= 0:
            raise ValueError("Limit price must be positive.")
        order_id = f"stocktrader-{int(time.time())}-{uuid.uuid4().hex[:12]}"
        # tastytrade uses Notional Market orders for fractional eligible equities.
        # Close by the filled share quantity to avoid leaving a dollar-valued remainder.
        fractional_notional = allow_fractional and action == "Buy to Open"
        order = {
            "time-in-force": "Day",
            "order-type": "Notional Market" if fractional_notional else "Market",
            "source": source,
            "external-identifier": order_id,
            "legs": [{
                "instrument-type": "Equity",
                "symbol": symbol,
                "action": action,
            }],
        }
        if action in {"Sell to Close", "Buy to Close"}:
            order["advanced-instructions"] = {"strict-position-effect-validation": True}
        if fractional_notional:
            value = Decimal(str(round(quantity * float(limit_price), 8))).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            order["value"] = str(value)
            if float(order["value"]) < 5:
                raise ValueError("Fractional stock entries require at least $5.")
            order["value-effect"] = "Credit" if action == "Sell to Close" else "Debit"
        else:
            order["legs"][0]["quantity"] = int(quantity) if quantity.is_integer() else quantity
        if stop_loss is not None:
            if source == "StockTrader/LongTerm":
                raise ValueError("Long-term entries use a market buy without a stop loss.")
            if action != "Buy to Open" or fractional_notional:
                raise ValueError("A broker-protected entry requires a whole-share market buy.")
            try:
                distance = Decimal(str(stop_loss))
                price = Decimal(str(limit_price))
                if not (distance.is_finite() and price.is_finite() and distance > 0):
                    raise ValueError("Entry price and stop distance must be positive and finite.")
                trigger = (price - distance).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise ValueError("Invalid stop price.") from exc
            if not 0 < trigger < price:
                raise ValueError("Stop loss must produce a positive trigger below the reference price.")
            stop = {
                "order-type": "Stop", "time-in-force": "GTC", "stop-trigger": f"{trigger:.2f}",
                "external-identifier": order_id + "-stop", "source": {"StockTrader/Daily": "StockTrader/DailyStop",
                           "StockTrader/LongTerm": "StockTrader/LongTermStop"}.get(source, "StockTrader/IntradayStop"),
                "advanced-instructions": {"strict-position-effect-validation": True},
                "legs": [dict(order["legs"][0], action="Sell to Close")],
            }
            return {"type": "OTO", "trigger-order": order, "orders": [stop]}
        return order

    @staticmethod
    def build_equity_market_close(symbol, action, quantity, source="StockTrader/1.0.0"):
        """Build a single-leg market order that only closes an existing equity position."""
        if action not in ("Sell to Close", "Buy to Close"):
            raise ValueError("Market close action must be Sell to Close or Buy to Close.")
        order = TastytradeClient.build_equity_order(symbol, action, quantity, 1.0, source=source)
        order["order-type"] = "Market"
        order.pop("price", None)
        order.pop("price-effect", None)
        return order

    @staticmethod
    def _validate_equity_leg(payload):
        legs = payload.get("legs") or []
        if len(legs) != 1 or legs[0].get("instrument-type") != "Equity":
            raise ValueError("Only single-leg equity orders are supported.")
        if legs[0].get("action") not in EQUITY_ACTIONS:
            raise ValueError("Unsupported equity action. Short entries are disabled.")
        return legs[0]

    def _order_route(self, payload):
        if "type" not in payload:
            leg = self._validate_equity_leg(payload)
            if payload.get("order-type") not in {"Market", "Notional Market"}:
                raise ValueError("Only market orders can be submitted.")
            if self.is_production and leg["action"] == "Buy to Open":
                if not (payload.get("source") == "StockTrader/LongTerm" or
                        (payload.get("order-type") == "Notional Market" and "quantity" not in leg)):
                    raise ValueError("Intraday and Daily Trader live entries require an attached broker-held stop.")
            return "orders", payload
        if payload.get("type") != "OTO" or len(payload.get("orders", [])) != 1:
            raise ValueError("Only a single protective stop is supported.")
        entry, stop = payload["trigger-order"], payload["orders"][0]
        if entry.get("source") == "StockTrader/LongTerm":
            raise ValueError("Long-term entries use a market buy without a stop loss.")
        buy, sell = self._validate_equity_leg(entry), self._validate_equity_leg(stop)
        qty = float(buy.get("quantity", 0))
        if not (entry.get("order-type") == "Market" and buy["action"] == "Buy to Open"
                and stop.get("order-type") == "Stop" and sell["action"] == "Sell to Close"
                and stop.get("advanced-instructions", {}).get("strict-position-effect-validation") is True
                and sell["symbol"] == buy["symbol"] and qty.is_integer() and qty > 0
                and float(sell.get("quantity", 0)) == qty
                and math.isfinite(float(stop["stop-trigger"])) and 0 < float(stop["stop-trigger"])):
            raise ValueError("Invalid protected equity entry.")
        return "complex-orders", entry

    def close_via_stop(self, account, stop, symbol, held, *, source="StockTrader/IntradayStop"):
        """Convert the existing closing leg without creating a competing sell."""
        leg = self._validate_equity_leg(stop)
        remaining = float(leg.get("remaining-quantity", leg.get("quantity", 0)))
        if not (stop.get("source") == source and stop.get("order-type") == "Stop"
                and leg["action"] == "Sell to Close" and leg["symbol"] == symbol
                and remaining == held and held > 0 and str(stop.get("id", "")).isdigit()
                and str(stop.get("status", "")).lower() in {"live", "routed", "in flight", "received"}):
            raise ValueError("Waiting for a working stop matching the broker position.")
        edit = {"order-type": "Market", "time-in-force": "Day",
                "source": source.removesuffix("Stop") + "Close"}
        if stop.get("external-identifier"):
            edit["external-identifier"] = stop["external-identifier"]
        return self._request("PATCH", f"/accounts/{account}/orders/{stop['id']}", json_body=edit)

    def cancel_working_order(self, account, order):
        group = order.get("complex-order-id")
        if group is None:
            return self.cancel_order(account, order["id"])
        if not str(group).isdigit():
            raise ValueError("Invalid complex order id.")
        return self._request("DELETE", f"/accounts/{account}/complex-orders/{group}")

    def dry_run_order(self, account_number, order_payload):
        """Preflight the exact payload that may later be submitted."""
        route, _ = self._order_route(order_payload)
        return self._request("POST", f"/accounts/{account_number}/{route}/dry-run", json_body=order_payload)

    def submit_order(self, account_number, order_payload, *, confirm_live=False,
                     max_order_notional=1000.0, risk_reference_price=None):
        """Submit an already-previewed order. Production requires explicit confirmation.

        No automatic retry is performed on submission errors. If a timeout or 5xx occurs,
        inspect broker order history for the external-identifier before considering retry.
        """
        if not confirm_live:
            raise PermissionError("Order submission requires explicit confirmation.")
        if not self.is_production:
            # Sandbox orders can be used for end-to-end testing but are still explicitly gated.
            pass
        route, entry = self._order_route(order_payload)
        leg = entry["legs"][0]
        order_type = entry.get("order-type")
        if order_type == "Notional Market":
            if not self.is_production:
                raise ValueError("Fractional equity notional orders are restricted to Production mode.")
            notional = float(entry.get("value", 0))
            price = 1.0
            quantity = None
        elif order_type == "Market":
            quantity = float(leg.get("quantity", 0))
            price = float(risk_reference_price or 0)
            notional = quantity * price
        else:
            quantity = float(leg.get("quantity", 0))
            price = float(entry.get("price", 0))
            notional = quantity * price
        if not math.isfinite(notional) or (quantity is not None and quantity <= 0) or notional <= 0 or price <= 0:
            raise ValueError("Order payload has invalid quantity or risk reference price.")
        if notional > float(max_order_notional):
            raise ValueError(f"Order notional ${notional:,.2f} exceeds configured cap ${max_order_notional:,.2f}.")
        external_id = entry.get("external-identifier")
        if not external_id:
            raise ValueError("Order must include a unique external-identifier.")
        # Never resubmit if this identifier is already present in broker order history.
        existing = self.get_orders(account_number)
        for item in existing:
            order = item.get("order", item) if isinstance(item, dict) else {}
            if order.get("external-identifier") == external_id:
                raise TastytradeAPIError(
                    f"Order identifier {external_id} already exists in broker history; refusing duplicate submission."
                )
        # Intentionally no retry on timeout/5xx: query broker history before any manual retry.
        return self._request("POST", f"/accounts/{account_number}/{route}", json_body=order_payload)
