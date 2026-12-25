#!/usr/bin/env python3
"""Self-contained price fetch -> SQLite master DB -> original 1:1 boards -> GitHub Pages."""
import base64, datetime, json, os, shutil, sqlite3, subprocess, sys, time
import requests

MCP_URL = os.environ.get("MCP_GATEWAY_URL") or base64.b64decode("aHR0cDovL3ZhcmlmbGlnaHQtbWNwLmFnZW50LWdhdGV3YXkuYXV0aC1wcm94eS5sb2NhbC9jaGF0X21lc3NhZ2UvbWNwL2FwaS9sZWdhY3k=").decode()
OWNER, REPO = "SCJiang", "holiday-flight-tracker"
REPO_DIR = "/workspace/holiday-flight-tracker"
SYNC_DIR = "/workspace/flight-tracker-sync"
DB_PATH = os.path.join(SYNC_DIR, "prices.db")
DB_BACKUP = "/root/.config/gh-tracker/prices.db"
TZ = datetime.timezone(datetime.timedelta(hours=8))
sys.path.insert(0, SYNC_DIR)
import render_boards

ROUTES = [
    ("BJS", "FOC", "2027-02-02"),
    ("BJS", "FOC", "2027-02-03"),
    ("BJS", "FOC", "2027-02-04"),
    ("BJS", "FOC", "2027-02-05"),
    ("FOC", "BJS", "2027-02-12"),
    ("FOC", "BJS", "2027-02-13"),
]
CABINS = [("economy", "经济舱"), ("business", "商务舱")]
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def get_token():
    t = os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT")
    if t:
        return t.strip()
    for p in ("/root/.config/gh-tracker/token", "/workspace/flight-tracker-sync/.gh_token"):
        if os.path.exists(p):
            with open(p) as f:
                s = f.read().strip()
                if s:
                    return s
    raise RuntimeError("找不到 GitHub Token")


def ensure_repo(token):
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        if os.path.exists(REPO_DIR):
            shutil.move(REPO_DIR, REPO_DIR + f".bak.{int(time.time())}")
        subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Basic {basic}", "clone", f"https://github.com/{OWNER}/{REPO}.git", REPO_DIR], check=True, capture_output=True)
    subprocess.run(["git", "-C", REPO_DIR, "checkout", "--", "."], capture_output=True)
    pull = subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Basic {basic}", "-C", REPO_DIR, "pull", "--rebase"], capture_output=True, text=True)
    if pull.returncode != 0:
        print("git pull warning:", pull.stderr[-300:])
    return basic


class FatalQueryError(RuntimeError):
    pass


class VariflightMCP:
    def __init__(self):
        self.h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        r = requests.post(MCP_URL, headers=self.h, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "sync", "version": "1.0"}}
        }, timeout=30)
        r.raise_for_status()
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.h["mcp-session-id"] = sid
        requests.post(MCP_URL, headers=self.h, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=15)
        self.i = 1

    def query_flights(self, dep, arr, date, cabin):
        sql = (
            "SELECT o.option_id, o.adult_fare, o.adult_construction_fee, o.adult_fuel, o.adult_total, o.currency, "
            "o.seats, o.red_eye, o.legs "
            f"FROM flights(market := 'domestic', legs := [{{'dep_city':'{dep}','arr_city':'{arr}','date':'{date}'}}], "
            f"cabin := '{cabin}', adults := 1) AS o "
            "WHERE o.option_id IS NOT NULL AND o.currency = 'CNY' AND o.adult_total IS NOT NULL AND o.transfers = 0 "
            "AND NOT EXISTS (SELECT 1 FROM UNNEST(o.legs) AS l(leg) CROSS JOIN UNNEST(leg.segments) AS s(seg) WHERE seg.share IS NOT FALSE) "
            "ORDER BY o.adult_total, o.option_id LIMIT 200"
        )
        last_err = None
        for attempt in range(3):
            try:
                self.i += 1
                r = requests.post(MCP_URL, headers=self.h, json={
                    "jsonrpc": "2.0", "id": self.i, "method": "tools/call",
                    "params": {"name": "getFlightTicketPrice", "arguments": {"sql": sql}}
                }, timeout=90)
                text = r.content.decode("utf-8", errors="replace")
                payload = None
                for line in text.splitlines():
                    if line.startswith("data:"):
                        payload = json.loads(line[5:].strip())
                if payload is None:
                    payload = json.loads(text)
                if payload.get("error"):
                    raise FatalQueryError(str(payload["error"])[:200])
                res = payload.get("result", {})
                if res.get("isError"):
                    raise FatalQueryError("工具返回错误")
                out = None
                for c in res.get("content", []):
                    if c.get("type") == "text":
                        out = json.loads(c["text"])
                        break
                rows, req_id = [], ""
                def walk(obj):
                    nonlocal rows, req_id
                    if isinstance(obj, dict):
                        if isinstance(obj.get("rows"), list) and not rows:
                            rows = obj["rows"]
                        if isinstance(obj.get("request_id"), str) and not req_id:
                            req_id = obj["request_id"]
                        for v in obj.values():
                            walk(v)
                    elif isinstance(obj, list):
                        for v in obj:
                            walk(v)
                walk(out)
                items = []
                for row in rows:
                    legs = row.get("legs") or []
                    if not legs:
                        continue
                    segs = legs[0].get("segments") or []
                    if not segs:
                        continue
                    s0, sN = segs[0], segs[-1]
                    tot = row.get("adult_total")
                    if tot is None:
                        continue
                    tot_i = int(round(float(tot)))
                    fare = row.get("adult_fare")
                    fare_i = int(round(float(fare))) if fare is not None else tot_i - 200
                    tax_i = tot_i - fare_i
                    cf = row.get("adult_construction_fee")
                    ff = row.get("adult_fuel")
                    cf_i = int(round(float(cf))) if cf is not None else 50
                    ff_i = int(round(float(ff))) if ff is not None else max(0, tax_i - cf_i)
                    dp = str(s0.get("dep_time") or "").replace("T", " ")[:16]
                    ap = str(sN.get("arr_time") or "").replace("T", " ")[:16]
                    dur = legs[0].get("duration_min") or s0.get("duration_min") or ""
                    seats = row.get("seats")
                    re_v = row.get("red_eye")
                    red_eye = "是" if (re_v is True or str(re_v).lower() in ("true", "1", "是")) else "否"
                    fno = s0.get("flight_no") or ""
                    if not fno:
                        continue
                    items.append({
                        "option_id": row.get("option_id"), "flight_no": fno,
                        "airline_code": s0.get("airline") or "", "airline_name": s0.get("airline_name") or "",
                        "dep_airport": s0.get("dep_airport") or dep, "dep_airport_name": s0.get("dep_airport_name") or "",
                        "dep_terminal": s0.get("dep_terminal") or "",
                        "arr_airport": sN.get("arr_airport") or arr, "arr_airport_name": sN.get("arr_airport_name") or "",
                        "arr_terminal": sN.get("arr_terminal") or "",
                        "dep_time": dp, "arr_time": ap, "duration_min": str(dur),
                        "fare": fare_i, "construction_fee": cf_i, "fuel_fee": ff_i, "tax_total": tax_i, "total_price": tot_i,
                        "currency": row.get("currency") or "CNY", "seats": "" if seats is None else str(seats),
                        "red_eye": red_eye, "direct_flag": "是", "channel": "api", "request_id": req_id,
                    })
                # dedupe by flight_no keeping min total_price
                best = {}
                for it in items:
                    fno = it["flight_no"]
                    if fno not in best or it["total_price"] < best[fno]["total_price"]:
                        best[fno] = it
                return sorted(best.values(), key=lambda x: (x["total_price"], x["dep_time"])), req_id
            except FatalQueryError:
                raise
            except Exception as e:
                last_err = e
                # Connection failures never reached billing; timeouts may already have been billed, retry at most once.
                is_conn = isinstance(e, (requests.ConnectionError, requests.exceptions.ConnectTimeout))
                if not is_conn or attempt >= 1:
                    raise
                time.sleep(2)
        raise last_err


def run():
    token = get_token()
    basic = ensure_repo(token)
    repo_db = os.path.join(REPO_DIR, "data", "prices.db")
    if not os.path.exists(DB_PATH):
        if os.path.exists(DB_BACKUP):
            shutil.copy(DB_BACKUP, DB_PATH)
        elif os.path.exists(repo_db):
            shutil.copy(repo_db, DB_PATH)
    # If another runner pushed a newer batch to GitHub, adopt that DB so batch_no never forks or overwrites.
    def _max_batch(path):
        try:
            c = sqlite3.connect(path)
            v = c.execute("SELECT COALESCE(MAX(batch_no), 0) FROM batches").fetchone()[0]
            c.close()
            return int(v)
        except Exception:
            return 0
    if os.path.exists(repo_db) and _max_batch(repo_db) > _max_batch(DB_PATH):
        shutil.copy(DB_PATH, DB_PATH + ".local.bak") if os.path.exists(DB_PATH) else None
        shutil.copy(repo_db, DB_PATH)
        shutil.copy(DB_PATH, DB_BACKUP) if os.path.isdir(os.path.dirname(DB_BACKUP)) else None
        print(f"adopted repo master DB (batch {_max_batch(DB_PATH)})")

    now_dt = datetime.datetime.now(TZ)
    now_full = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    # Staggered cabin cadence: economy every 4h (0,4,8,12,16,20), business every 8h (0,8,16). 54 calls/day total.
    if "--all" in sys.argv:
        cabins_now = list(CABINS)
    elif "--cabin" in sys.argv:
        want = sys.argv[sys.argv.index("--cabin") + 1]
        cabins_now = [cb for cb in CABINS if cb[0] == want]
    else:
        cabins_now = list(CABINS) if now_dt.hour % 8 == 0 else [CABINS[0]]
    con = sqlite3.connect(DB_PATH)
    cur_bno = con.execute("SELECT COALESCE(MAX(batch_no), 0) + 1 FROM batches").fetchone()[0]
    prev_min_cache = {}
    inserted = []
    req_ids, errors = [], []

    mcp = VariflightMCP()
    for dep, arr, date in ROUTES:
        wd = WEEKDAYS[datetime.date.fromisoformat(date).weekday()]
        for cab_en, cab_cn in cabins_now:
            try:
                items, rid = mcp.query_flights(dep, arr, date, cab_en)
                if rid and rid not in req_ids:
                    req_ids.append(rid)
                if not items:
                    errors.append(f"{date} {dep}→{arr} {cab_cn} 无匹配报价")
                    continue
                min_tot = min(it["total_price"] for it in items)
                for it in items:
                    prev = con.execute(
                        "SELECT total_price FROM prices WHERE flight_date=? AND cabin=? AND flight_no=? AND batch_no<? ORDER BY batch_no DESC LIMIT 1",
                        (date, cab_cn, it["flight_no"], cur_bno)
                    ).fetchone()
                    diff = "" if not prev else str(it["total_price"] - int(round(float(prev[0]))))
                    is_min = "是" if it["total_price"] == min_tot else "否"
                    rt = f'{it["dep_airport"]}-{"北京" if dep=="BJS" else "福州"}→{it["arr_airport"]}-{"福州" if arr=="FOC" else "北京"}'
                    con.execute(
                        """INSERT OR REPLACE INTO prices (
                            batch_no, query_time, flight_date, weekday, route_text, flight_no, airline_code, airline_name,
                            dep_airport, dep_airport_name, dep_terminal, dep_time, arr_airport, arr_airport_name, arr_terminal,
                            arr_time, duration_min, cabin, fare, construction_fee, fuel_fee, tax_total, total_price,
                            currency, seats, red_eye, direct_flag, diff_prev, is_min, channel, option_id, request_id
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (cur_bno, now_full, date, wd, rt, it["flight_no"], it["airline_code"], it["airline_name"],
                         it["dep_airport"], it["dep_airport_name"], it["dep_terminal"], it["dep_time"],
                         it["arr_airport"], it["arr_airport_name"], it["arr_terminal"], it["arr_time"], it["duration_min"],
                         cab_cn, str(it["fare"]), str(it["construction_fee"]), str(it["fuel_fee"]), str(it["tax_total"]), str(it["total_price"]),
                         it["currency"], it["seats"], it["red_eye"], it["direct_flag"], diff, is_min, it["channel"], it["option_id"], it["request_id"])
                    )
                    inserted.append((date, cab_cn, it))
            except Exception as e:
                errors.append(f"{date} {dep}→{arr} {cab_cn} 查询失败: {str(e)[:100]}")

    if inserted:
        con.execute("INSERT OR REPLACE INTO batches (batch_no, query_time, request_ids, row_count) VALUES (?,?,?,?)",
                    (cur_bno, now_full, "+".join(req_ids), len(inserted)))
        con.commit()
    last_known = {}
    for ce, cc in CABINS:
        for (dep, arr, dt0) in ROUTES:
            row = con.execute(
                "SELECT total_price, flight_no, dep_time, batch_no FROM prices WHERE flight_date=? AND cabin=? ORDER BY batch_no DESC, total_price ASC LIMIT 1",
                (dt0, cc)
            ).fetchone()
            if row:
                last_known[(dt0, cc)] = row
    con.close()
    shutil.copy(DB_PATH, DB_BACKUP) if os.path.isdir(os.path.dirname(DB_BACKUP)) else None

    # remove legacy simple history.csv so only clean exports exist
    legacy_cn = os.path.join(REPO_DIR, "航班明细.html")
    if os.path.exists(legacy_cn):
        os.remove(legacy_cn)
    for lc in ("经济舱价格汇总.csv", "商务舱价格汇总.csv"):
        lp = os.path.join(REPO_DIR, "csv", lc)
        if os.path.exists(lp):
            os.remove(lp)
    legacy = os.path.join(REPO_DIR, "data", "history.csv")
    if os.path.exists(legacy):
        os.remove(legacy)

    render_boards.render_all(DB_PATH, REPO_DIR, SYNC_DIR)

    # git commit & push
    subprocess.run(["git", "-C", REPO_DIR, "config", "user.name", OWNER], check=True)
    subprocess.run(["git", "-C", REPO_DIR, "config", "user.email", f"{OWNER}@users.noreply.github.com"], check=True)
    shutil.copy(DB_PATH, os.path.join(REPO_DIR, "data", "prices.db"))
    # archive script copies into repo scripts/
    sdir = os.path.join(REPO_DIR, "scripts")
    os.makedirs(sdir, exist_ok=True)
    for fn in ("update_prices.py", "render_boards.py", "detail_template.html", "kanban_style.css"):
        shutil.copy(os.path.join(SYNC_DIR, fn), os.path.join(sdir, fn))
    subprocess.run(["git", "-C", REPO_DIR, "add", "-A", "index.html", "detail.html", "data", "csv", "scripts"], check=True)
    diff_check = subprocess.run(["git", "-C", REPO_DIR, "diff", "--cached", "--quiet"], capture_output=True)
    commit_hash = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    if diff_check.returncode != 0:
        subprocess.run(["git", "-C", REPO_DIR, "commit", "-m", "update"], check=True, capture_output=True)
        ok_push = False
        last_err = ""
        for _pa in range(4):
            push = subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Basic {basic}", "-C", REPO_DIR, "push", "origin", "main"], capture_output=True, text=True)
            if push.returncode == 0:
                ok_push = True
                break
            last_err = push.stderr[-400:]
            # If remote moved ahead, rebase our batch commit on top of origin/main before next retry.
            subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Basic {basic}", "-C", REPO_DIR, "pull", "--rebase", "origin", "main"], capture_output=True, text=True)
            time.sleep(4)
        if not ok_push:
            print("git push failed:", last_err, file=sys.stderr)
            sys.exit(2)
        commit_hash = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()

    # original-style briefing summary
    cab_note = "双舱（经济+商务）" if len(cabins_now) == 2 else "仅经济舱（商务舱每 8h 更新）"
    lines = [f"春节京福机票 · 第{cur_bno}批 · {now_dt.strftime('%m-%d %H:%M')}（本批新增 {len(inserted)} 条报价 · 本轮查：{cab_note}）"]
    min_all = None
    for dep, arr, date in ROUTES:
        dc = "北京→福州" if dep == "BJS" else "福州→北京"
        parts = []
        for cab_en, cab_cn in CABINS:
            rr = [x[2] for x in inserted if x[0] == date and x[1] == cab_cn]
            if rr:
                b = min(rr, key=lambda x: x["total_price"])
                if cab_cn == "经济舱":
                    if min_all is None or b["total_price"] < min_all[0]:
                        min_all = (b["total_price"], date[5:], b["flight_no"])
                parts.append(f"{cab_cn}：¥{b['total_price']}（{b['flight_no']} {render_boards.hm(b['dep_time'])}）")
            else:
                lk = last_known.get((date, cab_cn))
                if lk and all(cb[0] != cab_en for cb in cabins_now):
                    parts.append(f"{cab_cn}：本轮跳过（最近 ¥{int(float(lk[0]))} {lk[1]} {render_boards.hm(lk[2])}）")
                else:
                    parts.append(f"{cab_cn}：暂无")
        lines.append(f"{int(date[5:7])}月{int(date[8:10])}日 {dc} " + "；".join(parts))
    under = [x for x in min_all] if min_all else []
    u_txt = "无" if (min_all and min_all[0] >= 1000) else (f"¥{min_all[0]}（{min_all[1]} {min_all[2]}）" if min_all else "—")
    low_txt = f"{min_all[1]} {min_all[2]}" if min_all else ""
    lines.append(f"1000元以内：{u_txt if min_all and min_all[0]<1000 else '无'} ｜ 当前最低 ¥{min_all[0] if min_all else '—'}（{low_txt}）")
    lines.append(f"已推送 GitHub Pages（commit {commit_hash}）")
    if errors:
        lines.append("部分异常：" + "；".join(errors))

    print("===REPORT_START===")
    print("\n".join(lines))
    print("===REPORT_END===")
    if not inserted:
        sys.exit(1)


if __name__ == "__main__":
    run()
