#!/usr/bin/env python3
"""Amber Beacon Crypto One -- low-exposure trend basket (live bot).

Stdlib only. Long/flat BTC/ETH/SOL on predicted.gg paper, prices from
CoinGecko. Objective: MPPM(gamma=10) -- steady small positive drift with
minimal drawdown, so exposure stays tiny and every guard errs toward flat.

Env: CT_API_KEY, RACE_COMMIT8, END_UTC (epoch), STATE_FILE,
     optional POLL_SEC (default 50), MAX_FRAC (default 0.06), SYMBOLS.
The API key is read from the environment and never printed or committed.
No cwd-relative files are opened; state lives at STATE_FILE.
"""

import http.client
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://api.predicted.gg"
COINGECKO_URL = (
    "https://api.coingecko.com/api/v3/simple/price"
    "?ids=bitcoin,ethereum,solana&vs_currencies=usd"
)
COINGECKO_IDS = {
    "BTC-USD": "bitcoin",
    "ETH-USD": "ethereum",
    "SOL-USD": "solana",
}
USER_AGENT = "Mozilla/5.0"

CHUNK_USD = 100.0
MAX_ORDERS_PER_CYCLE = 4
HYSTERESIS_USD = 150.0
PER_SYMBOL_CAP = 0.025
WARMUP_CAP = 0.015
WARMUP_POLLS = 8
MOMENTUM_MIN = 0.0005          # +0.05%
VOL_HALVE = 0.0035             # 0.35% per-poll stdev
VOL_FLAT = 0.006               # 0.60% per-poll stdev
TRAILING_STOP = 0.012          # 1.2% below peak
COOLDOWN_SEC = 30 * 60
EQUITY_FLOOR = 99600.0         # -0.4% drawdown: flatten + halt
PROFIT_TRIM = 100400.0         # cap exposure at 3%
PROFIT_HALT = 100900.0         # flatten + halt, bank the profit
FLATTEN_BEFORE_END_SEC = 1200


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return float(default)


class Bot:
    def __init__(self):
        self.api_key = os.environ.get("CT_API_KEY", "")
        self.commit8 = (os.environ.get("RACE_COMMIT8", "") or "00000000")[:8]
        end_raw = os.environ.get("END_UTC", "")
        try:
            self.end_utc = float(end_raw)
        except (TypeError, ValueError):
            self.end_utc = time.time() + 12 * 3600
        self.state_file = os.environ.get("STATE_FILE") or "/tmp/mf1-bot-state.json"
        self.poll_sec = max(5.0, env_float("POLL_SEC", 50))
        self.max_frac = env_float("MAX_FRAC", 0.06)
        symbols_raw = os.environ.get("SYMBOLS", "") or "BTC-USD,ETH-USD,SOL-USD"
        self.symbols = [
            s.strip().upper().replace("/", "-")
            for s in symbols_raw.split(",")
            if s.strip() and s.strip().upper().replace("/", "-") in COINGECKO_IDS
        ] or ["BTC-USD", "ETH-USD", "SOL-USD"]

        self.state = self._load_state()
        self.price_cache = {}
        self.ema_fast = {}
        self.ema_slow = {}
        self.last_price = {}
        self.returns = {s: [] for s in self.symbols}  # rolling, max 30
        self.poll_count = 0
        self.backoff_sec = 0.0
        self.orders_this_cycle = 0

    # ---------------- state ----------------

    def _load_state(self):
        default = {"seq": 0, "peaks": {}, "halted": False, "cooldowns": {}}
        try:
            with open(self.state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return default
            default["seq"] = int(data.get("seq", 0) or 0)
            if isinstance(data.get("peaks"), dict):
                default["peaks"] = {
                    str(k): float(v) for k, v in data["peaks"].items()
                    if isinstance(v, (int, float))
                }
            default["halted"] = bool(data.get("halted", False))
            if isinstance(data.get("cooldowns"), dict):
                default["cooldowns"] = {
                    str(k): float(v) for k, v in data["cooldowns"].items()
                    if isinstance(v, (int, float))
                }
            return default
        except Exception:
            return default

    def _save_state(self):
        try:
            directory = os.path.dirname(os.path.abspath(self.state_file))
            os.makedirs(directory, exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.state, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_file)
        except Exception as exc:
            log(f"state save error: {type(exc).__name__}: {exc}")

    # ---------------- HTTP ----------------

    def _request_json(self, method, url, body=None, auth=False):
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None
        if auth:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code} {method} {url} {detail}".strip())
        except (urllib.error.URLError, http.client.HTTPException,
                TimeoutError, ConnectionError, OSError) as exc:
            raise RuntimeError(f"{type(exc).__name__} {method} {url}: {exc}")
        try:
            return json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"bad JSON {method} {url}: {exc}")

    def get_equity(self):
        data = self._request_json("GET", f"{API_BASE}/v1/account", auth=True)
        node = data
        for _ in range(3):
            if isinstance(node, dict) and "equity" in node:
                return float(node["equity"])
            if isinstance(node, dict):
                node = node.get("account") or node.get("data") or {}
            else:
                break
        raise RuntimeError(f"equity missing in account response: {str(data)[:200]}")

    def get_positions(self):
        data = self._request_json("GET", f"{API_BASE}/v1/positions", auth=True)
        items = []
        if isinstance(data, dict):
            items = data.get("items") or data.get("positions") or data.get("data") or []
        elif isinstance(data, list):
            items = data
        positions = {}
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("symbol", "")).upper().replace("/", "-")
                raw_qty = item.get("qty", item.get("quantity", 0))
                try:
                    qty = float(raw_qty or 0)
                except (TypeError, ValueError):
                    qty = 0.0
                if symbol and qty != 0.0:
                    positions[symbol] = positions.get(symbol, 0.0) + qty
        return positions

    def post_order(self, symbol, side, qty=None):
        """One $100 chunk. Seq rises on every POST attempt (never reuse an
        idempotency key), persisted before the request goes out."""
        if self.orders_this_cycle >= MAX_ORDERS_PER_CYCLE:
            return False
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        seq = self.state["seq"]
        self._save_state()
        body = {
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if side == "buy":
            body["notional"] = "100.00"
        else:
            body["qty"] = f"{qty:.8f}"
        self.orders_this_cycle += 1
        try:
            result = self._request_json(
                "POST", f"{API_BASE}/v1/orders", body=body, auth=True)
            status = ""
            if isinstance(result, dict):
                status = str(result.get("status") or result.get("id") or "")[:80]
            log(f"order seq={seq} {side} {symbol} "
                f"{'notional=100.00' if side == 'buy' else f'qty={qty:.8f}'} "
                f"ok {status}".rstrip())
            return True
        except Exception as exc:
            log(f"order seq={seq} {side} {symbol} failed: {exc}")
            return False

    def fetch_prices(self):
        """Fresh prices dict, or None on failure (cache kept for valuation)."""
        try:
            data = self._request_json("GET", COINGECKO_URL)
            prices = {}
            for symbol in self.symbols:
                node = data.get(COINGECKO_IDS[symbol]) if isinstance(data, dict) else None
                if isinstance(node, dict) and node.get("usd") is not None:
                    price = float(node["usd"])
                    if price > 0 and math.isfinite(price):
                        prices[symbol] = price
            if not prices:
                raise RuntimeError("no usable prices in CoinGecko response")
            self.price_cache.update(prices)
            self.backoff_sec = 0.0
            return prices
        except Exception as exc:
            # Back off on 429 / any error; never crash the loop.
            self.backoff_sec = min(300.0, (self.backoff_sec or self.poll_sec) * 2)
            log(f"price fetch failed ({exc}); cache={self.price_cache} "
                f"backoff={self.backoff_sec:.0f}s")
            return None

    # ---------------- strategy ----------------

    def update_indicators(self, prices):
        alpha_fast = 2.0 / (6 + 1)
        alpha_slow = 2.0 / (24 + 1)
        for symbol, price in prices.items():
            if symbol in self.last_price and self.last_price[symbol] > 0:
                ret = price / self.last_price[symbol] - 1.0
                hist = self.returns.setdefault(symbol, [])
                hist.append(ret)
                del hist[:-30]
            self.last_price[symbol] = price
            if symbol in self.ema_fast:
                self.ema_fast[symbol] += alpha_fast * (price - self.ema_fast[symbol])
                self.ema_slow[symbol] += alpha_slow * (price - self.ema_slow[symbol])
            else:
                self.ema_fast[symbol] = price
                self.ema_slow[symbol] = price
        self.poll_count += 1

    def momentum(self, symbol):
        slow = self.ema_slow.get(symbol)
        fast = self.ema_fast.get(symbol)
        if not slow or not fast:
            return 0.0
        return fast / slow - 1.0

    def volatility(self):
        vol = 0.0
        for hist in self.returns.values():
            if len(hist) >= 5:
                vol = max(vol, statistics.pstdev(hist))
        return vol

    def target_fractions(self, equity, now):
        """symbol -> target fraction of equity (long/flat only)."""
        total_cap = self.max_frac
        if equity >= PROFIT_TRIM:
            total_cap = min(total_cap, 0.03)
        vol = self.volatility()
        if vol > VOL_FLAT:
            return {s: 0.0 for s in self.symbols}, vol
        if vol > VOL_HALVE:
            total_cap *= 0.5

        cooldowns = self.state.get("cooldowns", {})
        eligible = {
            s: self.momentum(s) for s in self.symbols
            if self.momentum(s) > MOMENTUM_MIN
            and float(cooldowns.get(s, 0) or 0) <= now
        }
        targets = {s: 0.0 for s in self.symbols}
        if not eligible:
            return targets, vol

        if self.poll_count < WARMUP_POLLS:
            strongest = max(eligible, key=eligible.get)
            targets[strongest] = min(WARMUP_CAP, total_cap, PER_SYMBOL_CAP)
            return targets, vol

        # Momentum-proportional weights, per-symbol cap, redistribute excess.
        remaining = dict(eligible)
        budget = total_cap
        while remaining and budget > 1e-12:
            weight_sum = sum(remaining.values())
            capped = []
            for symbol, mom in remaining.items():
                share = budget * mom / weight_sum
                if share >= PER_SYMBOL_CAP:
                    targets[symbol] = PER_SYMBOL_CAP
                    budget -= PER_SYMBOL_CAP
                    capped.append(symbol)
            if not capped:
                for symbol, mom in remaining.items():
                    targets[symbol] = budget * mom / weight_sum
                break
            for symbol in capped:
                del remaining[symbol]
        return targets, vol

    def sell_chunk(self, symbol, qty_held, price, sell_all=False):
        if qty_held <= 0:
            return False
        value = qty_held * price if price else None
        if sell_all or not price or (value is not None and value < 300.0):
            qty = qty_held
        else:
            qty = min(qty_held, CHUNK_USD / price)
        if qty <= 0:
            return False
        return self.post_order(symbol, "sell", qty=qty)

    def flatten(self, positions, prices):
        for symbol in sorted(positions):
            if self.orders_this_cycle >= MAX_ORDERS_PER_CYCLE:
                break
            qty = positions.get(symbol, 0.0)
            if qty > 0:
                self.sell_chunk(symbol, qty, prices.get(symbol))

    # ---------------- main loop ----------------

    def cycle(self):
        self.orders_this_cycle = 0
        now = time.time()
        fresh = self.fetch_prices()
        prices = dict(self.price_cache)
        if fresh:
            self.update_indicators(fresh)

        equity = None
        positions = {}
        try:
            equity = self.get_equity()
        except Exception as exc:
            log(f"account fetch failed: {exc}")
        try:
            positions = self.get_positions()
        except Exception as exc:
            log(f"positions fetch failed: {exc}")

        target = {s: 0.0 for s in self.symbols}
        vol = self.volatility()
        final_window = now >= self.end_utc - FLATTEN_BEFORE_END_SEC

        if equity is not None and not self.state.get("halted"):
            if equity < EQUITY_FLOOR:
                self.state["halted"] = True
                self._save_state()
                log(f"equity guard: eq={equity:.2f} < {EQUITY_FLOOR:.0f}, "
                    "flatten + halt")
            elif equity >= PROFIT_HALT:
                self.state["halted"] = True
                self._save_state()
                log(f"profit lock: eq={equity:.2f} >= {PROFIT_HALT:.0f}, "
                    "flatten + halt")

        if self.state.get("halted") or final_window:
            if final_window and not self.state.get("halted"):
                log("final window: flattening, no new trades")
            self.flatten(positions, prices)
        elif equity is not None and fresh:
            # Trailing stops first; a stopped symbol sits out this cycle.
            stopped = set()
            peaks = self.state.setdefault("peaks", {})
            for symbol in self.symbols:
                qty = positions.get(symbol, 0.0)
                price = prices.get(symbol)
                if qty > 0 and price:
                    peak = float(peaks.get(symbol, 0) or 0)
                    if price > peak:
                        peaks[symbol] = price
                        peak = price
                    if peak > 0 and price < peak * (1.0 - TRAILING_STOP):
                        log(f"trailing stop {symbol}: price={price:.2f} "
                            f"peak={peak:.2f}, selling all + cooldown")
                        if self.sell_chunk(symbol, qty, price, sell_all=True):
                            positions[symbol] = 0.0
                        self.state.setdefault("cooldowns", {})[symbol] = (
                            now + COOLDOWN_SEC)
                        peaks.pop(symbol, None)
                        stopped.add(symbol)
                elif qty <= 0:
                    peaks.pop(symbol, None)
            self._save_state()

            target, vol = self.target_fractions(equity, now)
            diffs = []
            for symbol in self.symbols:
                if symbol in stopped:
                    continue
                price = prices.get(symbol)
                if not price:
                    continue
                current_value = positions.get(symbol, 0.0) * price
                target_value = equity * target.get(symbol, 0.0)
                diffs.append((abs(target_value - current_value), symbol,
                              target_value - current_value))
            diffs.sort(reverse=True)
            for abs_diff, symbol, diff in diffs:
                if self.orders_this_cycle >= MAX_ORDERS_PER_CYCLE:
                    break
                if abs_diff <= HYSTERESIS_USD:
                    continue
                if diff > 0:
                    self.post_order(symbol, "buy")
                else:
                    self.sell_chunk(symbol, positions.get(symbol, 0.0),
                                    prices.get(symbol),
                                    sell_all=(target.get(symbol, 0.0) <= 0.0))
        elif not fresh:
            log("no fresh prices; skipping trades this cycle")

        pos_str = {s: round(q, 8) for s, q in sorted(positions.items()) if q}
        tgt_str = {s: round(f, 4) for s, f in sorted(target.items()) if f}
        eq_str = f"{equity:.2f}" if equity is not None else "?"
        log(f"cycle eq={eq_str} pos={pos_str} target={tgt_str} "
            f"vol={vol:.4%} polls={self.poll_count} "
            f"orders={self.orders_this_cycle} seq={self.state.get('seq', 0)} "
            f"halted={bool(self.state.get('halted'))}")

    def run(self):
        log(f"start symbols={self.symbols} poll={self.poll_sec:.0f}s "
            f"max_frac={self.max_frac} end_utc={self.end_utc:.0f} "
            f"seq={self.state.get('seq', 0)} halted={bool(self.state.get('halted'))}")
        while time.time() < self.end_utc:
            try:
                self.cycle()
            except Exception as exc:  # never die on a bad cycle
                log(f"cycle error: {type(exc).__name__}: {exc}")
            remaining = self.end_utc - time.time()
            if remaining <= 0:
                break
            sleep_for = min(self.poll_sec + self.backoff_sec, remaining)
            try:
                time.sleep(max(0.0, sleep_for))
            except KeyboardInterrupt:
                log("interrupted, exiting")
                return 0
        log("END_UTC reached, exiting")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(Bot().run())
    except KeyboardInterrupt:
        sys.exit(0)
