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


def smooth_xy(xs, ys):
    n = len(xs)
    if n == 0:
        return ""
    if n == 1:
        return f"M{xs[0]} {ys[0]}"
    dx = [xs[i + 1] - xs[i] for i in range(n - 1)]
    dy = [ys[i + 1] - ys[i] for i in range(n - 1)]
    d = [dy[i] / dx[i] if dx[i] else 0.0 for i in range(n - 1)]
    m = [0.0] * n
    m[0], m[n - 1] = d[0], d[-1]
    for i in range(1, n - 1):
        if d[i - 1] * d[i] <= 0:
            m[i] = 0.0
        else:
            sgn = 1.0 if d[i] > 0 else -1.0
            m[i] = sgn * min(abs((d[i - 1] + d[i]) / 2.0), 3.0 * min(abs(d[i - 1]), abs(d[i])))
    out = [f"M{xs[0]:.1f} {ys[0]:.1f}"]
    for i in range(n - 1):
        h = dx[i] / 3.0
        out.append(f"C{xs[i] + h:.1f} {ys[i] + m[i] * h:.1f} {xs[i + 1] - h:.1f} {ys[i + 1] - m[i + 1] * h:.1f} {xs[i + 1]:.1f} {ys[i + 1]:.1f}")
    return "".join(out)


def spark_svg(pts, color, uid=0):
    if not pts:
        return ""
    pts = pts[-16:]
    n = len(pts)
    vals = [p for _, p in pts]
    vmin, vmax = min(vals), max(vals)
    span = vmax - vmin
    xs = [180.0] if n == 1 else [round(8.0 + i * 344.0 / (n - 1), 1) for i in range(n)]
    ys = [30.0] * n if span == 0 else [round(9.0 + (vmax - v) * 40.0 / span, 1) for v in vals]
    gid = f"sg{uid}"
    out = [f'<svg viewBox="0 0 360 72" width="100%" style="display:block;overflow:visible">',
           '<defs><linearGradient id="' + gid + '" x1="0" y1="0" x2="0" y2="1">'
           f'<stop offset="0%" stop-color="{color}" stop-opacity="0.22"/>'
           f'<stop offset="100%" stop-color="{color}" stop-opacity="0"/></linearGradient></defs>',
           '<line x1="8" x2="352" y1="54" y2="54" stroke="rgba(148,163,184,.28)" stroke-width="1" stroke-dasharray="3 3"/>']
    if n >= 2:
        d = smooth_xy(xs, ys)
        area = d + f" L{xs[-1]:.1f} 54 L{xs[0]:.1f} 54 Z"
        out.append(f'<path class="sarea" d="{area}" fill="url(#{gid})"/>')
        out.append(f'<path class="sline" d="{d}" fill="none" stroke="{color}" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.2"/>')
    last_x, last_y = xs[-1], ys[-1]
    out.append(f'<circle cx="{last_x}" cy="{last_y}" r="5" fill="{color}" opacity="0.18"/>')
    out.append(f'<circle cx="{last_x}" cy="{last_y}" r="2.8" fill="{color}"/>')
    same_day = pts[0][0][:5] == pts[-1][0][:5] and len(pts) > 1
    l_lab = pts[0][0][6:] if same_day else pts[0][0][:5]
    r_lab = (pts[-1][0][6:] if same_day else pts[-1][0][:5])
    out.append(f'<text fill="#94a3b8" font-size="11" x="8" y="69">{html.escape(l_lab)}</text>')
    if n >= 2:
        out.append(f'<text fill="#94a3b8" font-size="11" text-anchor="end" x="352" y="69">{html.escape(r_lab)}</text>')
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
    b_qtime = {b["batch_no"]: b["query_time"] for b in batches}

    rows = [dict(r) for r in con.execute("SELECT * FROM prices ORDER BY batch_no")]
    by_batch_date_cab = defaultdict(list)
    for r in rows:
        r["tot_i"] = to_int(r["total_price"]) or 0
        by_batch_date_cab[(r["batch_no"], r["flight_date"], r["cabin"])].append(r)
    cab_last_bno = {}
    for (bn_k, _d_k, c_k), _rr_k in by_batch_date_cab.items():
        ce_k = "economy" if c_k == "经济舱" else "business"
        if bn_k > cab_last_bno.get(ce_k, 0):
            cab_last_bno[ce_k] = bn_k

    icon_sprite = (
        '<svg xmlns="http://www.w3.org/2000/svg" style="display:none">'
        '<symbol id="i-plane" viewBox="0 0 24 24"><path d="M17.8 19.2 16 11l3.5-3.5C21 6 21.5 4 21 3c-1-.5-3 0-4.5 1.5L13 8 4.8 6.2c-.5-.1-.9.1-1.1.5l-.3.5c-.2.5-.1 1 .3 1.3L9 12l-2 3H4l-1 1 3 2 2 3 1-1v-3l3-2 3.5 5.3c.3.4.8.5 1.3.3l.5-.2c.4-.3.6-.7.5-1.2z"/></symbol>'
        '<symbol id="i-chart" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/></symbol>'
        '<symbol id="i-moon" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></symbol>'
        '<symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></symbol>'
        '<symbol id="i-pause" viewBox="0 0 24 24"><path d="M9 5v14M15 5v14"/></symbol>'
        '<symbol id="i-play" viewBox="0 0 24 24"><path d="m7 4 13 8-13 8V4z"/></symbol>'
        '<symbol id="i-bell" viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></symbol>'
        '<symbol id="i-chev" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></symbol>'
        '<symbol id="i-arrow" viewBox="0 0 24 24"><path d="M5 12h14M12 5l7 7-7 7"/></symbol>'
        '</svg>'
    )

    short_sub = {"节前出发": "节前", "假期前一天": "假期前日", "假期第一天 · 除夕": "除夕",
                 "假期倒数第二天": "倒数第 2 天", "假期最后一天": "假期最后一日"}

    # build kanban cards
    cards_html = []
    all_min_series = {}
    spark_uid = 0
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
                    badge = f'<span class="badge up" title="较上批 +¥{diff}">▲ {pct:.1f}%</span>'
                elif diff < 0:
                    badge = f'<span class="badge down" title="较上批 -¥{abs(diff)}">▼ {pct:.1f}%</span>'
                else:
                    badge = '<span class="badge flat">— 持平</span>'
            cab_bno = cab_last_bno.get(cab_en, last_bno)
            latest_rows = sorted(by_batch_date_cab.get((cab_bno, t["d"], cab_label), []), key=lambda r: r["tot_i"])
            if latest_rows and series:
                cur = series[-1][1]
                best = latest_rows[0]
                pval = f"¥{cur:,}"
                meta = f'{html.escape(best["flight_no"])} · {hm(best["dep_time"])}'
                frows = "".join(
                    f'<div class="frow"><span class="fno">{html.escape(r["flight_no"])}</span>'
                    f'<span class="ft">{hm(r["dep_time"])}–{hm(r["arr_time"])}</span>'
                    f'<span class="fp">¥{r["tot_i"]:,}</span></div>'
                    for r in latest_rows[:3]
                )
                det = f'<details><summary><span>低价前 3 班</span><svg class="ic"><use href="#i-chev"/></svg></summary><div class="frows">{frows}</div></details>'
            else:
                pval, meta, det = None, "暂无报价", ""
            pval_html = f'<div class="pval">{pval}</div>' if pval else '<div class="pval empty">暂无</div>'
            sp = spark_svg([(l, p) for l, p, _ in series], color, spark_uid)
            spark_uid += 1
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
                        f_cls, f_txt = "up", f"+¥{df:,} (+{pf:.1f}%)"
                    elif df < 0:
                        f_cls, f_txt = "down", f"-¥{abs(df):,} (-{pf:.1f}%)"
                    else:
                        f_cls, f_txt = "flat", "持平"
                else:
                    f_cls, f_txt = "flat", "基准"
                fin_html = (
                    f'<div class="fin"><div class="fin-row"><span>较首日</span><b class="{f_cls}">{f_txt}</b></div>'
                    f'<div class="posbar" title="历史最低至最高区间位置"><i style="left:{pos_pct}%"></i></div>'
                    f'<div class="poslabs"><span>¥{lo_s:,}</span><span>¥{hi_s:,}</span></div></div>'
                )
            upd_tag = (f'<span class="cupd">截至 {b_qtime.get(cab_bno, "")[11:16]}</span>' if cab_bno != last_bno and b_qtime.get(cab_bno) else '')
            cabins_html.append(
                f'<div class="cabin"><div class="chead"><span class="dot" style="background:{color}"></span>'
                f'<span class="cname">{cab_label}</span>{upd_tag}{badge}</div>'                 f'<div class="prow">{pval_html}<div class="meta">{html.escape(meta)}</div></div>'
                f'<div class="spark">{sp}</div>{fin_html}{det}</div>'
            )
        croute = f'{t["dc"]} → {t["ac"]} · {short_sub.get(t["sub"], t["sub"])}'
        tag_cls = "tag ret" if is_ret else "tag go"
        tag_txt = "返程" if is_ret else "去程"
        cards_html.append(
            f'<section class="{c_cards_cls}"><div class="ctop"><div class="cdate">{t["label"]}</div>'
            f'<span class="{tag_cls}">{tag_txt}</span></div><div class="croute">{html.escape(croute)}</div>'
            f'{"".join(cabins_html)}'
            f'<a class="clink" href="detail.html?d={t["d"]}"><span>逐班趋势与明细</span><svg class="ic"><use href="#i-arrow"/></svg></a></section>'
        )

    cur_all = by_batch_date_cab
    latest_econ = [r for (bn, d, c), rr in cur_all.items() if bn == cab_last_bno.get("economy", last_bno) and c == "经济舱" for r in rr]
    under = [r for r in latest_econ if r["tot_i"] < 1000]
    if under:
        under.sort(key=lambda r: r["tot_i"])
        items = "".join(f'<span class="a-item">{r["flight_date"][5:]} {html.escape(r["flight_no"])} ¥{r["tot_i"]:,}</span>' for r in under[:5])
        alert_html = f'<div class="alert"><svg class="ic"><use href="#i-bell"/></svg><span>千元内好价</span>{items}</div>'
    else:
        if latest_econ:
            best = min(latest_econ, key=lambda r: r["tot_i"])
            alert_html = (f'<div class="okline"><span class="okdot"></span><span>千元内暂无</span>'
                          f'<span>· 当前最低 <b>¥{best["tot_i"]:,}</b></span>'
                          f'<span class="oksub">{best["flight_date"][5:]} 经济舱 {html.escape(best["flight_no"])}</span></div>')
        else:
            alert_html = '<div class="okline"><span class="okdot"></span><span>千元内暂无</span></div>'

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
                    chg_h = f'<span class="tchg {cls}">{arr} {pp:.1f}%</span>'
                else:
                    chg_h = '<span class="tchg flat">—</span>'
                tape_items.append(f'<div class="titem"><span class="troute">{t["tag"]} {t["short"]} {cab_short}</span><b class="tprice">¥{cur_p:,}</b>{chg_h}</div>')
    half = "".join(tape_items)
    tape_html = (
        f'<div class="tape-wrap"><div class="tape-label"><svg class="ic"><use href="#i-chart"/></svg>速览</div>'
        f'<div class="tape-view"><div class="tape-track" id="tapeTrack"><div class="tape-half">{half}</div><div class="tape-half">{half}</div></div></div>'
        f'<button class="tape-toggle" id="tapeToggle" type="button" aria-label="暂停或播放滚动"><svg class="ic" id="tapeIc"><use href="#i-pause"/></svg></button></div>'
    ) if half else ""

    style = open(os.path.join(sync_dir, "kanban_style.css"), encoding="utf-8").read()
    index_tpl = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" name="viewport">
<script>try{if(localStorage.getItem("hft_dark")==="1")document.documentElement.classList.add("dark");}catch(e){}</script>
<title>春节京福机票看板</title>
<style>
__STYLE__
</style></head>
<body>__ICON_SPRITE__<div class="wrap">
<div class="top">
  <div class="brand"><div class="brand-ic"><svg class="ic"><use href="#i-plane"/></svg></div>
  <div><h1>2027 春节 北京⇄福州</h1><div class="time">更新 {now_txt} · 每 4 小时自动刷新</div></div></div>
  <div class="top-actions"><button class="theme-btn" id="themeBtn" type="button"><svg class="ic" id="themeIc"><use href="#i-moon"/></svg><span id="themeTxt">深色</span></button><a class="detail-btn" href="detail.html"><svg class="ic"><use href="#i-chart"/></svg>航班明细</a></div>
</div>
__ALERT__
__TAPE__
<div class="grid">__CARDS__</div>
<div class="foot">直飞非共享 · 含税总价 · 红色上涨 绿色下跌</div>
</div>
__TAIL_JS__</body></html>"""
    tail_js = """<script>
(function(){
  var btn=document.getElementById('themeBtn');
  function syncTheme(){
    var d=document.documentElement.classList.contains('dark');
    var t=document.getElementById('themeTxt'), ic=document.getElementById('themeIc');
    if(t) t.textContent=d?'浅色':'深色';
    if(ic) ic.innerHTML='<use href="#'+(d?'i-sun':'i-moon')+'"/>';
  }
  if(btn){ btn.onclick=function(){ var d=document.documentElement.classList.toggle('dark'); try{localStorage.setItem('hft_dark',d?'1':'0');}catch(e){} syncTheme(); }; }
  syncTheme();
  var tt=document.getElementById('tapeToggle');
  if(tt){ tt.onclick=function(){
    var tr=document.getElementById('tapeTrack'); if(!tr)return;
    var p=tr.classList.toggle('paused');
    var ic=document.getElementById('tapeIc');
    if(ic) ic.innerHTML='<use href="#'+(p?'i-play':'i-pause')+'"/>';
  }; }
})();
</script>"""
    index_html = (index_tpl.replace("__STYLE__", style).replace("__ICON_SPRITE__", icon_sprite)
                  .replace("{now_txt}", cn_time(last_qt)).replace("__ALERT__", alert_html)
                  .replace("__TAPE__", tape_html).replace("__CARDS__", "".join(cards_html))
                  .replace("__TAIL_JS__", tail_js))
    os.makedirs(os.path.join(repo_dir, "data"), exist_ok=True)
    with open(os.path.join(repo_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html)

    # ---- detail chunks & manifest ----
    ac_plan = {}
    try:
        _ac_con = sqlite3.connect(db_path)
        for _r in _ac_con.execute("SELECT flight_date, flight_no, code, model, full_model, size FROM aircraft_plan"):
            ac_plan[f"{_r[0]}|{_r[1]}"] = {"c": _r[2] or "", "m": _r[3] or "", "full": _r[4] or _r[3] or "", "s": _r[5] or ""}
        _ac_con.close()
    except Exception:
        pass
    manifest = {
        "now": cn_time(last_qt), "batch": last_bno,
        "targets": [{k: t[k] for k in ("d", "label", "short", "dc", "ac", "sub", "tag")} for t in TARGETS],
        "bs": bs_nums, "labs": labs, "acPlan": ac_plan,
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
            for r in by_batch_date_cab.get((cab_last_bno.get(cab_en, last_bno), dstr, cab_label), []):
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
        lr = sorted(by_batch_date_cab.get((cab_last_bno.get(cab_en, last_bno), t_d, cl), []), key=lambda r: r["tot_i"])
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
