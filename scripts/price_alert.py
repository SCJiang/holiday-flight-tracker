#!/usr/bin/env python3
"""Price alert checker: runs in GitHub Actions after data/prices.db updates.
Channels: GitHub Issue (assign/mention -> GitHub App push) + Feishu custom bot webhook.
No third-party Python dependencies required.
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
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("DB_PATH", "data/prices.db")
DETAIL_URL = os.environ.get("DETAIL_URL", "https://scjiang.github.io/holiday-flight-tracker/detail.html")
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "SCJiang/holiday-flight-tracker")
GH_ASSIGNEE = os.environ.get("GH_ASSIGNEE", "SCJiang")
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "").strip()
FEISHU_SECRET = os.environ.get("FEISHU_SECRET", "").strip()
if not FEISHU_WEBHOOK and os.path.exists("/root/.config/gh-tracker/feishu_webhook"):
    FEISHU_WEBHOOK = open("/root/.config/gh-tracker/feishu_webhook", encoding="utf-8").read().strip()
if not FEISHU_SECRET and os.path.exists("/root/.config/gh-tracker/feishu_secret"):
    FEISHU_SECRET = open("/root/.config/gh-tracker/feishu_secret", encoding="utf-8").read().strip()

BIZ_MAX_PRICE = 1800
DROP_MIN_AMOUNT = 100
DEDUP_HOURS = 12
ISSUE_LABEL = "price-alert"
ISSUE_BASE_TITLE = "机票价格提醒（自动推送）"
CST = timezone(timedelta(hours=8))


def gh_request(method, path, payload=None):
    url = f"https://api.github.com/repos/{GH_REPO}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {GH_TOKEN}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "price-alert-bot")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    last_err = None
    for _try in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as _he:
            last_err = _he
            if _he.code in (502, 503, 504) and _try < 3:
                time.sleep(3)
                continue
            raise
        except urllib.error.URLError as _ue:
            last_err = _ue
            if _try < 3:
                time.sleep(3)
                continue
            raise


def feishu_send(title, md_lines, template="red"):
    if not FEISHU_WEBHOOK:
        print("[feishu] FEISHU_WEBHOOK not set, skip")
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
    req = urllib.request.Request(FEISHU_WEBHOOK, data=data, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        out = json.loads(resp.read().decode("utf-8") or "{}")
    ok = out.get("StatusCode") == 0 or out.get("code") == 0
    print("[feishu] response:", out)
    return ok


def collect_alerts(conn, dry_state=None):
    econ_items = []
    biz_items = []
    econ_dates = []
    biz_dates = []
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
            SELECT flight_date, flight_no, dep_airport, arr_airport, airline_name, dep_time, arr_time, MIN(CAST(total_price AS INTEGER))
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
                prev_map[(r[0], r[1], r[2], r[3])] = int(round(r[4]))
        hist_map = {r[0]: int(round(r[1])) for r in conn.execute("""
            SELECT flight_date, MIN(CAST(total_price AS INTEGER)) FROM prices
            WHERE cabin=? AND batch_no < ? GROUP BY flight_date
        """, (cab, b1)).fetchall()}

        if cab == "经济舱":
            per_date_best = {}
            for d, fno, da, aa, air, dt, at, price in cur_rows:
                p = int(round(price))
                key = (d, fno, da, aa)
                pp = prev_map.get(key)
                is_new_low = d in hist_map and p < hist_map[d]
                drop = (pp - p) if pp is not None else 0
                info = {"date": d, "fno": fno, "air": air or "", "dep_t": str(dt)[-5:], "arr_t": str(at)[-5:],
                        "price": p, "prev_hist": hist_map.get(d), "drop": drop, "new_low": is_new_low}
                if is_new_low:
                    # Merge into date-level new-low entry (best flight of that date)
                    econ_dates.append(info)
                    per_date_best[d] = info
                elif drop >= DROP_MIN_AMOUNT and d not in per_date_best:
                    econ_items.append(info)
            # keep best flight per new-low date only (cur_rows sorted by price asc so first per date is best)
            dedup_econ_dates = []
            seen_d = set()
            for it in sorted(econ_dates, key=lambda x: x["price"]):
                if it["date"] not in seen_d:
                    seen_d.add(it["date"])
                    dedup_econ_dates.append(it)
            econ_dates = dedup_econ_dates
            # Avoid listing a drop flight that is already shown as the best flight of its date's new-low
            shown_fno = {(it["date"], it["fno"]) for it in econ_dates}
            econ_items = [it for it in econ_items if (it["date"], it["fno"]) not in shown_fno]
            econ_items.sort(key=lambda x: (-x["drop"], x["price"]))
        else:
            for d, fno, da, aa, air, dt, at, price in cur_rows:
                p = int(round(price))
                if p <= BIZ_MAX_PRICE:
                    biz_items.append({"date": d, "fno": fno, "air": air or "", "dep_t": str(dt)[-5:], "arr_t": str(at)[-5:],
                                      "price": p, "hist_min": hist_map.get(d)})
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

    title = "；".join(summary_parts) if summary_parts else "测试提醒"
    md_lines = []
    if econ_dates or econ_items:
        md_lines.append("**【经济舱】**（创新低 / 单轮降价 ≥100 元）")
        for x in econ_dates[:8]:
            md_lines.append(f"- 🔻 **{x['date']}** {x['fno']}（{x['air']} {x['dep_t']}-{x['arr_t']}）含税 **¥{x['price']}**"
                            + (f"（原史低 ¥{x['prev_hist']}）" if x["prev_hist"] else "（首破史低）"))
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


def ensure_label():
    try:
        gh_request("PUT", "/interaction-limits", {"limit": "collaborators_only", "expiry": "one_month"})
    except Exception:
        pass
    try:
        gh_request("POST", "/labels", {"name": ISSUE_LABEL, "color": "d93f0b", "description": "Flight price alerts"})
    except urllib.error.HTTPError as e:
        if e.code != 422:
            raise


def find_open_issue():
    items = gh_request("GET", f"/issues?labels={urllib.parse.quote(ISSUE_LABEL)}&state=open&per_page=20")
    for it in items:
        if "pull_request" not in it:
            return it
    return None


def recent_duplicate(issue_number, fp):
    if not issue_number:
        return False
    comments = gh_request("GET", f"/issues/{issue_number}/comments?per_page=30&page=1")
    # GitHub returns oldest first; check last 30 via last page if many
    if len(comments) == 30:
        last = gh_request("GET", f"/issues/{issue_number}/comments?per_page=1")
        comments = last
    now = datetime.now(timezone.utc)
    for c in comments:
        if f"fp:{fp}" in (c.get("body") or ""):
            ct = datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
            if now - ct < timedelta(hours=DEDUP_HOURS):
                return True
    return False


def send_github(title, md_lines, fp):
    if not GH_TOKEN:
        print("[github] GITHUB_TOKEN not set, skip")
        return
    ensure_label()
    issue = find_open_issue()
    body_md = f"@{GH_ASSIGNEE} " + title + "\n\n" + "\n".join(md_lines).replace(f"]({DETAIL_URL})", f"]({DETAIL_URL})") + f"\n\n<!-- fp:{fp} -->"
    if issue is None:
        gh_request("POST", "/issues", {
            "title": f"{ISSUE_BASE_TITLE}｜{title}"[:250],
            "body": body_md,
            "labels": [ISSUE_LABEL],
            "assignees": [GH_ASSIGNEE],
        })
    else:
        gh_request("PATCH", f"/issues/{issue['number']}", {
            "title": f"{ISSUE_BASE_TITLE}｜{title}"[:250],
        })
        if recent_duplicate(issue["number"], fp):
            print("[github] duplicate fp within 12h, skip comment")
            return
        gh_request("POST", f"/issues/{issue['number']}/comments", {"body": body_md})
    print("[github] issue notification sent")


def main():
    test_mode = "--test" in sys.argv
    dry_run = "--dry-run" in sys.argv
    conn = sqlite3.connect(DB_PATH)
    title, md_lines, fp, triggered = collect_alerts(conn)
    conn.close()

    if test_mode:
        title = "【测试】好价提醒通道已开启"
        md_lines = [
            "**提醒规则已生效：**",
            "- 经济舱（去程 2/2–2/5、回程 2/12–2/13）：创历史新低，或单航班比上一批降价 ≥ ¥100",
            f"- 商务舱：任意监控航班含税总价 ≤ ¥{BIZ_MAX_PRICE}",
            f"- 去重保护：相同好价 {DEDUP_HOURS} 小时内不重复推送",
            "",
            f"这是测试消息（fp:{fp}），正式命中时会按此格式推送。",
            f"[点击查看明细页]({DETAIL_URL})",
        ]
        md_lines_plain = [l.replace("**", "") for l in md_lines]

    if dry_run:
        print(json.dumps({"title": title, "triggered": triggered, "fp": fp, "lines": md_lines}, ensure_ascii=False, indent=2))
        return

    if not test_mode and not triggered:
        print("no alert triggered")
        return

    # For non-test alerts, check GitHub dedup first so both channels stay in sync
    if not test_mode and GH_TOKEN:
        issue = find_open_issue()
        if issue and recent_duplicate(issue["number"], fp):
            print("duplicate within 12h, skip both channels")
            return

    feishu_send(title, md_lines)
    send_github(title, md_lines, fp)


if __name__ == "__main__":
    main()
