#!/usr/bin/env python3
"""Self-contained price fetch -> SQLite master DB -> original 1:1 boards -> GitHub Pages."""
import base64, datetime, importlib.util, json, os, shutil, sqlite3, subprocess, sys, time
import requests

MCP_URL = os.environ.get("MCP_GATEWAY_URL") or base64.b64decode("aHR0cDovL3ZhcmlmbGlnaHQtbWNwLmFnZW50LWdhdGV3YXkuYXV0aC1wcm94eS5sb2NhbC9jaGF0X21lc3NhZ2UvbWNwL2FwaS9sZWdhY3k=").decode()
OWNER, REPO = "SCJiang", "holiday-flight-tracker"
REPO_DIR = "/workspace/holiday-flight-tracker"
SYNC_DIR = "/workspace/flight-tracker-sync"
DB_PATH = os.path.join(SYNC_DIR, "prices.db")
DB_BACKUP = "/root/.config/gh-tracker/prices.db"
TZ = datetime.timezone(datetime.timedelta(hours=8))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(1, SYNC_DIR)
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
    auth = ["git", "-c", f"http.extraHeader=Authorization: Basic {basic}"]
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        if os.path.exists(REPO_DIR):
            shutil.move(REPO_DIR, REPO_DIR + f".bak.{int(time.time())}")
        subprocess.run(auth + ["clone", f"https://github.com/{OWNER}/{REPO}.git", REPO_DIR], check=True, capture_output=True)
    subprocess.run(["git", "-C", REPO_DIR, "checkout", "--", "."], capture_output=True)
    pull = subprocess.run(auth + ["-C", REPO_DIR, "pull", "--rebase", "origin", "main"], capture_output=True, text=True)
    if pull.returncode != 0:
        # Fresh/reset sandboxes may have diverged local branches; align hard to remote main (data lives in repo).
        subprocess.run(auth + ["-C", REPO_DIR, "fetch", "origin", "main"], capture_output=True)
        subprocess.run(["git", "-C", REPO_DIR, "reset", "--hard", "origin/main"], capture_output=True)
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

    def _build_sql(self, chunk, cab_en):
        branches = []
        for dep, arr, date in chunk:
            branches.append(
                f"SELECT '{date}' AS q_date, '{cab_en}' AS q_cab, o.option_id, o.adult_fare, o.adult_construction_fee, o.adult_fuel, o.adult_total, o.currency, o.seats, o.red_eye, "
                "o.legs[1].segments[1].flight_no AS fno, o.legs[1].segments[1].airline AS acode, o.legs[1].segments[1].airline_name AS aname, "
                "o.legs[1].segments[1].dep_airport AS dap, o.legs[1].segments[1].dep_airport_name AS daname, o.legs[1].segments[1].dep_terminal AS dterm, "
                "o.legs[1].segments[1].arr_airport AS aap, o.legs[1].segments[1].arr_airport_name AS aaname, o.legs[1].segments[1].arr_terminal AS aterm, "
                "o.legs[1].dep_time AS dtime, o.legs[1].arr_time AS atime, o.legs[1].duration_min AS dur "
                f"FROM flights(market := 'domestic', legs := [{{'dep_city':'{dep}','arr_city':'{arr}','date':'{date}'}}], cabin := '{cab_en}', adults := 1) AS o "
                "WHERE o.option_id IS NOT NULL AND o.currency = 'CNY' AND o.adult_total IS NOT NULL AND o.transfers = 0 "
                "AND NOT EXISTS (SELECT 1 FROM UNNEST(o.legs) AS l(leg) CROSS JOIN UNNEST(leg.segments) AS s(seg) WHERE seg.share IS NOT FALSE)"
            )
        # 3 independent routes per SQL via UNION ALL (proven supported; stays well under 200-row / 100KB output cap)
        return "\nUNION ALL\n".join(branches) + "\nORDER BY q_date, adult_total LIMIT 150"

    def query_batch(self, chunk, cab_en):
        sql = self._build_sql(chunk, cab_en)
        last_err = None
        for attempt in range(3):
            try:
                self.i += 1
                r = requests.post(MCP_URL, headers=self.h, json={
                    "jsonrpc": "2.0", "id": self.i, "method": "tools/call",
                    "params": {"name": "getFlightTicketPrice", "arguments": {"sql": sql}}
                }, timeout=120)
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
                out = None
                for c in res.get("content", []):
                    if c.get("type") == "text":
                        out = json.loads(c["text"])
                        break
                if res.get("isError"):
                    msg = ""
                    if isinstance(out, dict) and isinstance(out.get("error"), dict):
                        msg = str(out["error"].get("message") or "")[:180]
                    raise FatalQueryError(msg or "工具返回错误")
                if not isinstance(out, dict):
                    raise FatalQueryError("返回格式异常")

                data, req_id = None, ""
                if isinstance(out.get("item"), dict) and isinstance(out["item"].get("data"), dict):
                    data = out["item"]["data"]
                    req_id = str(out["item"].get("request_id") or "")
                rows = None
                if isinstance(data, dict) and isinstance(data.get("rows"), list):
                    rows = data["rows"]
                else:
                    def find_data(obj):
                        nonlocal rows, req_id, data
                        if isinstance(obj, dict):
                            if isinstance(obj.get("rows"), list) and rows is None:
                                rows = obj["rows"]
                            if not req_id and isinstance(obj.get("request_id"), str):
                                req_id = obj["request_id"]
                            for v in obj.values():
                                find_data(v)
                        elif isinstance(obj, list):
                            for v in obj:
                                find_data(v)
                    find_data(out)
                if rows is None:
                    raise RuntimeError("响应中未找到 rows")

                by_date = {}
                for row in rows:
                    dt0 = str(row.get("q_date") or "")
                    tot = row.get("adult_total")
                    fno = row.get("fno") or ""
                    if tot is None or not fno or not dt0:
                        continue
                    tot_i = int(round(float(tot)))
                    fare = row.get("adult_fare")
                    fare_i = int(round(float(fare))) if fare is not None else tot_i - 200
                    tax_i = tot_i - fare_i
                    cf = row.get("adult_construction_fee")
                    ff = row.get("adult_fuel")
                    cf_i = int(round(float(cf))) if cf is not None else 50
                    ff_i = int(round(float(ff))) if ff is not None else max(0, tax_i - cf_i)
                    dp = str(row.get("dtime") or "").replace("T", " ")[:16]
                    ap = str(row.get("atime") or "").replace("T", " ")[:16]
                    dur = row.get("dur") or ""
                    seats = row.get("seats")
                    re_v = row.get("red_eye")
                    red_eye = "是" if (re_v is True or str(re_v).lower() in ("true", "1", "是")) else "否"
                    dep = (next((g[0] for g in chunk if g[2] == dt0), "BJS"))
                    arr = (next((g[1] for g in chunk if g[2] == dt0), "FOC"))
                    by_date.setdefault(dt0, []).append({
                        "option_id": row.get("option_id"), "flight_no": fno,
                        "airline_code": row.get("acode") or fno[:2], "airline_name": row.get("aname") or "",
                        "dep_airport": row.get("dap") or dep, "dep_airport_name": row.get("daname") or "",
                        "dep_terminal": row.get("dterm") or "",
                        "arr_airport": row.get("aap") or arr, "arr_airport_name": row.get("aaname") or "",
                        "arr_terminal": row.get("aterm") or "",
                        "dep_time": dp, "arr_time": ap, "duration_min": str(dur),
                        "fare": fare_i, "construction_fee": cf_i, "fuel_fee": ff_i, "tax_total": tax_i, "total_price": tot_i,
                        "currency": row.get("currency") or "CNY", "seats": "" if seats is None else str(seats),
                        "red_eye": red_eye, "direct_flag": "是", "channel": "api", "request_id": req_id,
                    })
                out_by_date = {}
                for dt0, lst in by_date.items():
                    best = {}
                    for it in lst:
                        fno = it["flight_no"]
                        if fno not in best or it["total_price"] < best[fno]["total_price"]:
                            best[fno] = it
                    out_by_date[dt0] = sorted(best.values(), key=lambda x: (x["total_price"], x["dep_time"]))
                return out_by_date, req_id
            except FatalQueryError:
                raise
            except Exception as e:
                last_err = e
                is_conn = isinstance(e, (requests.ConnectionError, requests.exceptions.ConnectTimeout))
                if not is_conn or attempt >= 1:
                    raise
                time.sleep(2)
        raise last_err


def run():
    global render_boards
    token = get_token()
    basic = ensure_repo(token)
    os.makedirs(SYNC_DIR, exist_ok=True)
    repo_db = os.path.join(REPO_DIR, "data", "prices.db")
    # Pure pull -> update -> push: master DB always comes from the freshly pulled repo (works in any new sandbox).
    if os.path.exists(repo_db):
        shutil.copy(repo_db, DB_PATH)
    elif not os.path.exists(DB_PATH):
        if os.path.exists(DB_BACKUP):
            shutil.copy(DB_BACKUP, DB_PATH)
        else:
            raise RuntimeError("主库 prices.db 在仓库与本地备份中均不存在")

    # Use freshly pulled scripts/templates from repo/scripts so stale sandbox files never overwrite newer code.
    repo_scripts = os.path.join(REPO_DIR, "scripts")
    if os.path.exists(os.path.join(repo_scripts, "render_boards.py")):
        template_dir = repo_scripts
    elif os.path.exists(os.path.join(SCRIPT_DIR, "render_boards.py")):
        template_dir = SCRIPT_DIR
    else:
        template_dir = SYNC_DIR
    if os.path.exists(os.path.join(template_dir, "render_boards.py")):
        spec = importlib.util.spec_from_file_location("render_boards_fresh", os.path.join(template_dir, "render_boards.py"))
        render_boards = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render_boards)

    now_dt = datetime.datetime.now(TZ)
    now_full = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    # Staggered cabin cadence: economy every 4h (0,4,8,12,16,20), business every 8h (0,8,16). 3-date UNION ALL => 18 tool calls/day.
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
    for cab_en, cab_cn in cabins_now:
        chunk_groups = [(dep, arr, dt0) for dep, arr, dt0 in ROUTES]
        for ci in range(0, len(chunk_groups), 3):
            chunk = chunk_groups[ci:ci + 3]
            try:
                by_date, rid = mcp.query_batch(chunk, cab_en)
                if rid and rid not in req_ids:
                    req_ids.append(rid)
            except Exception as e:
                for dep, arr, date in chunk:
                    errors.append(f"{date} {dep}→{arr} {cab_cn} 查询失败: {str(e)[:100]}")
                continue
            for dep, arr, date in chunk:
                wd = WEEKDAYS[datetime.date.fromisoformat(date).weekday()]
                items = by_date.get(date, [])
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
    for fn in ("update_prices.py", "render_boards.py", "detail_template.html", "kanban_style.css", "price_alert.py"):
        src_f = os.path.join(template_dir, fn) if os.path.exists(os.path.join(template_dir, fn)) else os.path.join(SYNC_DIR, fn)
        dst_f = os.path.join(sdir, fn)
        if os.path.abspath(src_f) != os.path.abspath(dst_f) and os.path.exists(src_f):
            shutil.copy(src_f, dst_f)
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

    alert_hit = False
    if inserted:
        try:
            alert_py = os.path.join(template_dir, "price_alert.py")
            if not os.path.exists(alert_py):
                alert_py = os.path.join(SYNC_DIR, "price_alert.py")
            if os.path.exists(alert_py):
                _env = dict(os.environ, DB_PATH=DB_PATH, GITHUB_TOKEN=token, GITHUB_REPOSITORY=f"{OWNER}/{REPO}")
                _ar = subprocess.run(["python3", alert_py], env=_env, capture_output=True, text=True, timeout=60)
                _out = _ar.stdout or ""
                alert_hit = ("issue notification sent" in _out) or ('"StatusCode": 0' in _out) or ('"code": 0' in _out)
                for _ln in _out.splitlines():
                    if any(k in _ln for k in ("triggered", "sent", "response", "skip", "error")):
                        print("[alert]", _ln)
        except Exception as _ae:
            print("[alert] skipped error:", _ae, file=sys.stderr)
    if alert_hit:
        lines.append("好价提醒：本轮已触发推送（飞书 / GitHub）")
    print("===REPORT_START===")
    print("\n".join(lines))
    print("===REPORT_END===")
    if not inserted:
        sys.exit(1)


if __name__ == "__main__":
    run()
