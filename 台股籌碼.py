#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""台股籌碼日報：三大法人資金流向（每日）＋集保大戶持股（每週）
用法：python 台股籌碼.py            抓最近 20 個交易日並開啟報表
      python 台股籌碼.py --days 60  抓更多天
只需要 Python 3.8 以上，不必安裝任何套件。
"""
import argparse, csv, datetime as dt, io, json, os, ssl, sys, time, urllib.request, webbrowser
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
REPORT = BASE / "台股籌碼報表.html"
TW = dt.timezone(dt.timedelta(hours=8))
PAUSE = 3  # 每次請求間隔秒數，太快會被交易所暫時封鎖

TWSE_INST = "https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
TWSE_PRICE = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json"
TPEX_INST = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json"
TPEX_PRICE = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={slash}&type=EW&response=json"
TDCC = ("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5",
        "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5")  # 第二個是備用網址

CTX = ssl.create_default_context()
# Python 3.13 起的嚴格模式會拒絕部分政府網站憑證；僅關閉嚴格模式，仍會驗證憑證
CTX.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40, context=CTX) as r:
                body = r.read()
            time.sleep(PAUSE)
            return body.decode("utf-8-sig")
        except Exception:
            if attempt == 2:
                raise
            time.sleep(10)


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return None


def get_json(url, ymd):
    j = json.loads(http_get(url))
    got = str(j.get("date", "")).replace("/", "")
    if got and len(got) == 8 and got != ymd:
        raise RuntimeError(f"回傳日期 {got} 與要求的 {ymd} 不符")
    stat = str(j.get("stat", "ok"))
    if stat.lower() != "ok" and "沒有符合" not in stat:
        raise RuntimeError(f"伺服器回應：{stat}")
    return j


def tables(j):
    return j.get("tables") or [j]


def parse_prices(j):
    for t in tables(j):
        f = [str(x).strip() for x in t.get("fields", [])]
        code = next((i for i, x in enumerate(f) if x in ("證券代號", "代號")), None)
        close = next((i for i, x in enumerate(f) if x in ("收盤價", "收盤")), None)
        if code is not None and close is not None and t.get("data"):
            return {r[code].strip(): num(r[close]) for r in t["data"]}
    return {}


def parse_twse_inst(j):
    out = {}
    for t in tables(j):
        f = [str(x).strip() for x in t.get("fields", [])]
        if not t.get("data"):
            continue
        cols = ["證券代號", "證券名稱", "外陸資買賣超股數(不含外資自營商)",
                "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"]
        missing = [c for c in cols if c not in f]
        if missing:
            raise RuntimeError(f"證交所欄位改版，找不到：{missing}")
        c, n, a, b, d, s = (f.index(x) for x in cols)
        for r in t["data"]:
            out[r[c].strip()] = [r[n].strip(), "上市", num(r[a]), num(r[b]), num(r[d]), num(r[s])]
    return out


def parse_tpex_inst(j):
    out = {}
    for t in tables(j):
        for r in t.get("data") or []:
            if len(r) < 24:
                raise RuntimeError("櫃買中心欄位改版（欄數不足 24）")
            out[r[0].strip()] = [r[1].strip(), "上櫃", num(r[4]), num(r[13]), num(r[22]), num(r[23])]
    return out


def fetch_day(day):
    """回傳 {代號: [名稱, 市場, 收盤, 外資股, 投信股, 自營股, 合計股]}；休市或尚未公布回傳 {}"""
    ymd, slash = day.strftime("%Y%m%d"), day.strftime("%Y/%m/%d")
    cache = DATA / f"day_{ymd}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    listed = parse_twse_inst(get_json(TWSE_INST.format(ymd=ymd), ymd))
    otc = parse_tpex_inst(get_json(TPEX_INST.format(slash=slash), ymd))
    old = (dt.datetime.now(TW).date() - day).days > 7
    if not listed and not otc:
        if old:  # 確定是休市日才記住
            cache.write_text("{}", encoding="utf-8")
        return {}
    if not listed or not otc:
        raise RuntimeError("上市或上櫃其中一邊還沒有資料，稍後再執行")
    prices = parse_prices(get_json(TWSE_PRICE.format(ymd=ymd), ymd))
    otc_prices = parse_prices(get_json(TPEX_PRICE.format(slash=slash), ymd))
    if not prices or not otc_prices:
        raise RuntimeError("收盤價尚未公布或格式改版")
    prices.update(otc_prices)
    rows = {k: v[:2] + [prices.get(k)] + v[2:] for k, v in {**listed, **otc}.items()}
    cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return rows


def update_tdcc():
    """集保只提供最新一週，所以每次執行都存檔累積歷史"""
    try:
        text = http_get(TDCC[0])
    except Exception:
        text = http_get(TDCC[1])
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    if not header or "資料日期" not in header[0]:
        raise RuntimeError("集保資料格式不符")
    date, stocks = None, {}
    for r in reader:
        if len(r) < 6:
            continue
        date, code, level = r[0].strip(), r[1].strip(), int(r[2])
        if 12 <= level <= 15:  # 400張以上；15 = 千張以上
            s = stocks.setdefault(code, [0.0, 0.0])
            pct = num(r[5]) or 0
            s[0] += pct
            if level == 15:
                s[1] += pct
    if not stocks:
        raise RuntimeError("集保資料是空的")
    stocks = {k: [round(a, 2), round(b, 2)] for k, (a, b) in stocks.items()}
    (DATA / f"tdcc_{date}.json").write_text(json.dumps(stocks), encoding="utf-8")


def build_report():
    days = []
    for p in sorted(DATA.glob("day_*.json")):
        rows = json.loads(p.read_text(encoding="utf-8"))
        if rows:
            days.append((p.stem[4:], rows))
    days = days[-60:]
    if not days:
        return False
    weeks = [(p.stem[5:], json.loads(p.read_text(encoding="utf-8")))
             for p in sorted(DATA.glob("tdcc_*.json"))][-26:]
    codes = {}
    for _, rows in days:
        for k, v in rows.items():
            codes[k] = v[:2]
    stocks = []
    for code, (name, market) in codes.items():
        hist = []  # [收盤, 外資張, 投信張, 自營張, 合計張, 估算金額億]
        for _, rows in days:
            v = rows.get(code)
            if not v:
                hist.append([None, 0, 0, 0, 0, 0])
                continue
            close, total = v[2], v[6] or 0
            lots = [round((x or 0) / 1000) for x in v[3:7]]
            amt = round(total * close / 1e8, 4) if close else None
            hist.append([close] + lots + [amt])
        holders = [[d, w[code][0], w[code][1]] for d, w in weeks if code in w]
        stocks.append({"c": code, "n": name, "m": market, "h": hist, "w": holders})
    payload = json.dumps({"dates": [d for d, _ in days], "stocks": stocks},
                         ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    REPORT.write_text(PAGE.replace("__DATA__", payload), encoding="utf-8")
    return True


PAGE = r"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>台股籌碼日報</title>
<style>
:root{--bg:#fff;--fg:#1b1f24;--mut:#667;--line:#e3e6ea;--up:#c92a2a;--dn:#2b8a3e;--sel:#f1f5fb}
@media(prefers-color-scheme:dark){:root{--bg:#14171b;--fg:#e8eaed;--mut:#9aa;--line:#2b3037;--up:#ff6b6b;--dn:#51cf66;--sel:#1e252e}}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px system-ui,"Microsoft JhengHei",sans-serif}
h1{font-size:20px;margin:0 0 4px}.mut{color:var(--mut)}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}input,select{padding:6px 8px;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;white-space:nowrap;font-variant-numeric:tabular-nums}
th,td{padding:5px 9px;border-bottom:1px solid var(--line);text-align:right}th{cursor:pointer;position:sticky;top:0;background:var(--bg)}
td:nth-child(-n+3),th:nth-child(-n+3){text-align:left}tbody tr{cursor:pointer}tbody tr:hover{background:var(--sel)}
.up{color:var(--up)}.dn{color:var(--dn)}#detail{border:1px solid var(--line);border-radius:8px;padding:12px;margin-bottom:12px}
.chart{display:flex;align-items:stretch;gap:2px;height:120px;margin:8px 0}.col{flex:1;position:relative;border-bottom:1px solid var(--line)}
.col i{position:absolute;left:0;right:0}.col .p{bottom:50%;background:var(--up)}.col .q{top:50%;background:var(--dn)}
</style></head><body>
<h1>台股籌碼日報</h1><div class="mut" id="info"></div>
<div class="bar"><input id="q" placeholder="代號或名稱"><select id="mk"><option value="">上市＋上櫃</option><option>上市</option><option>上櫃</option></select>
<label><input type="checkbox" id="fav"> 只看自選股</label></div>
<div id="detail" hidden></div><div class="wrap"><table><thead><tr id="hd"></tr></thead><tbody id="tb"></tbody></table></div>
<p class="mut">張數＝股數÷1000。金額為估算值（三大法人買賣超股數×當日收盤價），非實際成交金額。大戶比例為集保庫存占比，每週公布一次。點欄位名稱可排序，點個股看明細，點 ☆ 加入自選。本表僅供研究，不構成投資建議。</p>
<script>
const D=__DATA__, last=D.dates.length-1;
const day=d=>d.slice(4,6)+"/"+d.slice(6);
const esc=s=>String(s).replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";");
let fav=new Set();try{fav=new Set(JSON.parse(localStorage.getItem("fav")||"[]"))}catch(e){}
const sum=(h,n,i)=>h.slice(-n).reduce((a,r)=>a+(r[i]||0),0);
for(const s of D.stocks){const h=s.h,w=s.w,a=w[w.length-1],b=w[w.length-2];
 let k=0;for(let i=last;i>=0&&h[i][2]>0;i--)k++;
 s.v=[h[last][0],h[last][1],h[last][2],h[last][3],h[last][5],sum(h,5,5),sum(h,20,5),k,a?a[1]:null,b?a[1]-b[1]:null,a?a[2]:null,b?a[2]-b[2]:null]}
const n5=Math.min(5,D.dates.length),n20=Math.min(20,D.dates.length);
const cols=["收盤","外資(張)","投信(張)","自營(張)","今日(億)",n5+"日(億)",n20+"日(億)","投信連買","400張以上%","週增減","千張%","週增減"];
const digits=[2,0,0,0,2,2,2,0,2,2,2,2], signed=[0,1,1,1,1,1,1,0,0,1,0,1];
let key=4,dir=-1;
function cell(x,i){if(x==null)return "<td>—</td>";const c=signed[i]?(x>0?"up":x<0?"dn":""):"";
 return `<td class="${c}">${x.toLocaleString(undefined,{minimumFractionDigits:digits[i],maximumFractionDigits:digits[i]})}</td>`}
function draw(){
 hd.innerHTML=["☆","代號","名稱"].concat(cols).map((t,i)=>`<th data-i="${i-3}">${t}${i-3===key?(dir<0?" ▼":" ▲"):""}</th>`).join("");
 const t=q.value.trim().toLowerCase();
 let l=D.stocks.filter(s=>(!t||s.c.toLowerCase().startsWith(t)||s.n.toLowerCase().includes(t))&&(!mk.value||s.m===mk.value)&&(!fav_.checked||fav.has(s.c)));
 l.sort((a,b)=>{const x=a.v[key],y=b.v[key];return x==null?1:y==null?-1:(x-y)*dir});
 tb.innerHTML=l.slice(0,200).map(s=>`<tr data-c="${esc(s.c)}"><td>${fav.has(s.c)?"★":"☆"}</td><td>${esc(s.c)}</td><td>${esc(s.n)}</td>${s.v.map(cell).join("")}</tr>`).join("");
 info.textContent=`資料日 ${D.dates[last]}｜共 ${D.dates.length} 個交易日｜符合 ${l.length} 檔，顯示前 ${Math.min(200,l.length)} 檔`}
function show(c){const s=D.stocks.find(x=>x.c===c);const max=Math.max(...s.h.map(r=>Math.abs(r[5]||0)))||1;
 detail.hidden=false;
 detail.innerHTML=`<b>${esc(s.c)} ${esc(s.n)}</b> <span class="mut">三大法人每日估算金額（紅買超、綠賣超，最大 ${max.toFixed(2)} 億）｜${day(D.dates[0])}～${day(D.dates[last])}</span>
 <div class="chart">${s.h.map((r,i)=>`<div class="col" title="${day(D.dates[i])}：${r[5]==null?"無收盤價":r[5].toFixed(2)+" 億"}"><i class="${r[5]>0?"p":"q"}" style="height:${Math.abs(r[5]||0)/max*50}%"></i></div>`).join("")}</div>
 <b>大戶持股（週）</b>${s.w.length?`<table><tr><th>日期</th><th></th><th></th><th>400張以上%</th><th>千張%</th></tr>${s.w.slice().reverse().map(w=>`<tr><td>${w[0]}</td><td></td><td></td><td>${w[1].toFixed(2)}</td><td>${w[2].toFixed(2)}</td></tr>`).join("")}</table>`:" <span class=mut>尚無資料</span>"}`;
 scrollTo(0,0)}
const fav_=document.getElementById("fav");
q.oninput=mk.onchange=fav_.onchange=draw;
hd.onclick=e=>{const i=+e.target.dataset.i;if(!(i>=0))return;dir=i===key?-dir:-1;key=i;draw()};
tb.onclick=e=>{const r=e.target.closest("tr");if(!r)return;const c=r.dataset.c;
 if(e.target.cellIndex===0){fav.has(c)?fav.delete(c):fav.add(c);try{localStorage.setItem("fav",JSON.stringify([...fav]))}catch(x){}draw()}else show(c)};
draw();
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20, help="要涵蓋的交易日數（最多 60）")
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()
    DATA.mkdir(exist_ok=True)
    problems = []

    print("更新集保大戶持股…")
    try:
        update_tdcc()
    except Exception as e:
        problems.append(f"集保大戶資料：{e}")

    want, got, errors, day = min(max(args.days, 1), 60), 0, 0, dt.datetime.now(TW).date()
    while got < want and errors < 3 and (dt.datetime.now(TW).date() - day).days < want * 2 + 20:
        if day.weekday() < 5:
            try:
                if fetch_day(day):
                    got += 1
                    errors = 0
                    print(f"  {day} 完成（{got}/{want}）")
            except Exception as e:
                errors += 1
                problems.append(f"{day}：{e}")
                print(f"  {day} 失敗：{e}")
        day -= dt.timedelta(days=1)

    if problems:
        print("\n以下項目沒有抓到（報表可能缺這些資料）：")
        for p in problems:
            print("  -", p)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{p}")  # 顯示在 GitHub 執行紀錄摘要
    if not build_report():
        print("\n沒有任何每日資料，無法產生報表。請把上面的錯誤訊息貼給我。")
        return
    print(f"\n報表已產生：{REPORT}")
    if not args.no_open:
        webbrowser.open(REPORT.as_uri())


if __name__ == "__main__":
    main()
    if sys.stdin and sys.stdin.isatty():
        input("按 Enter 結束…")
