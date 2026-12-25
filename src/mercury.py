"""
MERCURY — Execution Quality Agent + Paper Executor
The ONLY agent that touches OpenAlgo order APIs.
In PAPER mode: simulates orders, tracks fills, monitors slippage.
In LIVE mode: routes to OpenAlgo with all safety checks.
"""
import os
import time
import logging
import math
import requests
from datetime import datetime
from dataclasses import dataclass, field
from numbers import Integral
from typing import Optional

logger = logging.getLogger("MERCURY")

MODE = os.getenv("MODE", "PAPER").upper()
OPENALGO_HOST = os.getenv("OPENALGO_HOST", "http://localhost:5000")
OPENALGO_KEY  = os.getenv("OPENALGO_KEY", "")


@dataclass
class OrderResult:
    order_id:     str
    external_id:  str   = ""    # Broker's ID
    symbol:       str   = ""
    direction:    str   = ""   # BUY / SELL
    qty:          int   = 0
    entry_price:  float = 0.0
    filled_price: float = 0.0
    slippage_pct: float = 0.0
    status:       str   = "PENDING"   # FILLED / PARTIAL / REJECTED / PENDING / UNKNOWN
    mode:         str   = "PAPER"     # PAPER / LIVE
    timestamp:    str   = field(default_factory=lambda: datetime.now().isoformat())
    reason:       str   = ""
    data:         dict  = field(default_factory=dict) # Raw response from broker


class PaperExecutor:
    """Simulates order execution with realistic slippage modelling."""

    def __init__(self):
        self.fills: list[OrderResult] = []
        self.slippage_bps = 8   # 0.08% average slippage
        self.fill_rate    = 1.0 # 100% fill rate in paper

    def place_order(self, symbol: str, direction: str, qty: int,
                    entry_price: float, order_type: str = "MARKET") -> OrderResult:
        """Simulate a paper order fill."""
        # Simulate slippage: random 0–16 bps
        import random
        slip_bps = random.randint(0, self.slippage_bps * 2)
        slip_sign = 1 if direction == "BUY" else -1
        filled = entry_price * (1 + slip_sign * slip_bps / 10000)

        result = OrderResult(
            order_id     = f"PAPER-{symbol}-{int(time.time()*1000)}",
            symbol       = symbol,
            direction    = direction,
            qty          = qty,
            entry_price  = entry_price,
            filled_price = round(filled, 2),
            slippage_pct = slip_bps / 100,
            status       = "FILLED",
            mode         = "PAPER",
            reason       = f"Paper fill @ ₹{filled:.2f} (slip={slip_bps}bps)"
        )
        self.fills.append(result)
        logger.info("[PAPER] %s %s ×%d @₹%.2f (slippage %.2fbps)",
                    direction, symbol, qty, filled, slip_bps)
        return result

    def execute_trade(self, signal: dict) -> dict:
        """Requirement for MercuryAgent: unified entry point."""
        res = self.place_order(
            signal['symbol'], signal['action'], signal['quantity'], signal['price']
        )
        return {
            'success': res.status == "FILLED",
            'fill_price': res.filled_price,
            'quantity': res.qty,
            'order_id': res.order_id
        }

    def modify_sl(self, order_id: str, new_sl: float) -> bool:
        """Simulate trailing SL modification."""
        logger.info("[PAPER] ModifySL %s → ₹%.2f", order_id, new_sl)
        return True

    def cancel_order(self, order_id: str) -> bool:
        logger.info("[PAPER] Cancel %s", order_id)
        return True

    def modify_order(self, order_id: str, symbol: str, new_price: float, **kwargs) -> bool:
        """Simulate order modification (SL/Target)."""
        logger.info("[PAPER] ModifyOrder %s %s → ₹%.2f", order_id, symbol, new_price)
        return True

    def close_position(self, position: dict) -> dict:
        """Simulate closing an open position."""
        logger.info("[PAPER] Closing position %s", position.get('symbol'))
        return {'success': True, 'pnl': 0.0, 'fill_price': 0.0}

    def get_fill_stats(self) -> dict:
        if not self.fills: return {"fills": 0, "avg_slippage_bps": 0}
        avg_slip = sum(f.slippage_pct for f in self.fills) / len(self.fills) * 100
        return {"fills": len(self.fills), "avg_slippage_bps": avg_slip}


class OpenAlgoExecutor:
    """Live order execution via OpenAlgo API. Called ONLY in LIVE mode."""

    def __init__(self):
        self.host  = OPENALGO_HOST
        self.key   = OPENALGO_KEY
        self.fills: list[OrderResult] = []
        self._unconfirmed_symbols: set[str] = set()
        self._trading_halted_reason: Optional[str] = None

    def _headers(self):
        return {"Content-Type": "application/json", "X-API-KEY": self.key}

    def _post_once(self, endpoint: str, payload: dict) -> dict:
        """Send a single state-changing request; an ambiguous outcome is not retried."""
        resp = requests.post(
            f"{self.host}{endpoint}",
            json=payload,
            headers=self._headers(),
            timeout=5,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"{endpoint} returned a non-object response")
        return data

    def _order_result(
        self, data: dict, symbol: str, direction: str, qty: int, entry_price: float
    ) -> OrderResult:
        order_id = str(data.get("orderid") or data.get("order_id") or "")
        response_status = str(data.get("status", "")).strip().upper()
        if response_status in {"REJECTED", "REJECT", "ERROR", "FAILED", "FAILURE"}:
            status = "REJECTED"
            filled_qty = 0
            fill_price = 0.0
            reason = str(data.get("message") or data.get("error") or response_status)
        else:
            try:
                qty_value = data.get("qty_filled", data.get("filled_quantity"))
                price_value = data.get("fill_price")
                if qty_value is None or price_value is None:
                    raise ValueError
                filled_qty = int(qty_value)
                fill_price = float(price_value)
                if (
                    filled_qty <= 0
                    or filled_qty > qty
                    or not math.isfinite(fill_price)
                    or fill_price <= 0
                ):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                filled_qty = 0
                fill_price = 0.0
                status = "PENDING" if order_id else "UNKNOWN"
                reason = (
                    "Order response did not confirm a valid fill; "
                    "reconcile with broker."
                )
            else:
                status = "FILLED" if filled_qty == qty else "PARTIAL"
                reason = (
                    f"Broker-confirmed fill @ ₹{fill_price:.2f} "
                    f"({filled_qty}/{qty} filled)"
                )
                if not order_id:
                    status = "UNKNOWN"
                    reason = "Fill data lacks a broker order ID; reconcile with broker."

        if status in {"PARTIAL", "PENDING", "UNKNOWN"}:
            self._unconfirmed_symbols.add(symbol.upper())
            self._trading_halted_reason = (
                f"{status} order for {symbol} requires broker reconciliation"
            )
        slip = (
            abs(fill_price - entry_price) / entry_price * 100
            if entry_price > 0 and fill_price > 0
            else 0.0
        )
        result = OrderResult(
            order_id=order_id or "UNKNOWN",
            external_id=order_id,
            symbol=symbol,
            direction=direction,
            qty=filled_qty,
            entry_price=entry_price,
            filled_price=fill_price,
            slippage_pct=slip,
            status=status,
            mode="LIVE",
            reason=reason,
            data=data,
        )
        self.fills.append(result)
        return result

    def place_order(self, symbol: str, direction: str, qty: int,
                    entry_price: float, order_type: str = "MARKET",
                    product: str = "MIS") -> OrderResult:
        """Place one live order; only explicit broker fill data counts as a fill."""
        symbol = str(symbol).strip().upper()
        direction = str(direction).strip().upper()
        if not symbol or direction not in {"BUY", "SELL"}:
            raise ValueError("A symbol and BUY/SELL direction are required.")
        if isinstance(qty, bool) or not isinstance(qty, Integral) or qty <= 0:
            raise ValueError("Order quantity must be a positive integer.")
        qty = int(qty)
        entry_price = float(entry_price)
        if not math.isfinite(entry_price) or entry_price < 0:
            raise ValueError("Reference price must be finite and non-negative.")
        if order_type.upper() != "MARKET" and entry_price <= 0:
            raise ValueError("Limit orders require a positive reference price.")
        if self._trading_halted_reason:
            return OrderResult(
                order_id="UNCONFIRMED",
                symbol=symbol,
                direction=direction,
                qty=0,
                entry_price=entry_price,
                status="UNKNOWN",
                mode="LIVE",
                reason=self._trading_halted_reason,
            )
        payload = {
            "symbol":    symbol,
            "exchange":  "NSE",
            "action":    direction,
            "quantity":  qty,
            "ordertype": order_type,
            "product":   product,
            "price":     str(round(entry_price, 2)) if order_type != "MARKET" else "0",
        }
        try:
            data = self._post_once("/placeorder", payload)
            result = self._order_result(data, symbol, direction, qty, entry_price)
            if result.status == "FILLED":
                logger.info(
                    "[LIVE] %s %s ×%d @₹%.2f",
                    direction, symbol, result.qty, result.filled_price,
                )
            elif result.status in {"PARTIAL", "PENDING", "UNKNOWN"}:
                logger.critical(
                    "[LIVE] Trading halted; reconcile broker order for %s: %s",
                    symbol, result.reason,
                )
            return result
        except Exception as e:
            http_response = getattr(e, "response", None)
            rejected = (
                isinstance(e, requests.exceptions.HTTPError)
                and http_response is not None
                and 400 <= http_response.status_code < 500
            )
            status = "REJECTED" if rejected else "UNKNOWN"
            if status == "UNKNOWN":
                self._unconfirmed_symbols.add(symbol)
                self._trading_halted_reason = (
                    f"Order outcome for {symbol} is unknown; broker reconciliation required"
                )
            result = OrderResult(
                order_id="FAILED" if rejected else "UNKNOWN",
                symbol=symbol,
                direction=direction,
                qty=0,
                entry_price=entry_price,
                filled_price=0,
                slippage_pct=0,
                status=status,
                mode="LIVE",
                reason=f"Order outcome is {'rejected' if rejected else 'unknown'}: {e}",
            )
            self.fills.append(result)
            logger.error("[LIVE] %s order outcome %s: %s", symbol, status, e)
            return result

    def execute_trade(self, signal: dict) -> dict:
        """Requirement for MercuryAgent: high-precision live execution."""
        # Check if we should use patient limit execution (Requirement #3.4)
        use_patient = signal.get('confidence', 0) > 0.7  # Use for high-conviction trades
        
        if use_patient:
            res = self.execute_with_patience(
                signal['symbol'], signal['action'], signal['quantity'], signal['price']
            )
        else:
            res = self.place_order(
                signal['symbol'], signal['action'], signal['quantity'], signal['price']
            )
            
        return {
            'success': res.status == "FILLED",
            'fill_price': res.filled_price,
            'quantity': res.qty,
            'order_id': res.order_id,
            'status': res.status,
            'error': res.reason if res.status != "FILLED" else "",
        }

    def execute_with_patience(self, symbol: str, direction: str, qty: int,
                              entry_price: float, wait_seconds: int = 30) -> OrderResult:
        """Submit one limit order; never replace it without verified cancel/fill status."""
        logger.info("[PATIENT] Placing one limit order for %s @ ₹%.2f", symbol, entry_price)
        return self.place_order(symbol, direction, qty, entry_price, order_type="LIMIT")

    def place_bracket_order(self, symbol: str, direction: str, qty: int,
                             entry_price: float, stop_loss: float,
                             target: float) -> OrderResult:
        """
        Bracket order — exchange manages SL + target automatically (MIS/BO product).
        SL and squareoff are point distances from entry, not absolute prices.
        """
        symbol = str(symbol).strip().upper()
        direction = str(direction).strip().upper()
        if not symbol or direction not in {"BUY", "SELL"}:
            raise ValueError("A symbol and BUY/SELL direction are required.")
        if isinstance(qty, bool) or not isinstance(qty, Integral) or qty <= 0:
            raise ValueError("Order quantity must be a positive integer.")
        qty = int(qty)
        entry_price = float(entry_price)
        stop_loss = float(stop_loss)
        target = float(target)
        if not all(
            math.isfinite(value) and value > 0
            for value in (entry_price, stop_loss, target)
        ):
            raise ValueError("Entry, stop loss and target must be finite positive prices.")
        if direction == "BUY" and not stop_loss < entry_price < target:
            raise ValueError("BUY bracket requires stop loss < entry price < target.")
        if direction == "SELL" and not target < entry_price < stop_loss:
            raise ValueError("SELL bracket requires target < entry price < stop loss.")
        if self._trading_halted_reason:
            return OrderResult(
                order_id="UNCONFIRMED",
                symbol=symbol,
                direction=direction,
                qty=0,
                entry_price=entry_price,
                status="UNKNOWN",
                mode="LIVE",
                reason=self._trading_halted_reason,
            )
        sl_pts  = abs(entry_price - stop_loss)
        tgt_pts = abs(target - entry_price)
        payload = {
            "symbol":      symbol,
            "exchange":    "NSE",
            "action":      direction,
            "quantity":    qty,
            "ordertype":   "MARKET",
            "product":     "BO",
            "price":       "0",
            "stoploss":    str(round(sl_pts, 2)) if sl_pts > 0 else "0",
            "squareoff":   str(round(tgt_pts, 2)) if tgt_pts > 0 else "0",
            "trailing_sl": "0",
        }
        try:
            data = self._post_once("/placeorder", payload)
            result = self._order_result(data, symbol, direction, qty, entry_price)
            if result.status == "FILLED":
                logger.info("[LIVE BO] %s %s ×%d  SL=₹%.2f  TGT=₹%.2f",
                            direction, symbol, result.qty, stop_loss, target)
            return result
        except Exception as e:
            logger.error("[LIVE BO] Bracket order failed: %s", e)
            http_response = getattr(e, "response", None)
            rejected = (
                isinstance(e, requests.exceptions.HTTPError)
                and http_response is not None
                and 400 <= http_response.status_code < 500
            )
            status = "REJECTED" if rejected else "UNKNOWN"
            if status == "UNKNOWN":
                self._unconfirmed_symbols.add(symbol)
                self._trading_halted_reason = (
                    f"Bracket order outcome for {symbol} is unknown; "
                    "broker reconciliation required"
                )
            result = OrderResult(
                order_id="FAILED" if rejected else "UNKNOWN",
                symbol=symbol,
                direction=direction,
                qty=0,
                entry_price=entry_price,
                filled_price=0,
                slippage_pct=0,
                status=status,
                mode="LIVE",
                reason=f"Bracket order outcome requires reconciliation: {e}",
            )
            self.fills.append(result)
            return result

    def modify_order(self, order_id: str, symbol: str,
                     new_price: float = 0.0, new_trigger: float = 0.0,
                     order_type: str = "SL") -> bool:
        """Modify an open order — used for trailing stop-loss updates."""
        payload = {
            "orderid":       order_id,
            "symbol":        symbol,
            "exchange":      "NSE",
            "ordertype":     order_type,
            "price":         str(round(new_price, 2)),
            "trigger_price": str(round(new_trigger, 2)),
        }
        try:
            data = self._post_once("/modifyorder", payload)
            ok   = data.get("status", "").upper() in ("SUCCESS", "MODIFIED", "COMPLETE")
            logger.info("[LIVE] ModifyOrder %s → ₹%.2f  ok=%s", order_id, new_price, ok)
            return ok
        except Exception as e:
            logger.error("[LIVE] ModifyOrder failed: %s", e)
            return False

    def cancel_order(self, order_id: str, symbol: str = "") -> bool:
        """Cancel a specific open order."""
        payload = {"orderid": order_id, "symbol": symbol, "exchange": "NSE"}
        try:
            data = self._post_once("/cancelorder", payload)
            ok   = data.get("status", "").upper() in ("SUCCESS", "CANCELLED", "COMPLETE")
            logger.info("[LIVE] CancelOrder %s  ok=%s", order_id, ok)
            return ok
        except Exception as e:
            logger.error("[LIVE] CancelOrder failed: %s", e)
            return False

    def close_position(self, position: dict) -> dict:
        """Requirement #3.4: Live position closure."""
        symbol = str(position.get("symbol", "")).strip().upper()
        qty    = position.get('quantity', position.get('qty', 0))
        position_direction = str(
            position.get("direction", position.get("side", "BUY"))
        ).upper()
        if not symbol:
            return {"success": False, "error": "A position symbol is required."}
        if (
            isinstance(qty, bool)
            or not isinstance(qty, Integral)
            or qty <= 0
        ):
            return {"success": False, "error": "Position quantity must be positive."}
        if position_direction not in {"BUY", "LONG", "SELL", "SHORT"}:
            return {"success": False, "error": "Position direction is invalid."}
        try:
            entry_price = float(position.get("entry_price", 0))
        except (TypeError, ValueError):
            return {"success": False, "error": "Position entry price is invalid."}
        if not math.isfinite(entry_price) or entry_price <= 0:
            return {"success": False, "error": "Position entry price is invalid."}
        is_long = position_direction in {"BUY", "LONG"}
        direction = "SELL" if is_long else "BUY"
        logger.info(f"[LIVE] Squaring off {symbol} ({qty} units)")
        
        try:
            res = self.place_order(symbol, direction, qty, 0.0, order_type="MARKET")
            realized_qty = res.qty if res.status in {"FILLED", "PARTIAL"} else 0
            pnl_per_share = (
                res.filled_price - entry_price
                if is_long
                else entry_price - res.filled_price
            )
            return {
                'success': res.status == "FILLED",
                'fill_price': res.filled_price,
                'quantity': realized_qty,
                'pnl': pnl_per_share * realized_qty,
                'error': res.reason if res.status != "FILLED" else "",
            }
        except Exception as e:
            logger.error(f"Live close failed: {e}")
            return {'success': False, 'error': str(e)}

    def get_positions(self) -> list:
        try:
            resp = requests.get(f"{self.host}/positionbook",
                                headers=self._headers(), timeout=5)
            return resp.json().get("data", [])
        except Exception as e:
            logger.error("Positions fetch failed: %s", e)
            return []

    def get_orderbook(self) -> list:
        """Today's full order book."""
        try:
            resp = requests.get(f"{self.host}/orderbook",
                                headers=self._headers(), timeout=5)
            return resp.json().get("data", [])
        except Exception as e:
            logger.error("Orderbook fetch failed: %s", e)
            return []

    def get_pnl(self) -> dict:
        try:
            resp = requests.get(f"{self.host}/pnl", headers=self._headers(), timeout=5)
            return resp.json()
        except Exception as e:
            logger.error("P&L fetch failed: %s", e)
            return {}

    def get_balance(self) -> float:
        """Fetch available margin/balance from broker."""
        try:
            # OpenAlgo endpoint for margin/funds
            resp = requests.get(f"{self.host}/funds", headers=self._headers(), timeout=5)
            data = resp.json()
            if data.get("status") == "success":
                # Typical format: {"status": "success", "data": {"available_margin": 123000}}
                return float(data.get("data", {}).get("available_margin", 0))
            return 0.0
        except Exception as e:
            logger.error(f"Balance fetch failed: {e}")
            return 0.0

    def sync_positions(self) -> list:
        """Fetch live positions and standardize format."""
        try:
            positions = self.get_positions()
            # Standardize: AlphaZero expects [{symbol, qty, entry, pnl, ...}]
            standardized = []
            for p in positions:
                standardized.append({
                    "symbol": p.get("symbol"),
                    "qty": int(p.get("quantity", 0)),
                    "entry": float(p.get("average_price", 0)),
                    "pnl": float(p.get("pnl", 0)),
                    "product": p.get("product"),
                    "raw": p
                })
            return standardized
        except Exception as e:
            logger.error(f"Position sync failed: {e}")
            return []

    def mass_cancel(self) -> bool:
        """Kill switch: cancel ALL open orders immediately."""
        try:
            resp = requests.post(f"{self.host}/cancelallorder",
                                 headers=self._headers(), timeout=10)
            logger.critical("[LIVE] ⚠ MASS CANCEL issued")
            return resp.status_code == 200
        except Exception as e:
            logger.error("Mass cancel failed: %s", e)
            return False

    def get_fill_stats(self) -> dict:
        if not self.fills:
            return {"fills": 0, "avg_slippage_bps": 0, "rejected": 0}
        filled   = [f for f in self.fills if f.status == "FILLED"]
        rejected = [f for f in self.fills if f.status == "REJECTED"]
        avg_slip = sum(f.slippage_pct for f in filled) / max(len(filled), 1) * 100
        return {"fills": len(filled), "rejected": len(rejected),
                "avg_slippage_bps": round(avg_slip, 2)}


class MercuryAgent:
    """
    MERCURY wraps Paper or Live executor based on MODE env var.
    Guardian must approve every trade before Mercury executes.
    """

    def __init__(self):
        self.mode = MODE
        self.executor = PaperExecutor() if MODE == "PAPER" else OpenAlgoExecutor()
        logger.info("MERCURY: Running in %s mode", self.mode)

    def execute(self, proposal: dict, guardian_approval: tuple) -> Optional[OrderResult]:
        """
        Execute a trade proposal if Guardian approved.
        proposal = {symbol, direction, qty, entry_price, stop_loss, target}
        guardian_approval = (approved: bool, reason: str, adjusted_qty: int)
        """
        approved, reason, adj_qty = guardian_approval
        if not approved:
            logger.warning("MERCURY: Trade BLOCKED by GUARDIAN — %s", reason)
            return None

        sym   = proposal["symbol"]
        dir_  = proposal["direction"]
        entry = proposal["entry_price"]

        result = self.executor.place_order(sym, dir_, adj_qty, entry)
        if result.status == "FILLED":
            logger.info("MERCURY: Order FILLED — %s %s ×%d @₹%.2f [%s]",
                        dir_, sym, adj_qty, result.filled_price, self.mode)
        return result

    def modify_order(self, order_id: str, symbol: str, new_price: float, 
                     new_trigger: float = 0.0, order_type: str = "SL-M") -> bool:
        """Forward modification request to executor."""
        try:
            return self.executor.modify_order(
                order_id=order_id,
                symbol=symbol,
                new_price=new_price,
                new_trigger=new_trigger or new_price,
                order_type=order_type
            )
        except Exception as e:
            logger.error(f"MERCURY: Modify order failed: {e}")
            return False

    def get_stats(self) -> dict:
        return self.executor.get_fill_stats()
