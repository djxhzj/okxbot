#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OKX 云端单次执行：拉行情 → 判信号 / 出场 → 下单 → 写 docs/state.json

只在 GitHub Actions 里跑，一次调用完成一轮。纯标准库。
密钥从环境变量读（三个独立 Secret，或一个 JSON 也行），不落盘。
"""
import os, json, math, hmac, hashlib, base64, datetime
import urllib.request, urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(ROOT, "config.json")))
BASE = os.environ.get("OKX_BASE", "https://www.okx.com")
DEMO = bool(CFG.get("demo", True))
COINS = CFG["coins"]
LEVER = int(CFG["lever"])
MAF, MAS = int(CFG["ma_fast"]), int(CFG["ma_slow"])
TP, SL, TRAIL, HOLD = float(CFG["tp"]), float(CFG["sl"]), float(CFG["trail"]), int(CFG["hold"])
MAX_M, MAX_ALL = float(CFG["max_margin_pct"]), float(CFG["max_total_margin_pct"])
BAR = CFG.get("bar", "1H")
STATE_PATH = os.path.join(ROOT, "docs", "state.json")
LOG = []


def log(msg):
    LOG.append("%s %s" % (datetime.datetime.now(datetime.timezone.utc).strftime("%m-%d %H:%M"), msg))


def creds():
    raw = (os.environ.get("OKX_DEMO_KEY") or "").strip()
    if raw:
        d = json.loads(raw)
        k, s, p = d.get("api_key") or d.get("apiKey"), d.get("secret") or d.get("secretKey"), d.get("passphrase")
    else:
        k = (os.environ.get("OKX_API_KEY") or "").strip()
        s = (os.environ.get("OKX_SECRET") or "").strip()
        p = (os.environ.get("OKX_PASSPHRASE") or "").strip()
    if not (k and s and p):
        raise RuntimeError("三个 Secret 没配全：OKX_API_KEY / OKX_SECRET / OKX_PASSPHRASE")
    return k, s, p


def _ts():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def call(method, path, body=None):
    k, s, p = creds()
    b = json.dumps(body, separators=(",", ":")) if body is not None else ""
    t = _ts()
    sig = base64.b64encode(hmac.new(s.encode(), (t + method + path + b).encode(), hashlib.sha256).digest()).decode()
    req = urllib.request.Request(BASE + path, data=b.encode() if b else None, method=method)
    for h, v in (("OK-ACCESS-KEY", k), ("OK-ACCESS-SIGN", sig), ("OK-ACCESS-TIMESTAMP", t),
                 ("OK-ACCESS-PASSPHRASE", p), ("Content-Type", "application/json")):
        req.add_header(h, v)
    if DEMO:
        req.add_header("x-simulated-trading", "1")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            j = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode() or "{}")
        except Exception:
            raise RuntimeError("%s → HTTP %s" % (path, e.code))
    if str(j.get("code")) != "0":
        raise RuntimeError("%s → %s %s" % (path, j.get("code"), j.get("msg")))
    return j.get("data") or []


def pub(path):
    with urllib.request.urlopen(BASE + path, timeout=25) as r:
        j = json.loads(r.read().decode())
    if str(j.get("code")) != "0":
        raise RuntimeError("%s → %s" % (path, j.get("msg")))
    return j.get("data") or []


def inst(coin):
    return "%s-USDT-SWAP" % coin


def meta(iid):
    d = pub("/api/v5/public/instruments?instType=SWAP&instId=%s" % iid)
    return d[0] if d else None


def candles(iid, limit=120):
    d = pub("/api/v5/market/candles?instId=%s&bar=%s&limit=%d" % (iid, BAR, limit))
    return list(reversed(d))


def last_px(iid):
    d = pub("/api/v5/market/ticker?instId=%s" % iid)
    return float(d[0]["last"]) if d else 0.0


def pos_mode():
    try:
        d = call("GET", "/api/v5/account/config")
        return (d[0].get("posMode") if d else "") or "net_mode"
    except Exception:
        return "net_mode"


def balance():
    d = call("GET", "/api/v5/account/balance?ccy=USDT")
    if not d:
        return 0.0
    for x in d[0].get("details", []):
        if x.get("ccy") == "USDT":
            return float(x.get("availBal") or x.get("cashBal") or 0)
    return float(d[0].get("totalEq") or 0)


def positions():
    return call("GET", "/api/v5/account/positions?instType=SWAP")


def set_lever(iid, pm):
    body = {"instId": iid, "lever": str(LEVER), "mgnMode": "isolated"}
    if pm == "long_short_mode":
        body["posSide"] = "long"
        call("POST", "/api/v5/account/set-leverage", body)
        body["posSide"] = "short"
        call("POST", "/api/v5/account/set-leverage", body)
    else:
        call("POST", "/api/v5/account/set-leverage", body)


def q_sz(x, lot):
    lot = float(lot or "1")
    n = math.floor(x / lot + 1e-9) * lot
    s = ("%.10f" % n).rstrip("0").rstrip(".")
    return s if s and float(s) > 0 else ""


def open_market(iid, side, sz, pm):
    body = {"instId": iid, "tdMode": "isolated", "side": side, "ordType": "market", "sz": sz}
    if pm == "long_short_mode":
        body["posSide"] = "long" if side == "buy" else "short"
    return call("POST", "/api/v5/trade/order", body)


def close_market(iid, side, sz, pm):
    body = {"instId": iid, "tdMode": "isolated", "side": side, "ordType": "market",
            "sz": sz, "reduceOnly": True}
    if pm == "long_short_mode":
        body["posSide"] = "long" if side == "sell" else "short"
        body.pop("reduceOnly", None)
    return call("POST", "/api/v5/trade/order", body)


def sl_algo(iid, side, sz, trig, pm):
    body = {"instId": iid, "tdMode": "isolated", "side": side, "ordType": "conditional",
            "sz": sz, "reduceOnly": True, "slTriggerPx": str(trig), "slOrdPx": "-1"}
    if pm == "long_short_mode":
        body["posSide"] = "long" if side == "sell" else "short"
        body.pop("reduceOnly", None)
    return call("POST", "/api/v5/trade/order-algo", body)


def sma(x, w):
    if len(x) < w:
        return None
    return sum(x[-w:]) / w


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {"peak": {}, "log": []}


def save_state(st):
    st["log"] = (st.get("log") or [])[:40]
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def main():
    st = load_state()
    st.pop("error", None)
    st.pop("last", None)
    peak = st.get("peak") or {}
    own = set(st.get("own") or [])
    pm = pos_mode()
    bal = balance()
    pos = positions()
    held = {p["instId"]: p for p in pos if float(p.get("pos") or 0) != 0}

    margin = bal * MAX_M / 100.0
    total_margin = sum(float(p.get("margin") or 0) for p in pos)

    for iid, p in list(held.items()):
        if iid not in own:
            continue
        net = float(p.get("pos") or 0)
        long_ = net > 0
        entry = float(p.get("avgPx") or 0)
        cur = last_px(iid)
        if not cur or not entry:
            continue
        gain = (cur / entry - 1) * (1 if long_ else -1) * 100
        pk = max(float(peak.get(iid, entry)), cur) if long_ else min(float(peak.get(iid, entry)), cur)
        peak[iid] = pk
        back = (pk / cur - 1) * 100 if long_ else (cur / pk - 1) * 100
        bars = int((datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000 - float(p.get("cTime") or 0)) / 3600000)
        reason = None
        if gain <= -SL:
            reason = "止损 %.2f%%" % gain
        elif gain >= TP:
            reason = "止盈 %.2f%%" % gain
        elif gain > 0.15 and back >= TRAIL:
            reason = "回落 %.2f%%（最高 %.2f%%）" % (back, gain)
        elif bars >= HOLD:
            reason = "到期 %d 根" % bars
        if reason:
            try:
                close_market(iid, "sell" if long_ else "buy", str(abs(net)), pm)
                log("平 %s %s｜%s" % (iid, "多" if long_ else "空", reason))
                peak.pop(iid, None)
                own.discard(iid)
            except Exception as e:
                log("平仓失败 %s：%s" % (iid, e))

    held = {p["instId"] for p in positions() if float(p.get("pos") or 0) != 0}
    for coin in COINS:
        iid = inst(coin)
        if iid in held:
            continue
        if len(held) and total_margin + margin > bal * MAX_ALL / 100.0:
            log("达到总占用上限，跳过 %s" % iid)
            continue
        try:
            cs = candles(iid)
            if len(cs) < MAS + 3:
                continue
            cl = [float(r[4]) for r in cs[:-1]]
            f1, s1 = sma(cl, MAF), sma(cl, MAS)
            f0, s0 = sma(cl[:-1], MAF), sma(cl[:-1], MAS)
            if None in (f1, s1, f0, s0):
                continue
            sig = 0
            if f0 <= s0 and f1 > s1:
                sig = 1
            elif f0 >= s0 and f1 < s1:
                sig = -1
            if not sig:
                continue
            m = meta(iid)
            px = last_px(iid)
            lot, ct = (m.get("lotSz") or "1"), float(m.get("ctVal") or 1)
            sz = q_sz(margin * LEVER / (px * ct), lot)
            if not sz:
                log("%s 仓位算出来是 0，跳过" % iid)
                continue
            set_lever(iid, pm)
            side = "buy" if sig > 0 else "sell"
            open_market(iid, side, sz, pm)
            log("开 %s %s %s张 @%.6g（信号 %+.0f）" % (iid, "多" if sig > 0 else "空", sz, px, sig))
            trig = px * (1 - SL / 100) if sig > 0 else px * (1 + SL / 100)
            try:
                sl_algo(iid, "sell" if sig > 0 else "buy", sz, round(trig, 6), pm)
            except Exception as e:
                log("挂止损失败 %s：%s" % (iid, e))
            peak[iid] = px
            own.add(iid)
            held.add(iid)
        except Exception as e:
            log("处理 %s 出错：%s" % (iid, e))

    pos = positions()
    hist = (LOG[::-1] + (st.get("log") or []))[:40]
    out = {
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "mode": "模拟盘" if DEMO else "实盘",
        "pos_mode": pm,
        "balance": round(bal, 4),
        "lever": LEVER,
        "cfg": {"ma": "%d/%d" % (MAF, MAS), "bar": BAR, "tp": TP, "sl": SL, "trail": TRAIL, "hold": HOLD},
        "positions": [{
            "inst": p["instId"],
            "side": "多" if float(p.get("pos") or 0) > 0 else "空",
            "sz": p.get("pos"),
            "entry": p.get("avgPx"),
            "upl": p.get("upl"),
            "uplRatio": round(float(p.get("uplRatio") or 0) * 100, 2),
        } for p in pos if float(p.get("pos") or 0) != 0],
        "log": hist,
    }
    st.update(out)
    st["peak"] = peak
    st["own"] = sorted(own)
    save_state(st)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        out = {"ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
               "mode": "模拟盘" if DEMO else "实盘", "error": str(e)[:300], "log": LOG}
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("ERR", e)
        raise
