#!/usr/bin/env python3
"""Render original 1:1 dashboard HTML, detail chunks and CSVs from SQLite prices.db."""
import csv, html, json, os, sqlite3
from collections import defaultdict

TARGETS = [
    {"d": "2027-02-02", "label": "2月2日", "short": "2/2", "dc": "北京", "ac": "福州", "sub": "节前出发", "tag": "京→福"},
    {"d": "2027-02-03", "label": "2月3日", "short": "2/3", "dc": "北京", "ac": "福州", "sub": "节前出发", "tag": "京→福"},
    {"d": "2027-02-04", "label": "2月4日", "short": "2/4", "dc": "北京", "ac": "福州", "sub": "假期前一天", "tag": "京→福"},
    {"d": "2027-02-05", "label": "2月5日", "short": "2/5", "dc": "北京", "ac": "福州", "sub": "假期第一天 · 除夕", "tag": "京→福"},
    {"d": "2027-02-12", "label": "2月12日", "short": "2/12", "dc": "福州", "ac": "北京", "sub": "假期倒数第二天", "tag": "福→京"},
    {"d": "2027-02-13", "label": "2月13日", "short": "2/13", "dc": "福州", "ac": "北京", "sub": "假期最后一天", "tag": "福→京"},
]
CSV_COLS = ["批次号","查询时间(UTC+8)","航班日期","星期","航段","航班号","航司","航司名称","出发机场","出发机场名","出发航站楼","计划起飞","到达机场","到达机场名","到达航站楼","计划到达","飞行时长(分钟)","舱位","票面价(不含税)","机场建设费","燃油附加费","附加费合计","含税总价","币种","余座","红眼航班","直飞","较上次同航班变化(元)","是否当日同舱最低","数据渠道","option_id","请求ID"]
DB_COLS = ["batch_no","query_time","flight_date","weekday","route_text","flight_no","airline_code","airline_name","dep_airport","dep_airport_name","dep_terminal","dep_time","arr_airport","arr_airport_name","arr_terminal","arr_time","duration_min","cabin","fare","construction_fee","fuel_fee","tax_total","total_price","currency","seats","red_eye","direct_flag","diff_prev","is_min","channel","option_id","request_id"]


def to_int(v):
    try:
        return int(round(float(v)))
    except Exception:
        return None


def hm(s):
    s = str(s or "")
    return s[11:16] if len(s) >= 16 else s[-5:]


def lab_short(qt):
    # '2026-12-24 08:58:43' -> '12-24 08:58'
    return qt[5:16] if len(qt) >= 16 else qt


def cn_time(qt):
    # '2026-12-26 01:05:10' -> '12月26日 01:05'
    try:
        return f"{int(qt[5:7])}月{int(qt[8:10])}日 {qt[11:16]}"
    except Exception:
        return qt


def spark_svg(pts, color):
    # pts: list of (label, price)
    if not pts:
        return ""
    pts = pts[-16:]
    n = len(pts)
    vals = [p for _, p in pts]
    vmin, vmax = min(vals), max(vals)
    span = vmax - vmin
    xs = [180.0] if n == 1 else [round(6.0 + i * 348.0 / (n - 1), 1) for i in range(n)]
    ys = [23.0] if span == 0 else [round(8.0 + (vmax - v) * 30.0 / span, 1) for v in vals]
    out = ['<svg viewBox="0 0 360 56" width="100%" style="display:block">',
           '<line stroke="#eef0f3" stroke-width="1" x1="6" x2="354" y1="40.0" y2="40.0"/>']
    if n >= 2:
        d = "M" + " L".join(f"{x} {y}" for x, y in zip(xs, ys))
        out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-linecap="round" stroke-width="1.8"/>')
    last_x, last_y = xs[-1], ys[-1]
    tx = round(min(max(last_x - 32.0, 2.0), 322.0), 1)
    ty = round(max(last_y - 6.0, 11.0), 1)
    out.append(f'<circle cx="{last_x}" cy="{last_y}" fill="{color}" r="2.4"/>')
    for x, y in zip(xs[:-1], ys[:-1]):
        out.append(f'<circle cx="{x}" cy="{y}" fill="{color}" r="2.4"/>')
    out.append(f'<text fill="{color}" font-size="10" x="{tx}" y="{ty}">¥{vals[-1]}</text>')
    out.append(f'<text fill="#9ca3af" font-size="10" x="6" y="54">{html.escape(pts[0][0])}</text>')
    if n >= 2:
        out.append(f'<text fill="#9ca3af" font-size="10" text-anchor="end" x="354" y="54">{html.escape(pts[-1][0])}</text>')
    out.append('</svg>')
    return "".join(out)


def render_all(db_path, repo_dir, sync_dir):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    batches = [dict(r) for r in con.execute("SELECT * FROM batches ORDER BY batch_no")]
    bpos = {b["batch_no"]: i for i, b in enumerate(batches)}
    nb = len(batches)
    last_bno = batches[-1]["batch_no"] if batches else 0
    last_qt = batches[-1]["query_time"] if batches else ""
    labs = [lab_short(b["query_time"]) for b in batches]
    bs_nums = [b["batch_no"] for b in batches]

    rows = [dict(r) for r in con.execute("SELECT * FROM prices ORDER BY batch_no")]
    by_batch_date_cab = defaultdict(list)
    for r in rows:
        r["tot_i"] = to_int(r["total_price"]) or 0
        by_batch_date_cab[(r["batch_no"], r["flight_date"], r["cabin"])].append(r)

    # build kanban cards
    cards_html = []
    all_min_series = {}  # (date, cabin) -> list of (lab, price, batch_no)
    for t in TARGETS:
        is_ret = t["dc"] != "北京"
        c_cards_cls = "card retcard" if is_ret else "card"
        cabins_html = []
        for cab_label, cab_en, color in (("经济舱", "economy", "#2563eb"), ("商务舱", "business", "#7c3aed")):
            series = []
            for b in batches:
                rr = by_batch_date_cab.get((b["batch_no"], t["d"], cab_label), [])
                if rr:
                    m = min(r["tot_i"] for r in rr)
                    series.append((lab_short(b["query_time"]), m, b["batch_no"]))
            all_min_series[(t["d"], cab_en)] = series
            badge = ""
            if len(series) >= 2:
                prev_p = series[-2][1]
                diff = series[-1][1] - prev_p
                pct = abs(diff) / prev_p * 100 if prev_p else 0
                if diff > 0:
                    badge = f'<span class="badge up">▲ ¥{diff} (+{pct:.1f}%)</span>'
                elif diff < 0:
                    badge = f'<span class="badge down">▼ ¥{abs(diff)} (-{pct:.1f}%)</span>'
                else:
                    badge = '<span class="badge flat">— 持平</span>'
            latest_rows = sorted(by_batch_date_cab.get((last_bno, t["d"], cab_label), []), key=lambda r: r["tot_i"])
            if latest_rows and series:
                cur = series[-1][1]
                best = latest_rows[0]
                pval = f"¥{cur}"
                meta = f'{html.escape(best["flight_no"])} · {hm(best["dep_time"])} 起飞'
                frows = "".join(
                    f'<div class="frow"><span class="fno">{html.escape(r["flight_no"])}</span>'
                    f'<span class="ft">{hm(r["dep_time"])}–{hm(r["arr_time"])}</span>'
                    f'<span class="fp">¥{r["tot_i"]}</span></div>'
                    for r in latest_rows[:3]
                )
                det = f"<details><summary>最低 3 班</summary>{frows}</details>"
            else:
                pval, meta, det = None, "本组暂无报价", ""
            pval_html = f'<div class="pval">{pval}</div>' if pval else '<div class="pval empty">暂无</div>'
            sp = spark_svg([(l, p) for l, p, _ in series], color)
            fin_html = ""
            if series:
                cur_p = series[-1][1]
                vals_s = [p for _, p, _ in series]
                lo_s, hi_s = min(vals_s), max(vals_s)
                pos_pct = 50.0 if hi_s == lo_s else round((cur_p - lo_s) * 100.0 / (hi_s - lo_s), 1)
                if len(series) >= 2:
                    df = cur_p - series[0][1]
                    pf = abs(df) / series[0][1] * 100 if series[0][1] else 0
                    if df > 0:
                        f_cls, f_txt = "up", f"▲ ¥{df} (+{pf:.1f}%)"
                    elif df < 0:
                        f_cls, f_txt = "down", f"▼ ¥{abs(df)} (-{pf:.1f}%)"
                    else:
                        f_cls, f_txt = "flat", "— 持平"
                else:
                    f_cls, f_txt = "flat", "首批基准"
                mid_lab = "区间平稳" if hi_s == lo_s else f"区间位置 {pos_pct:.0f}%"
                fin_html = (
                    f'<div class="fin"><div class="fin-row"><span>较首日</span><b class="{f_cls}">{f_txt}</b></div>'
                    f'<div class="posbar" title="监控以来最低—最高价格区间位置"><i style="left:{pos_pct}%"></i></div>'
                    f'<div class="poslabs"><span>低 ¥{lo_s}</span><span>{mid_lab}</span><span>高 ¥{hi_s}</span></div></div>'
                )
            cabins_html.append(
                f'<div class="cabin"><div class="chead"><span class="dot" style="background:{color}"></span>'
                f'<span class="cname">{cab_label}</span>{badge}</div>{pval_html}'
                f'<div class="meta">{html.escape(meta)}</div><div class="spark">{sp}</div>{fin_html}{det}</div>'
            )
        croute = f'{t["sub"]} · {t["dc"]} → {t["ac"]}'
        tag_cls = "tag ret" if is_ret else "tag go"
        cards_html.append(
            f'<section class="{c_cards_cls}"><div class="ctop"><div class="cdate">{t["label"]}'
            f'<span class="{tag_cls}">{t["tag"]}</span></div><div class="croute">{html.escape(croute)}</div></div>'
            f'<div class="csplit">{"".join(cabins_html)}</div>'
            f'<a class="clink" href="detail.html?d={t["d"]}">查看全部航班与逐班趋势 →</a></section>'
        )

    # under-1000 line
    cur_all = by_batch_date_cab
    latest_econ = [r for (bn, d, c), rr in cur_all.items() if bn == last_bno and c == "经济舱" for r in rr]
    under = [r for r in latest_econ if r["tot_i"] < 1000]
    if under:
        under.sort(key=lambda r: r["tot_i"])
        parts = [f'{r["flight_date"][5:]} {html.escape(r["flight_no"])} ¥{r["tot_i"]}' for r in under[:5]]
        alert_html = f'<div class="alert">🔔 低于1000元提醒：{" ｜ ".join(parts)}</div>'
    else:
        if latest_econ:
            best = min(latest_econ, key=lambda r: r["tot_i"])
            rt = "北京→福州" if best["dep_airport"] in ("PEK", "PKX") else "福州→北京"
            ok_txt = f'1000 元以内：无 ｜ 当前最低 ¥{best["tot_i"]}（{best["flight_date"][5:]} 经济舱 {rt} {html.escape(best["flight_no"])}）'
        else:
            ok_txt = "1000 元以内：无"
        alert_html = f'<div class="okline"><span class="okdot"></span>{ok_txt}</div>'

    # build ticker tape
    tape_items = []
    for t in TARGETS:
        for cab_en, cab_short in (("economy", "经济"), ("business", "商务")):
            sr = all_min_series.get((t["d"], cab_en), [])
            if sr:
                cur_p = sr[-1][1]
                if len(sr) >= 2 and sr[-2][1] != cur_p:
                    dd = cur_p - sr[-2][1]
                    pp = abs(dd) / sr[-2][1] * 100 if sr[-2][1] else 0
                    cls = "up" if dd > 0 else "down"
                    arr = "▲" if dd > 0 else "▼"
                    chg_h = f'<span class="tchg {cls}">{arr} {abs(dd)} ({pp:.1f}%)</span>'
                else:
                    chg_h = '<span class="tchg flat">— 持平</span>'
                tape_items.append(f'<div class="titem"><span class="troute">{t["tag"]} {t["short"]} {cab_short}</span><b class="tprice">¥{cur_p}</b>{chg_h}</div>')
    half = "".join(tape_items)
    tape_html = (
        f'<div class="tape-wrap"><div class="tape-label">行情速览</div>'
        f'<div class="tape-view"><div class="tape-track" id="tapeTrack"><div class="tape-half">{half}</div><div class="tape-half">{half}</div></div></div>'
        f'<button class="tape-toggle" id="tapeToggle" type="button" title="暂停或播放滚动">暂停</button></div>'
    ) if half else ""

    style = open(os.path.join(sync_dir, "kanban_style.css"), encoding="utf-8").read()
    index_html = f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta content="width=device-width,initial-scale=1" name="viewport">
__HEAD_THEME_JS__
<title>春节京福机票看板</title>
<style>
{style}
</style></head>
<body><div class="wrap">
<div class="top">
  <div><h1>2027 春节 北京⇄福州 机票</h1><div class="time" style="margin-top:5px">更新于 {cn_time(last_qt)} · 第 {last_bno} 批 · 每 4 小时一次</div></div>
  <div class="top-actions"><button class="theme-btn" id="themeBtn" type="button">深色行情</button><a class="detail-btn" href="detail.html">航班明细与趋势（可选日期） →</a></div>
</div>
{alert_html}
{tape_html}
<div class="grid">{"".join(cards_html)}</div>
<div class="foot">监测范围：2/2–2/5 北京→福州，2/12–2/13 福州→北京（仅直飞、非共享）<br>含税总价 = 票面价 + 机建 50 元 + 燃油附加费 150 元（800km 以上，随出票日标准浮动）。走势图显示最近 16 次查询最低含税价，徽标为与上一有效批次相比的变化。</div>
</div>__TAIL_JS__</body></html>'''
    index_html = index_html.replace('__HEAD_THEME_JS__', '<script>try{if(localStorage.getItem("hft_dark")==="1")document.documentElement.classList.add("dark");}catch(e){}</script>').replace('__TAIL_JS__', "<script>\n(function(){\n  var btn=document.getElementById('themeBtn');\n  function sync(){ if(btn) btn.textContent=document.documentElement.classList.contains('dark')?'浅色模式':'深色行情'; }\n  if(btn){ btn.onclick=function(){ var d=document.documentElement.classList.toggle('dark'); try{localStorage.setItem('hft_dark',d?'1':'0');}catch(e){} sync(); }; }\n  sync();\n  var tt=document.getElementById('tapeToggle');\n  if(tt){ tt.onclick=function(){ var tr=document.getElementById('tapeTrack'); if(!tr)return; var p=tr.classList.toggle('paused'); tt.textContent=p?'播放':'暂停'; }; }\n})();\n</script>")
    os.makedirs(os.path.join(repo_dir, "data"), exist_ok=True)
    with open(os.path.join(repo_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html)

    # ---- detail chunks & manifest ----
    manifest = {
        "now": cn_time(last_qt), "batch": last_bno,
        "targets": [{k: t[k] for k in ("d", "label", "short", "dc", "ac", "sub", "tag")} for t in TARGETS],
        "bs": bs_nums, "labs": labs,
    }
    with open(os.path.join(repo_dir, "data", "manifest.js"), "w", encoding="utf-8") as f:
        f.write("window.MANIFEST = " + json.dumps(manifest, ensure_ascii=False) + ";\n")

    snapshot = {"__now": cn_time(last_qt), "__batch": last_bno, "__bno": last_bno}
    for t in TARGETS:
        dstr = t["d"]
        # group by (flight_no, cabin) across all batches
        groups = {}
        for (bn, fd, cab_label), rr in by_batch_date_cab.items():
            if fd != dstr:
                continue
            bi = bpos[bn]
            cab_en = "economy" if cab_label == "经济舱" else "business"
            for r in rr:
                key = (r["flight_no"], cab_en)
                if key not in groups:
                    groups[key] = {
                        "fno": r["flight_no"], "cab": cab_en, "air": r["airline_name"] or "",
                        "depA": r["dep_airport"] or "", "depT": r["dep_terminal"] or "",
                        "arrA": r["arr_airport"] or "", "arrT": r["arr_terminal"] or "",
                        "dep": hm(r["dep_time"]), "arr": hm(r["arr_time"]), "dur": str(r["duration_min"] or ""),
                        "_p": []
                    }
                fare = to_int(r["fare"]) or 0
                tax = to_int(r["tax_total"]) or 0
                seat = to_int(r["seats"])
                groups[key]["_p"].extend([bi, r["tot_i"], fare, tax, seat if seat is not None else 0])
        flights_out = []
        for k in sorted(groups.keys()):
            g = groups[k]
            g["p"] = g.pop("_p")
            flights_out.append(g)
        with open(os.path.join(repo_dir, "data", f"d_{dstr}.js"), "w", encoding="utf-8") as f:
            f.write(f'window.DETAIL_CHUNKS=window.DETAIL_CHUNKS||{{}};window.DETAIL_CHUNKS["{dstr}"]=' + json.dumps({"flights": flights_out}, ensure_ascii=False) + ";\n")
        # snapshot latest batch for this date
        snap_items = []
        for cab_label, cab_en in (("经济舱", "economy"), ("商务舱", "business")):
            for r in by_batch_date_cab.get((last_bno, dstr, cab_label), []):
                snap_items.append({
                    "fno": r["flight_no"], "cab": cab_en, "air": r["airline_name"] or "",
                    "depA": r["dep_airport"] or "", "depT": r["dep_terminal"] or "",
                    "arrA": r["arr_airport"] or "", "arrT": r["arr_terminal"] or "",
                    "dep": hm(r["dep_time"]), "arr": hm(r["arr_time"]), "dur": str(r["duration_min"] or ""),
                    "tot": r["tot_i"], "fare": to_int(r["fare"]) or 0, "tax": to_int(r["tax_total"]) or 0,
                    "seats": to_int(r["seats"]) or 0,
                })
        snapshot[dstr] = snap_items

    tmpl = open(os.path.join(sync_dir, "detail_template.html"), encoding="utf-8").read()
    detail_html = tmpl.replace("__SNAPSHOT_JSON__", json.dumps(snapshot, ensure_ascii=False) + ";")
    with open(os.path.join(repo_dir, "detail.html"), "w", encoding="utf-8") as f:
        f.write(detail_html)

    # ---- CSV exports ----
    csv_dir = os.path.join(repo_dir, "csv")
    os.makedirs(csv_dir, exist_ok=True)
    for cab_label, fname in (("经济舱", "economy.csv"), ("商务舱", "business.csv")):
        with open(os.path.join(csv_dir, fname), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_COLS)
            for (bn, fd, c), rr in sorted(cur_all.items()):
                if c != cab_label:
                    continue
                for r in rr:
                    w.writerow([r[k] for k in DB_COLS])

    # prices.json summary (for external consumers)
    pj = {"updated_at": last_qt, "batch_no": last_bno, "total_rows": len(rows), "batch_count": nb, "watches": []}
    for (t_d, cab_en) in [(t["d"], ce) for t in TARGETS for ce in ("economy", "business")]:
        cl = "经济舱" if cab_en == "economy" else "商务舱"
        s = all_min_series.get((t_d, cab_en), [])
        lr = by_batch_date_cab.get((last_bno, t_d, cl), [])
        pj["watches"].append({
            "id": f'{t_d}-{cab_en}', "date": t_d, "cabin": cab_en, "cabin_label": cl,
            "latest_price": s[-1][1] if s else None,
            "min_info": (f'{lr[0]["flight_no"]}' if lr else ""),
            "history": [{"ts": lab, "price": p} for lab, p, _ in s]
        })
    with open(os.path.join(repo_dir, "data", "prices.json"), "w", encoding="utf-8") as f:
        json.dump(pj, f, ensure_ascii=False, indent=2)
    con.close()


def t_dep_of(r):
    return r.get("dep_airport") or ("BJS" if r.get("flight_date", "") else "")
