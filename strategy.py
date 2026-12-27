"""Jajan Perp Momentum — live bot for predicted-perps-week-01 (stdlib only).

Paper trading on predicted.gg. Scoring is MPPM at gamma=10 over daily UTC
splits, which punishes variance about five times harder than it rewards mean
return, so this bot is built to bank small steady daily gains and sit flat
otherwise (a flat split scores exactly par):

- Universe: BTC/ETH/SOL perpetuals only (`<BASE>-PERP.HYPERLIQUID`,
  asset_class "crypto"). Long or short, but gross exposure never exceeds
  0.60x equity, so liquidation (the -100 floor) is not a realistic outcome.
- Signal: multi-timeframe momentum from Hyperliquid's public API (no key;
  predicted.gg serves no market quotes) — 1h/4h/12h returns plus a 15-minute
  EMA cross must mostly agree, scaled down when realised volatility is high.
- Risk locks per UTC day: flatten and stay flat for the rest of the day at
  +0.50% day gain, -0.70% day loss, or a 0.45% drawdown from the day peak.
  Per position: 1.2% adverse stop, 0.8% trailing retrace from the peak.
- Funding: hourly funding is read from Hyperliquid; new entries that would
  pay extreme funding are skipped and held positions paying extreme funding
  are closed.
- Orders are chunked (<= $4,000 opening, <= $8,000 closing, always under
  the 25%-of-equity single-order cap) and tagged `mf1.<commit8>.<n>` with a
  persistent counter, clearing the >=10 fills and >=80% tagged gates. A
  late-week fallback guarantees the fills gate even if no signal ever fired.
- Robustness: every HTTP call retries with backoff; an order POST whose
  outcome is ambiguous is reconciled against GET /v1/orders before any
  retry; state is persisted atomically so a restart resumes, never re-enters
  blindly or reuses a client_order_id.

Environment (never commit keys):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
  RACE_LIVE      "1" to place orders; anything else is a dry observation run
  RACE_STATE     state file path (default ./race-state.json)
  POLL_SEC       seconds between ticks (default 60)
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

API = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
HL = "https://api.hyperliquid.xyz/info"
UA = "jajan-perp-momentum/1.0"
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 2, 23, 30, tzinfo=timezone.utc)
FILLS_FALLBACK_AT = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
NO_NEW_AFTER = datetime(2027, 1, 2, 18, 0, tzinfo=timezone.utc)

# symbol -> (hyperliquid coin, max target fraction of equity, qty increment)
UNIVERSE = {
    "BTC-PERP.HYPERLIQUID": ("BTC", 0.30, 0.00001),
    "ETH-PERP.HYPERLIQUID": ("ETH", 0.20, 0.0001),
    "SOL-PERP.HYPERLIQUID": ("SOL", 0.15, 0.01),
}
GROSS_CAP = 0.60
OPEN_CHUNK_USD = 4000.0
CLOSE_CHUNK_USD = 8000.0
DAY_GAIN_LOCK = 0.0050
DAY_LOSS_LOCK = -0.0070
DAY_DD_LOCK = 0.0045
STOP_PCT = 0.012
TRAIL_PCT = 0.008
FUNDING_SKIP = 0.0005    # hourly rate paid by the would-be position
FUNDING_EXIT = 0.0010
COOLDOWN_SEC = 2 * 3600


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, payload: Any = None, key: str | None = None,
              timeout: float = 30.0, curl_fallback: bool = True) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": UA}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = Request(url, data=data, headers=headers,
                  method="GET" if payload is None else "POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError:
        raise
    except Exception:
        # predicted.gg truncates some large urllib reads (IncompleteRead)
        # while curl reads the same response cleanly. Fall back for reads
        # and idempotent price queries only; order posts never fall back,
        # they reconcile against the server order list instead.
        if not curl_fallback:
            raise
        import subprocess
        cmd = ["curl", "-sS", "-m", str(int(timeout))]
        for name, value in headers.items():
            cmd += ["-H", f"{name}: {value}"]
        if data is not None:
            cmd += ["-d", data.decode()]
        cmd.append(url)
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout + 10)
        if out.returncode != 0:
            raise RuntimeError(f"curl fallback failed for {url}: {out.stderr[:200]}")
        return json.loads(out.stdout)


def get_with_retry(url: str, payload: Any = None, key: str | None = None,
                   tries: int = 4) -> Any:
    last: Exception | None = None
    for i in range(tries):
        try:
            return http_json(url, payload, key)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            if exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"HTTP {exc.code} {url}: {body}") from exc
            last = RuntimeError(f"HTTP {exc.code} {url}: {body}")
        except Exception as exc:  # timeouts, resets, truncated bodies
            last = exc
        if i + 1 < tries:
            time.sleep((2, 5, 12)[min(i, 2)])
    raise RuntimeError(f"giving up on {url}: {last}")


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "counter": 0, "day": "", "day_start_equity": 0.0,
            "day_peak_equity": 0.0, "locked": False, "lock_reason": "",
            "entries": {}, "cooldown_until": {}, "fills": 0,
            "fallback_done": False,
        }
        if path.is_file():
            try:
                saved = json.loads(path.read_text())
                if isinstance(saved, dict):
                    self.data.update(saved)
            except Exception as exc:
                log(f"state file unreadable ({exc}); starting fresh")

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.path)


class Bot:
    def __init__(self) -> None:
        self.key = os.environ.get("CT_API_KEY", "").strip()
        if not self.key:
            raise RuntimeError("CT_API_KEY is required")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
        self.live = os.environ.get("RACE_LIVE", "0") == "1"
        self.poll = max(20, int(os.environ.get("POLL_SEC", "60")))
        self.state = State(Path(os.environ.get("RACE_STATE", "race-state.json")))
        self.candles: dict[str, list[float]] = {}
        self.candles_at = 0.0
        self.funding: dict[str, float] = {}
        self.funding_at = 0.0
        self.seed_counter()

    # -- predicted.gg -------------------------------------------------
    def account(self) -> float:
        doc = get_with_retry(f"{API}/v1/account", key=self.key)
        equity = float(doc.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"bad equity {equity}")
        return equity

    def positions(self) -> dict[str, float]:
        doc = get_with_retry(f"{API}/v1/positions", key=self.key)
        out: dict[str, float] = {}
        for item in doc.get("items", []):
            qty = float(item.get("qty") or 0.0)
            if qty != 0.0:
                out[str(item["symbol"])] = qty
        return out

    def seed_counter(self) -> None:
        """Never reuse a client_order_id, even if the state file was lost."""
        try:
            doc = get_with_retry(f"{API}/v1/orders?limit=200", key=self.key)
        except Exception as exc:
            log(f"counter seed failed ({exc}); trusting state file")
            return
        pat = re.compile(rf"^mf1\.{self.commit8}\.(\d+)$")
        seen = [int(m.group(1)) for item in doc.get("items", [])
                if (m := pat.match(str(item.get("client_order_id", ""))))]
        if seen and max(seen) > self.state.data["counter"]:
            self.state.data["counter"] = max(seen)
            self.state.save()
        tagged_fills = sum(1 for item in doc.get("items", [])
                           if pat.match(str(item.get("client_order_id", "")))
                           and float(item.get("filled_qty") or 0) > 0)
        if tagged_fills > self.state.data["fills"]:
            self.state.data["fills"] = tagged_fills
            self.state.save()

    def place_order(self, symbol: str, side: str, qty_text: str) -> bool:
        self.state.data["counter"] += 1
        n = self.state.data["counter"]
        self.state.save()  # counter is durable before the order leaves
        client_id = f"mf1.{self.commit8}.{n}"
        payload = {
            "client_order_id": client_id, "symbol": symbol,
            "asset_class": "crypto", "side": side, "type": "market",
            "qty": qty_text, "time_in_force": "gtc",
        }
        if not self.live:
            log(f"DRY {side} {qty_text} {symbol} id={client_id}")
            return True
        for attempt in range(3):
            try:
                doc = http_json(f"{API}/v1/orders", payload, key=self.key, curl_fallback=False)
            except HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:300]
                if exc.code in (400, 403, 404, 422) and "client_order_id" not in body:
                    log(f"order refused {client_id}: HTTP {exc.code} {body}")
                    return False
                if "client_order_id" in body:
                    # Id already used (state was lost): jump the counter.
                    self.state.data["counter"] += 1000
                    self.state.save()
                    log(f"client_order_id reuse; counter jumped, retrying {symbol}")
                    return self.place_order(symbol, side, qty_text)
                log(f"order HTTP {exc.code} {client_id}: {body}; reconciling")
            except Exception as exc:
                log(f"order outcome ambiguous {client_id} ({exc}); reconciling")
            else:
                order = doc.get("order") or {}
                if float(order.get("filled_qty") or 0) > 0 or order.get("status") == "filled":
                    self.state.data["fills"] += 1
                    self.state.save()
                log(f"{side} {qty_text} {symbol} id={client_id} "
                    f"status={order.get('status')} filled={order.get('filled_qty')}")
                return True
            # Ambiguous or server error: did the server accept it?
            if self.order_exists(client_id):
                log(f"reconciled: {client_id} was accepted")
                self.state.data["fills"] += 1
                self.state.save()
                return True
            time.sleep(3 * (attempt + 1))
        log(f"order {client_id} could not be confirmed; not retrying further")
        return False

    def order_exists(self, client_id: str) -> bool:
        try:
            doc = get_with_retry(f"{API}/v1/orders?limit=200", key=self.key)
        except Exception:
            return False
        return any(str(i.get("client_order_id")) == client_id
                   for i in doc.get("items", []))

    # -- market data (Hyperliquid public, no key) ----------------------
    def refresh_candles(self) -> None:
        if time.time() - self.candles_at < 900 and self.candles:
            return
        now_ms = int(time.time() * 1000)
        for symbol, (coin, _cap, _inc) in UNIVERSE.items():
            try:
                rows = get_with_retry(HL, {"type": "candleSnapshot", "req": {
                    "coin": coin, "interval": "15m",
                    "startTime": now_ms - 18 * 3600 * 1000, "endTime": now_ms}})
                closes = [float(r["c"]) for r in rows if float(r["c"]) > 0]
                if len(closes) >= 20:
                    self.candles[symbol] = closes
            except Exception as exc:
                log(f"candle refresh failed {symbol}: {exc}")
        self.candles_at = time.time()

    def refresh_funding(self) -> None:
        if time.time() - self.funding_at < 900 and self.funding:
            return
        try:
            meta, ctxs = get_with_retry(HL, {"type": "metaAndAssetCtxs"})
            coins = {coin for coin, _c, _i in UNIVERSE.values()}
            for unit, ctx in zip(meta.get("universe", []), ctxs):
                if unit.get("name") in coins:
                    self.funding[unit["name"]] = float(ctx.get("funding") or 0.0)
        except Exception as exc:
            log(f"funding refresh failed: {exc}")
        self.funding_at = time.time()

    def mids(self) -> dict[str, float]:
        doc = get_with_retry(HL, {"type": "allMids"})
        out = {}
        for symbol, (coin, _c, _i) in UNIVERSE.items():
            if coin in doc:
                price = float(doc[coin])
                if math.isfinite(price) and price > 0:
                    out[symbol] = price
        return out

    # -- signal ---------------------------------------------------------
    @staticmethod
    def signal(closes: list[float], price: float) -> tuple[int, float]:
        """Direction -1/0/+1 and a 0..1 strength from multi-timeframe momentum."""
        series = closes + [price]
        if len(series) < 50:
            return 0, 0.0
        def ret(bars: int) -> float:
            return series[-1] / series[-1 - bars] - 1.0
        r1h, r4h, r12h = ret(4), ret(16), ret(48)
        def ema(values: list[float], span: int) -> float:
            k = 2.0 / (span + 1)
            acc = values[0]
            for v in values[1:]:
                acc = v * k + acc * (1 - k)
            return acc
        ema_diff = ema(series[-32:], 6) / ema(series[-32:], 18) - 1.0
        votes = [math.copysign(1, x) if abs(x) > t else 0
                 for x, t in ((r1h, 0.0015), (r4h, 0.003), (r12h, 0.005),
                              (ema_diff, 0.001))]
        score = sum(votes)
        # Realised 15m volatility: hot tape -> smaller size, not bigger bets.
        rets = [series[i] / series[i - 1] - 1 for i in range(len(series) - 32, len(series))]
        vol = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else 0.0
        vol_scalar = min(1.0, 0.004 / vol) if vol > 0 else 1.0
        if score >= 3:
            return 1, min(1.0, abs(r4h) / 0.02 + 0.4) * vol_scalar
        if score <= -3:
            return -1, min(1.0, abs(r4h) / 0.02 + 0.4) * vol_scalar
        return 0, 0.0

    # -- trading --------------------------------------------------------
    @staticmethod
    def qty_text(notional: float, price: float, increment: float) -> str:
        qty = math.floor(notional / price / increment) * increment
        decimals = max(0, -int(math.floor(math.log10(increment))))
        return f"{qty:.{decimals}f}"

    def move_toward(self, symbol: str, current_qty: float, target_notional: float,
                    price: float, equity: float, closing: bool) -> None:
        """One chunk per call toward the signed target notional."""
        _coin, _cap, increment = UNIVERSE[symbol]
        current_notional = current_qty * price
        delta = target_notional - current_notional
        if abs(delta) < max(300.0, equity * 0.002):
            return
        chunk = CLOSE_CHUNK_USD if closing else OPEN_CHUNK_USD
        step = math.copysign(min(abs(delta), chunk, equity * 0.20), delta)
        side = "buy" if step > 0 else "sell"
        # A full close sends the exact held quantity in chunks of qty.
        if target_notional == 0.0 and abs(step) >= abs(current_notional) - 1e-9:
            qty = f"{abs(current_qty):.8f}".rstrip("0").rstrip(".")
        else:
            qty = self.qty_text(abs(step), price, increment)
        if float(qty) <= 0:
            return
        if self.place_order(symbol, side, qty):
            entries = self.state.data["entries"]
            if target_notional == 0.0:
                entries.pop(symbol, None)
            elif symbol not in entries:
                entries[symbol] = {"entry": price, "peak": price,
                                   "side": 1 if target_notional > 0 else -1}
            self.state.save()

    def flatten(self, positions: dict[str, float], prices: dict[str, float],
                equity: float, reason: str) -> None:
        for symbol, qty in list(positions.items()):
            if symbol not in UNIVERSE:
                log(f"WARNING unexpected position {symbol} qty={qty}; leaving it")
                continue
            price = prices.get(symbol)
            if price:
                self.move_toward(symbol, qty, 0.0, price, equity, closing=True)
        log(f"flatten ({reason})")

    def tick(self) -> None:
        now = datetime.now(timezone.utc)
        equity = self.account()
        positions = self.positions()
        self.refresh_candles()
        self.refresh_funding()
        prices = self.mids()
        st = self.state.data

        today = now.strftime("%Y-%m-%d")
        if st["day"] != today:
            st.update(day=today, day_start_equity=equity,
                      day_peak_equity=equity, locked=False, lock_reason="")
            self.state.save()
            log(f"new UTC day {today}; day start equity {equity:.2f}")
        st["day_peak_equity"] = max(st["day_peak_equity"], equity)
        day_ret = equity / st["day_start_equity"] - 1.0 if st["day_start_equity"] else 0.0
        dd = 1.0 - equity / st["day_peak_equity"] if st["day_peak_equity"] else 0.0

        gross = sum(abs(q) * prices.get(s, 0.0) for s, q in positions.items())
        log(f"tick equity={equity:.2f} day_ret={day_ret:+.4%} dd={dd:.4%} "
            f"gross={gross / equity:.3f}x fills={st['fills']} "
            f"locked={st['locked']} pos={ {s: round(q, 6) for s, q in positions.items()} }")

        if now >= FLATTEN_AT:
            self.flatten(positions, prices, equity, "deadline flatten")
            return
        if not st["locked"]:
            reason = ""
            if day_ret >= DAY_GAIN_LOCK:
                reason = f"day gain lock {day_ret:+.3%}"
            elif day_ret <= DAY_LOSS_LOCK:
                reason = f"day loss lock {day_ret:+.3%}"
            elif dd >= DAY_DD_LOCK and day_ret > 0:
                reason = f"day drawdown lock {dd:.3%}"
            if reason:
                st["locked"], st["lock_reason"] = True, reason
                self.state.save()
                self.flatten(positions, prices, equity, reason)
                return
        if st["locked"]:
            if positions:
                self.flatten(positions, prices, equity, st["lock_reason"] or "locked")
            return

        # Fills-gate fallback: never end the week invalid for caution alone.
        if (now >= FILLS_FALLBACK_AT and st["fills"] < 12
                and not st["fallback_done"]):
            self.fills_fallback(positions, prices, equity)
            return

        targets: dict[str, float] = {}
        for symbol, (coin, cap, _inc) in UNIVERSE.items():
            price = prices.get(symbol)
            closes = self.candles.get(symbol, [])
            if not price or len(closes) < 50:
                continue
            direction, strength = self.signal(closes, price)
            held = positions.get(symbol, 0.0)
            entry = st["entries"].get(symbol)
            if held != 0.0 and not entry:
                # Adopt a position found after a restart so stop/trailing
                # management still applies to it.
                entry = {"entry": price, "peak": price,
                         "side": 1 if held > 0 else -1}
                st["entries"][symbol] = entry
                self.state.save()
                log(f"{symbol} adopted existing position qty={held} at {price}")
            if held != 0.0 and entry:
                side = 1 if held > 0 else -1
                entry["peak"] = (max(entry["peak"], price) if side > 0
                                 else min(entry["peak"], price))
                adverse = side * (price / entry["entry"] - 1.0)
                retrace = side * (price / entry["peak"] - 1.0)
                funding_paid = side * self.funding.get(coin, 0.0)
                if adverse <= -STOP_PCT or retrace <= -TRAIL_PCT or funding_paid > FUNDING_EXIT:
                    log(f"{symbol} exit: adverse={adverse:+.3%} retrace={retrace:+.3%} "
                        f"funding_paid={funding_paid:.5%}/h")
                    st["cooldown_until"][symbol] = time.time() + COOLDOWN_SEC
                    self.state.save()
                    self.move_toward(symbol, held, 0.0, price, equity, closing=True)
                    continue
                if direction != 0 and direction != side:
                    log(f"{symbol} signal flipped against position; closing")
                    self.move_toward(symbol, held, 0.0, price, equity, closing=True)
                    continue
                targets[symbol] = held * price  # hold; do not pyramid
                continue
            if direction == 0 or time.time() < st["cooldown_until"].get(symbol, 0):
                continue
            # Protect a day that is already most of the way to the gain lock,
            # and do not open fresh risk in the last hours before flattening.
            if day_ret >= 0.0035 or now >= NO_NEW_AFTER:
                continue
            if direction * self.funding.get(coin, 0.0) > FUNDING_SKIP:
                log(f"{symbol} skip: would pay funding "
                    f"{direction * self.funding.get(coin, 0.0):.5%}/h")
                continue
            targets[symbol] = direction * cap * strength * equity

        total = sum(abs(v) for v in targets.values())
        scale = min(1.0, GROSS_CAP * equity / total) if total > 0 else 1.0
        for symbol, target in targets.items():
            price = prices.get(symbol)
            if price:
                self.move_toward(symbol, positions.get(symbol, 0.0),
                                 target * scale, price, equity,
                                 closing=(target == 0.0))
        self.state.save()

    def fills_fallback(self, positions: dict[str, float],
                       prices: dict[str, float], equity: float) -> None:
        """Tiny BTC round trips in chunks until the fills gate is safe."""
        symbol = "BTC-PERP.HYPERLIQUID"
        price = prices.get(symbol)
        if not price:
            return
        held = positions.get(symbol, 0.0)
        st = self.state.data
        if st["fills"] >= 12:
            st["fallback_done"] = True
            self.state.save()
            if held:
                self.move_toward(symbol, held, 0.0, price, equity, closing=True)
            return
        target = equity * 0.09 if held * price < equity * 0.09 else 0.0
        log(f"fills fallback: fills={st['fills']} held_notional={held * price:.0f} target={target:.0f}")
        # $1,500 chunks: ~6 opening fills then ~6 closing fills.
        _coin, _cap, increment = UNIVERSE[symbol]
        delta = target - held * price
        step = math.copysign(min(abs(delta), 1500.0), delta)
        if abs(step) < 200:
            return
        qty = self.qty_text(abs(step), price, increment)
        if float(qty) > 0:
            self.place_order(symbol, "buy" if step > 0 else "sell", qty)

    def run(self) -> int:
        log(f"Jajan Perp Momentum starting live={self.live} commit8={self.commit8} "
            f"deadline={DEADLINE.isoformat()}")
        while datetime.now(timezone.utc) < DEADLINE + _minutes(30):
            try:
                self.tick()
            except Exception as exc:
                log(f"tick error: {exc}")
            time.sleep(self.poll)
        log("race window over; exiting")
        return 0


def _minutes(n: int):
    from datetime import timedelta
    return timedelta(minutes=n)


def selftest() -> int:
    up = [100.0 * (1.001 ** i) for i in range(60)]
    down = [100.0 * (0.999 ** i) for i in range(60)]
    flat = [100.0] * 60
    assert Bot.signal(up, up[-1])[0] == 1
    assert Bot.signal(down, down[-1])[0] == -1
    assert Bot.signal(flat, 100.0)[0] == 0
    assert Bot.qty_text(4000, 90000, 0.00001) == "0.04444"
    assert Bot.qty_text(4000, 150, 0.01) == "26.66"
    print("selftest ok")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    raise SystemExit(Bot().run())
