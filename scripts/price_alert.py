#!/usr/bin/env python3
"""Feishu-only price alert checker. Runs after fare sync push.
Rules: economy new historical low or single-round drop >= 100; business total <= 1800.
Dedup: identical alert set suppressed within 12h via local state file.
Webhook read from env FEISHU_WEBHOOK or local 0600 file (never committed to repo).
"""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("DB_PATH", "data/prices.db")
DETAIL_URL = os.environ.get("DETAIL_URL", "https://scjiang.github.io/holiday-flight-tracker/detail.html")
STATE_PATH = os.environ.get("ALERT_STATE_PATH", "/root/.config/gh-tracker/alert_state.json")
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "").strip()
FEISHU_SECRET = os.environ.get("FEISHU_SECRET", "").strip()
if not FEISHU_WEBHOOK and os.path.exists("/root/.config/gh-tracker/feishu_webhook"):
    FEISHU_WEBHOOK = open("/root/.config/gh-tracker/feishu_webhook", encoding="utf-8").read().strip()
if not FEISHU_SECRET and os.path.exists("/root/.config/gh-tracker/feishu_secret"):
    FEISHU_SECRET = open("/root/.config/gh-tracker/feishu_secret", encoding="utf-8").read().strip()

BIZ_MAX_PRICE = 1800
DROP_MIN_AMOUNT = 100
DEDUP_HOURS = 12


def feishu_send(title, md_lines, template="red"):
    if not FEISHU_WEBHOOK:
        print("[feishu] FEISHU_WEBHOOK not configured, skip")
        return False
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": f"机票价格提醒｜{title}"}, "template": template},
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(md_lines)}},
                {"tag": "action", "actions": [{
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "打开明细页查看"},
                    "url": DETAIL_URL,
                    "type": "primary",
                }]},
            ],
        },
    }
    if FEISHU_SECRET:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{FEISHU_SECRET}"
        sign = base64.b64encode(hmac.new(string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256).digest()).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(FEISHU_WEBHOOK, data=data, method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                out = json.loads(resp.read().decode("utf-8") or "{}")
            ok = out.get("StatusCode") == 0 or out.get("code") == 0
            print("[feishu] response:", out)
            return ok
        except Exception as e:
            last_err = e
            time.sleep(2)
    print("[feishu] error:", last_err)
    return False


def collect_alerts(conn):
    econ_items, econ_dates, biz_items = [], [], []
    summary_parts = []

    for cab in ("经济舱", "商务舱"):
        batches = [r[0] for r in conn.execute(
            "SELECT DISTINCT batch_no FROM prices WHERE cabin=? ORDER BY batch_no DESC LIMIT 2", (cab,)
        ).fetchall()]
        if not batches:
            continue
        b1 = batches[0]
        b2 = batches[1] if len(batches) > 1 else None
        cur_rows = conn.execute("""
            SELECT flight_date, flight_no, dep_airport, arr_airport, airline_name, dep_time, arr_time,
                   MIN(CAST(total_price AS INTEGER))
            FROM prices WHERE cabin=? AND batch_no=?
            GROUP BY flight_date, flight_no, dep_airport, arr_airport
            ORDER BY MIN(CAST(total_price AS INTEGER)) ASC
        """, (cab, b1)).fetchall()
        prev_map = {}
        if b2 is not None:
            for r in conn.execute("""
                SELECT flight_date, flight_no, dep_airport, arr_airport, MIN(CAST(total_price AS INTEGER))
                FROM prices WHERE cabin=? AND batch_no=?
                GROUP BY flight_date, flight_no, dep_airport, arr_airport
            """, (cab, b2)).fetchall():
                prev_map[(r[0], r[1], r[2], r[3])] = int(r[4])
        hist_map = {r[0]: int(r[1]) for r in conn.execute("""
            SELECT flight_date, MIN(CAST(total_price AS INTEGER)) FROM prices
            WHERE cabin=? AND batch_no < ? GROUP BY flight_date
        """, (cab, b1)).fetchall()}

        if cab == "经济舱":
            new_lows = []
            drops = []
            for d, fno, da, aa, air, dt, at, price in cur_rows:
                p = int(price)
                key = (d, fno, da, aa)
                pp = prev_map.get(key)
                is_new_low = d in hist_map and p < hist_map[d]
                drop = (pp - p) if pp is not None else 0
                info = {"date": d, "fno": fno, "air": air or "", "dep_t": str(dt)[-5:], "arr_t": str(at)[-5:],
                        "price": p, "prev_hist": hist_map.get(d), "drop": drop, "new_low": is_new_low}
                if is_new_low:
                    new_lows.append(info)
                elif drop >= DROP_MIN_AMOUNT:
                    drops.append(info)
            seen_d = set()
            for it in sorted(new_lows, key=lambda x: x["price"]):
                if it["date"] not in seen_d:
                    seen_d.add(it["date"])
                    econ_dates.append(it)
            shown_fno = {(it["date"], it["fno"]) for it in econ_dates}
            econ_items = sorted([it for it in drops if (it["date"], it["fno"]) not in shown_fno], key=lambda x: (-x["drop"], x["price"]))
        else:
            for d, fno, da, aa, air, dt, at, price in cur_rows:
                p = int(price)
                if p <= BIZ_MAX_PRICE:
                    biz_items.append({"date": d, "fno": fno, "air": air or "", "dep_t": str(dt)[-5:], "arr_t": str(at)[-5:], "price": p})
            biz_items.sort(key=lambda x: (x["date"], x["price"]))

    if econ_dates:
        summary_parts.append(f"经济创新低 {len(econ_dates)} 天最低 ¥{min(x['price'] for x in econ_dates)}")
    if econ_items:
        summary_parts.append(f"单轮大降 {len(econ_items)} 班最高省 ¥{max(x['drop'] for x in econ_items)}")
    if biz_items:
        summary_parts.append(f"商务特价 {len(biz_items)} 班最低 ¥{min(x['price'] for x in biz_items)}")

    fp_raw = json.dumps({
        "e": sorted([f"{x['date']}|{x['fno']}|{x['price']}" for x in econ_dates + econ_items]),
        "b": sorted([f"{x['date']}|{x['fno']}|{x['price']}" for x in biz_items]),
    }, sort_keys=True)
    fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:12]

    title = "；".join(summary_parts) if summary_parts else "好价提醒"
    md_lines = []
    if econ_dates or econ_items:
        md_lines.append("**【经济舱】**（创新低 / 单轮降价 ≥100 元）")
        for x in econ_dates[:8]:
            md_lines.append(f"- 🔻 **{x['date']}** {x['fno']}（{x['air']} {x['dep_t']}-{x['arr_t']}）含税 **¥{x['price']}**"
                            + (f"（原史低 ¥{x['prev_hist']}）" if x["prev_hist"] else ""))
        for x in econ_items[:8]:
            md_lines.append(f"- ⬇️ **{x['date']}** {x['fno']}（{x['air']} {x['dep_t']}-{x['arr_t']}）含税 **¥{x['price']}**，本批降 **¥{x['drop']}**")
        md_lines.append("")
    if biz_items:
        md_lines.append(f"**【商务舱特价】**（含税 ≤ ¥{BIZ_MAX_PRICE}）")
        for x in biz_items[:12]:
            md_lines.append(f"- ✈️ **{x['date']}** {x['fno']}（{x['air']} {x['dep_t']}-{x['arr_t']}）含税 **¥{x['price']}**")
        md_lines.append("")
    md_lines.append(f"[点击查看完整明细与走势]({DETAIL_URL})")
    return title, md_lines, fp, bool(econ_dates or econ_items or biz_items)


def is_duplicate(fp):
    try:
        st = json.load(open(STATE_PATH, encoding="utf-8"))
        if st.get("fp") == fp and (time.time() - float(st.get("ts", 0))) < DEDUP_HOURS * 3600:
            return True
    except Exception:
        pass
    return False


def mark_sent(fp):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"fp": fp, "ts": time.time()}, f)
        os.chmod(STATE_PATH, 0o600)
    except Exception as e:
        print("[state] save error:", e)


def main():
    test_mode = "--test" in sys.argv
    dry_run = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB_PATH)
    title, md_lines, fp, triggered = collect_alerts(conn)
    conn.close()

    if dry_run:
        print(json.dumps({"title": title, "triggered": triggered, "fp": fp, "lines": md_lines}, ensure_ascii=False, indent=2))
        return

    if not test_mode:
        if not triggered:
            print("no alert triggered")
            return
        if is_duplicate(fp):
            print("duplicate within 12h, skip")
            return

    if feishu_send(title, md_lines):
        mark_sent(fp)
        print("FEISHU_SENT_OK")


if __name__ == "__main__":
    main()
