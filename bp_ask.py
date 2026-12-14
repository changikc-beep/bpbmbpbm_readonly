# -*- coding: utf-8 -*-
"""Answer questions about the BP/BM app data from the command line — same numbers as the app.

Reads the live config.json from Google Drive (read-only) and runs
app.py's own calculation helpers (extracted by tests/smoke_test.py), so nothing is re-implemented
here and nothing is written anywhere.

    python bp_ask.py summary [2026Q3] [--buyer EcoPro] [--product BP]
    python bp_ask.py todo
    python bp_ask.py ar [--buyer POSCO]
    python bp_ask.py ship TGLHUS26090002
    python bp_ask.py ships [--buyer EcoPro] [--status provisional]
    python bp_ask.py pnl [--by month|quarter|buyer|hbl|processor|scrap] [--year 2026] [--buyer ...] [--product ...]
    python bp_ask.py stock
    python bp_ask.py feed [--product BP --product-kg 300000 --conv 82.18] [--hold [--asof 2026-12-14]]
                               # JSON for the BP/BM price calculator: stock, monthly EUR/USD, half-year margins,
                               # and with --product-kg the FIFO raw cost and storage of the next lot
    python bp_ask.py tolling [--year 2026]
                               # JSON: P&L + input kg by processor × product, stock, monthly production reports
"""
import argparse, contextlib, io, json, os, sys, warnings
from collections import defaultdict

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "tests"))
import logging; logging.disable(logging.CRITICAL)
import regression_live as R     # load_live() + app helpers in R.F

F = R.F


# ── formatting ──────────────────────────────────────────────────────────────
def usd(v):
    return "—" if v is None else f"${v:,.0f}"

def pct(v):
    return "—" if v is None else f"{v:.1f}%"

def table(rows, cols):
    """Plain-text table: rows = list of dicts, cols = [(header, key or fn)]."""
    if not rows:
        print("  (없음)"); return
    cells = [[str(c(r) if callable(c) else r.get(c, "")) for _, c in cols] for r in rows]
    heads = [h for h, _ in cols]
    w = [max(len(h), *(len(x[i]) for x in cells)) for i, h in enumerate(heads)]
    print("  " + " | ".join(h.ljust(w[i]) for i, h in enumerate(heads)))
    print("  " + "-+-".join("-" * x for x in w))
    for x in cells:
        print("  " + " | ".join(v.rjust(w[i]) if v[:1] in "$-0123456789" else v.ljust(w[i]) for i, v in enumerate(x)))


# ── lookups ─────────────────────────────────────────────────────────────────
def find_buyer(cfg, text):
    """Buyer id from a loose name ('ecopro', 'posco bm'); None when text is empty."""
    if not text:
        return None
    t = text.lower().replace(" ", "")
    hits = [b for b in cfg["buyers"] if t in f"{b['name']}{b.get('product','')}".lower().replace(" ", "")]
    if len(hits) != 1:
        names = ", ".join(f"{b['name']} ({b.get('product')})" for b in (hits or cfg["buyers"]))
        sys.exit(f"매입사 '{text}'를 하나로 특정할 수 없습니다. 후보: {names}")
    return hits[0]["id"]

def norm_q(q):
    """'2026q3' / '2026 Q3' → '2026 Q3'."""
    q = q.upper().replace(" ", "")
    return f"{q[:4]} {q[4:]}"


# ── commands ────────────────────────────────────────────────────────────────
def cmd_summary(cfg, a):
    rows = F["_batch_pnl_rows"](cfg, F["_pnl_context"](cfg))
    f_rows, f_ships = F["_filtered_pnl"](cfg, find_buyer(cfg, a.buyer), a.product, rows=rows)
    qs = sorted({F["_qtr"](s["loading_date"]) for s in f_ships})
    q = norm_q(a.quarter) if a.quarter else (max(x for x in qs if x <= F["_qtr"](F["_today"]().isoformat())) if qs else None)
    if not q:
        print("선적 실적이 없습니다."); return
    cur, prev = F["_quarter_stats"](f_rows, f_ships, q), F["_quarter_stats"](f_rows, f_ships, F["_qtr_prev"](q))
    def chg(k):
        return "—" if not prev[k] or cur[k] is None else f"{(cur[k] - prev[k]) / abs(prev[k]) * 100:+.1f}%"
    price = "—" if cur["price"] is None else f"${cur['price']:.2f}/kg"
    print(f"[{q} 요약 · 직전 {F['_qtr_prev'](q)} 대비]" + (f" 매입사={a.buyer}" if a.buyer else "") + (f" 제품={a.product}" if a.product else ""))
    print(f"  매출 {usd(cur['rev'])} ({chg('rev')}) · 선적 {cur['cnt']}건 ({chg('cnt')}) · "
          f"평균 단가 {price} ({chg('price')}) · 판매 {cur['out']/1000:,.1f} MT ({chg('out')})")
    mg_d = "—" if cur["margin"] is None or prev["margin"] is None else f"{cur['margin'] - prev['margin']:+.1f}%p"
    print(f"  실질 손익 {usd(cur['real'])} · 실질 마진율 {pct(cur['margin'])} ({mg_d}) — 판관비 제외")
    if cur["nobatch"]:
        print(f"  주의: 배치 없는 선적 {len(cur['nobatch'])}건은 매출에 빠짐: " + ", ".join(s.get("hbl") or "—" for s in cur["nobatch"]))
    for title, key, val, fmt in (("매입사별 매출", "buyer_lbl", "bp", usd), ("스크랩 유형별 매출", "sc_nm", "bp", usd),
                                 ("임가공사별 생산", "proc_nm", "out", lambda v: f"{v/1000:,.1f} MT")):
        agg = F["_pnl_agg"](cur["rows"], lambda x, k=key: x[k])
        tot = sum(v[val] for v in agg.values()) or 1
        print(f"\n  {title}")
        table(sorted(({"k": k, "v": v[val]} for k, v in agg.items()), key=lambda r: -r["v"]),
              [("구분", "k"), ("값", lambda r: fmt(r["v"])), ("비중", lambda r: f"{r['v']/tot*100:.0f}%")])
    st = defaultdict(int)
    for s in cur["ships"]:
        st[{"provisional": "가정산", "final": "확정산", "paid": "입금완료"}.get(s.get("status"), s.get("status"))] += 1
    print("\n  정산 상태: " + ", ".join(f"{k} {v}건" for k, v in st.items()))

def cmd_todo(cfg, a):
    items = F["_todo_items"](cfg)
    print(f"[할 일 {len(items)}개]")
    for dot, title, detail, loc in items:
        print(f"  - {title}: {detail}  (처리: {loc})")

def cmd_ar(cfg, a):
    rows = F["_receivable_rows"](cfg, F["_latest_index"](cfg))
    if a.buyer:   # rows carry the buyer name only (BP/BM together), so match on the name
        rows = [r for r in rows if a.buyer.lower().replace(" ", "") in r["매입사"].lower().replace(" ", "")]
    now = sum(r["확정산 잔액"] for r in rows if r["구분"] == "청구 가능")
    wait = sum(r["확정산 잔액"] for r in rows if r["구분"] != "청구 가능")
    print(f"[미수 확정산 잔액] 합계 {usd(now + wait)} = 청구 가능 {usd(now)} + INDEX 대기(추정) {usd(wait)}")
    table(sorted(rows, key=lambda r: r["예상 입금일"]),
          [("HBL", "HBL"), ("매입사", "매입사"), ("상태", "상태"), ("Final월", "Final월"), ("기준", "기준"),
           ("확정산 잔액", lambda r: usd(r["확정산 잔액"])), ("예상 입금일", "예상 입금일"), ("구분", "구분")])

def _ship_by_hbl(cfg, hbl):
    exact = [s for s in cfg["shipments"] if (s.get("hbl") or "").strip().upper() == hbl.strip().upper()]
    hits = exact or [s for s in cfg["shipments"] if hbl.upper() in (s.get("hbl") or "").upper()]
    if len(hits) != 1:
        sys.exit(f"HBL '{hbl}' 일치 {len(hits)}건: " + ", ".join(s.get("hbl") or "—" for s in hits[:10]))
    return hits[0]

def cmd_ship(cfg, a):
    s = _ship_by_hbl(cfg, a.hbl)
    b = next((x for x in cfg["buyers"] if x["id"] == s.get("buyer_id")), {})
    calc = F["_recompute_final_settlement"](cfg, s)
    print(f"[{s.get('hbl')}] {b.get('name')} ({b.get('product')}) · 상태 {s.get('status')} · 선적 {s.get('loading_date')} · ETA {s.get('eta') or '—'}")
    print(f"  중량 {float(s.get('weight_kg') or 0):,.0f} kg · Invoice {usd(float(s.get('invoice_usd') or 0))} · "
          f"Prov월 {s.get('prov_month')} · Final월 {s.get('final_month')}")
    print(f"  확정액(저장) {usd(s.get('final_amount_usd'))} · 확정산 계산값 {usd(calc)} · 기타 조정 {usd(float(s.get('other_adj_usd') or 0))}")
    print(f"  가정산 입금 {s.get('prov_paid_date') or '—'} {usd(s.get('prov_paid_usd'))} · "
          f"확정산 입금 {s.get('final_paid_date') or '—'} {usd(s.get('final_paid_usd'))} · 수출비 {usd(s.get('export_cost_usd'))}")
    mm = F["_inv_mismatch"](cfg, s)
    if mm:
        print(f"  Invoice 점검: {F['_inv_hint_text'](cfg, s)}")
    rows = [x for x in F["_batch_pnl_rows"](cfg, F["_pnl_context"](cfg)) if x["sid"] == s["id"]]
    print("\n  배치 손익")
    table(rows, [("임가공사", "proc_nm"), ("스크랩", "sc_nm"), ("투입kg", lambda x: f"{x['inp']:,.0f}"),
                 ("생산kg", lambda x: f"{x['out']:,.0f}"), ("매출", lambda x: usd(x["bp"])), ("원료비", lambda x: usd(x["raw"])),
                 ("임가공비", lambda x: usd(x["pf"])), ("수출비", lambda x: usd(x["eu"])), ("보관비", lambda x: usd(x["stor"])),
                 ("실질손익", lambda x: usd(x["bp"] - x["raw"] - x["pf"] - x["eu"] - x["stor"]))])

def cmd_ships(cfg, a):
    bid = find_buyer(cfg, a.buyer)
    bm = {b["id"]: b for b in cfg["buyers"]}
    rows = [s for s in cfg["shipments"] if (not bid or s.get("buyer_id") == bid) and (not a.status or s.get("status") == a.status)]
    table(sorted(rows, key=lambda s: s.get("loading_date") or ""),
          [("HBL", "hbl"), ("선적일", "loading_date"), ("매입사", lambda s: f"{bm.get(s.get('buyer_id'),{}).get('name')} ({bm.get(s.get('buyer_id'),{}).get('product')})"),
           ("중량kg", lambda s: f"{float(s.get('weight_kg') or 0):,.0f}"), ("Invoice", lambda s: usd(float(s.get("invoice_usd") or 0))),
           ("확정액", lambda s: usd(s.get("final_amount_usd"))), ("상태", "status"), ("Final월", "final_month")])

def cmd_pnl(cfg, a):
    rows = F["_batch_pnl_rows"](cfg, F["_pnl_context"](cfg))
    f_rows, _ = F["_filtered_pnl"](cfg, find_buyer(cfg, a.buyer), a.product, rows=rows)
    if a.year:
        f_rows = [x for x in f_rows if x["month"][:4] == str(a.year)]
    key = {"month": lambda x: x["month"], "quarter": lambda x: F["_qtr"](x["month"]), "buyer": lambda x: x["buyer_lbl"],
           "hbl": lambda x: x["hbl"], "processor": lambda x: x["proc_nm"], "scrap": lambda x: x["sc_nm"]}[a.by]
    agg = F["_pnl_agg"](f_rows, key)
    out = []
    for k, v in sorted(agg.items()):
        real = v["bp"] - v["raw"] - v["pf"] - v["eu"] - v["stor"]
        out.append({"k": k, **v, "real": real, "mg": real / v["bp"] * 100 if v["bp"] else None})
    tot = {c: sum(r[c] for r in out) for c in ("bp", "raw", "pf", "eu", "stor", "out", "real")}
    out.append({"k": "합계", **tot, "mg": tot["real"] / tot["bp"] * 100 if tot["bp"] else None})
    print(f"[손익 · {a.by}별] 판관비 제외, 원료비 FIFO 우선 — 손익 탭과 같은 엔진")
    table(out, [(a.by, "k"), ("생산MT", lambda r: f"{r['out']/1000:,.1f}"), ("매출", lambda r: usd(r["bp"])),
                ("원료비", lambda r: usd(r["raw"])), ("임가공비", lambda r: usd(r["pf"])), ("수출비", lambda r: usd(r["eu"])),
                ("보관비", lambda r: usd(r["stor"])), ("실질손익", lambda r: usd(r["real"])), ("마진율", lambda r: pct(r["mg"]))])

def cmd_stock(cfg, a):
    print("[재고 추정]")
    rows = []
    for sc in cfg["scrap_types"]:
        _, _, rem = F["_fifo_lot_trace"](cfg, sc["id"])
        rows.append({"스크랩": sc["name"], "제품": F["_sc_product"](sc),
                     "창고 원료": sum(l.get("remain", 0) for l in rem),
                     "임가공사 보유 원료": F["_at_processor_raw_kg"](cfg, sc["id"]),
                     "완제품": F["_finished_goods_kg"](cfg, sc["id"])})
    kg = lambda k: (lambda r: f"{r[k]:,.0f}")
    table(rows, [("스크랩", "스크랩"), ("제품", "제품"), ("창고 원료kg", kg("창고 원료")),
                 ("임가공사 보유kg", kg("임가공사 보유 원료")), ("완제품kg", kg("완제품"))])
    print("\n[생산·재고 대사] (임가공사 생산 보고 기준)")
    table(F["_production_recon"](cfg), [("임가공사", "임가공사"), ("스크랩", "스크랩"), ("기준월", "자료 기준월"),
          ("입고", lambda r: f"{r['임가공사 입고']:,}"), ("투입", lambda r: f"{r['투입']:,}"), ("생산", lambda r: f"{r['생산']:,}"),
          ("회수율", lambda r: pct(r["회수율(%)"])), ("선적", lambda r: f"{r['선적(배치)']:,}"),
          ("완제품 재고", lambda r: f"{r['완제품 재고(생산−선적)']:,}")])


def cmd_feed(cfg, a):
    """Machine-readable data for the BP/BM price calculator Artifact (JSON on one line)."""
    m = cfg.get("_meta") or {}
    stock = []
    for sc in cfg["scrap_types"]:
        _, _, rem = F["_fifo_lot_trace"](cfg, sc["id"])
        stock.append({"scrap": sc["id"], "name": sc["name"], "product": F["_sc_product"](sc),
                      "wh_kg": round(sum(l.get("remain", 0) for l in rem), 1),
                      "proc_kg": round(F["_at_processor_raw_kg"](cfg, sc["id"]), 1),
                      "fg_kg": round(F["_finished_goods_kg"](cfg, sc["id"]), 1)})
    # half-year margin per kg of product, by month of the batch P&L row (same engine as the P&L tab, SG&A excluded)
    halves = {}
    for x in F["_batch_pnl_rows"](cfg, F["_pnl_context"](cfg)):
        mo = x["month"] or ""
        if len(mo) < 7:
            continue
        key = f"{mo[:4]}-H{1 if int(mo[5:7]) <= 6 else 2}"
        for prod in (x.get("product") or "", "ALL"):
            if not prod:
                continue
            h = halves.setdefault((key, prod), {"half": key, "product": prod, "kg": 0.0, "real": 0.0, "ships": set(), "months": set()})
            h["kg"] += x["out"]; h["real"] += x["bp"] - x["raw"] - x["pf"] - x["eu"] - x["stor"]
            h["ships"].add(x["sid"]); h["months"].add(mo)
    hs = [{"half": h["half"], "product": h["product"], "kg": round(h["kg"], 1), "real": round(h["real"], 2),
           "margin_kg": round(h["real"] / h["kg"], 6) if h["kg"] else None, "ships": len(h["ships"]),
           "from": min(h["months"]), "to": max(h["months"])} for _, h in sorted(halves.items())]
    fx = sorted(({"month": r["month"], "rate": r["rate"]} for r in cfg.get("eur_usd_rates", []) if r.get("rate")),
                key=lambda r: r["month"])
    lot = None
    if a.product_kg and a.conv:
        sc = next((s for s in cfg["scrap_types"] if s.get("active") and F["_sc_product"](s) == (a.product or "BP")), None)
        if sc:
            lot = {"product": a.product or "BP", "product_kg": a.product_kg, "conv": a.conv,
                   **F["_next_lot_cost"](cfg, sc["id"], a.product_kg / (a.conv / 100))}
    # lot-level stock for the holding-cost / break-even panel (active scrap types of the product, or all)
    hold = None
    if a.hold:
        hold = [{"name": sc["name"], "product": F["_sc_product"](sc), **F["_hold_lots"](cfg, sc["id"], a.asof)}
                for sc in cfg["scrap_types"]
                if sc.get("active") and (not a.product or F["_sc_product"](sc) == a.product)]
    print(json.dumps({"rev": m.get("rev"), "saved_at": m.get("saved_at"), "stock": stock, "eur_usd": fx, "halves": hs,
                      "lot": lot, "hold": hold}, ensure_ascii=False))


def cmd_tolling(cfg, a):
    """Machine-readable tolling-fee base (JSON on one line): P&L and input kg by processor × product,
    raw / finished stock by scrap type, and the processors' monthly production reports."""
    m = cfg.get("_meta") or {}
    rows = F["_batch_pnl_rows"](cfg, F["_pnl_context"](cfg))
    if a.year:
        rows = [x for x in rows if (x["month"] or "")[:4] == str(a.year)]
    agg = {}
    for x in rows:
        k = (x["proc_nm"], x.get("product") or "")
        g = agg.setdefault(k, {"processor": k[0], "product": k[1], "batches": 0, "input_kg": 0.0, "output_kg": 0.0,
                               "revenue": 0.0, "raw_cost": 0.0, "fee": 0.0, "export_cost": 0.0, "storage": 0.0})
        g["batches"] += 1; g["input_kg"] += x["inp"]; g["output_kg"] += x["out"]; g["revenue"] += x["bp"]
        g["raw_cost"] += x["raw"]; g["fee"] += x["pf"]; g["export_cost"] += x["eu"]; g["storage"] += x["stor"]
    pnl = []
    for g in sorted(agg.values(), key=lambda g: (g["processor"], g["product"])):
        g = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in g.items()}
        g["profit"] = round(g["revenue"] - g["raw_cost"] - g["fee"] - g["export_cost"] - g["storage"], 2)
        pnl.append(g)
    stock = []
    for sc in cfg["scrap_types"]:
        _, _, rem = F["_fifo_lot_trace"](cfg, sc["id"])
        stock.append({"scrap": sc["id"], "name": sc["name"], "product": F["_sc_product"](sc),
                      "warehouse_kg": round(sum(l.get("remain", 0) for l in rem), 1),
                      "processor_kg": round(F["_at_processor_raw_kg"](cfg, sc["id"]), 1),
                      "finished_kg": round(F["_finished_goods_kg"](cfg, sc["id"]), 1)})
    pnames = {p["id"]: p["name"] for p in cfg.get("processors", [])}
    sprod = {s["id"]: F["_sc_product"](s) for s in cfg["scrap_types"]}
    monthly = [{"month": r.get("month"), "processor": pnames.get(r.get("processor_id"), r.get("processor_id")),
                "scrap": r.get("scrap_type_id"), "product": sprod.get(r.get("scrap_type_id")),
                "input_kg": float(r.get("input_kg") or 0), "output_kg": float(r.get("output_kg") or 0)}
               for r in sorted(cfg.get("production_monthly", []), key=lambda r: (r.get("month") or "", r.get("processor_id") or ""))]
    print(json.dumps({"rev": m.get("rev"), "saved_at": m.get("saved_at"), "pnl": pnl, "stock": stock,
                      "monthly": monthly}, ensure_ascii=False))


def _ledger_stock():
    """{scrap name: (date, kg)} closing balance of the CF / JR stock ledger in the latest 입출고 mail (local only:
    IMAP credential + tools/ingest.py)."""
    sys.path.insert(0, os.path.join(HERE, "tools"))
    import ingest as I, mail_ingest as MI
    m, _ = MI.connect()
    try:
        mail, fn, wb, _skip = I._latest_with_xlsx(m, "inout", 30)
    finally:
        m.logout()
    if wb is None:
        return None, {}
    out = {}
    for code, scrap in {**I.SCRAP, "Cell": "셀", "Mod": "모듈"}.items():
        if f"{code} 재고원장" not in wb.sheetnames:
            continue
        last = None
        for r in wb[f"{code} 재고원장"].iter_rows(values_only=True):
            d = I._day(r[1]) if len(r) > 9 else ""
            if d and isinstance(r[9], (int, float)):
                last = (d, float(r[9]))       # column J: 합계 (kg) after that line
        if last:
            out[scrap] = last
    return fn, out


def cmd_syncpreview(cfg, a):
    """What the app's '시트 동기화' would change, run on a copy (nothing is saved): the app's own sync and checks,
    input checks, stock / P&L before → after, and the stock ledger and Sungeel holdings next to the app stock."""
    import copy, gspread
    F["_gsheet_connect"] = lambda: gspread.service_account(filename=R.CREDS)
    F["_fx_autofill"] = R.T._FX_AUTOFILL            # smoke_test stubs it out; the preview wants the real ECB rates
    before, after = copy.deepcopy(cfg), copy.deepcopy(cfg)
    ok, msg = F["_sync_from_gsheets"](after)
    if not ok:
        print(f"동기화 미리보기 실패: {msg}"); return
    for k in F["_OBSOLETE_CFG_KEYS"]:
        after.pop(k, None)
    print("[동기화 미리보기] 저장하지 않음. 앱의 '시트 동기화'와 같은 계산")
    checks = F["_sync_checks"](before, after)
    for lv, tx in checks:
        print(f"  {lv}: {tx}")
    if not checks:
        print("  변경 없음")
    dq = F["_data_quality"](after)
    lbl = {"no_price_in": "입고 단가 없음", "no_price_sale": "직접판매 단가 없음", "dup_in": "입고 중복 의심",
           "dup_out": "출고 중복 의심", "tbd_old": "TBD 임시 HBL 경과"}
    bad = [(lbl[k], v) for k, v in dq.items() if v]
    print("\n[입력 점검] " + ("이상 없음" if not bad else ""))
    for k, v in bad:
        print(f"  ! {k} {len(v)}건: {F['_short_list'](v)}")

    def stock(c):
        out = {}
        for sc in c["scrap_types"]:
            _, _, rem = F["_fifo_lot_trace"](c, sc["id"])
            out[sc["name"]] = (sum(l.get("remain", 0) for l in rem), F["_at_processor_raw_kg"](c, sc["id"]),
                               F["_finished_goods_kg"](c, sc["id"]))
        return out
    sb, sa = stock(before), stock(after)
    print("\n[재고 전 → 후] kg")
    rows = []
    for name in sa:
        b, x = sb.get(name, (0, 0, 0)), sa[name]
        if any(x) or any(b):
            rows.append({"스크랩": name, **{h: f"{b[i]:,.0f} → {x[i]:,.0f}" if round(b[i]) != round(x[i]) else f"{x[i]:,.0f}"
                                           for i, h in enumerate(("창고 원료", "임가공사 보유", "완제품"))}})
    table(rows, [("스크랩", "스크랩"), ("창고 원료", "창고 원료"), ("임가공사 보유", "임가공사 보유"), ("완제품", "완제품")])

    def pl(c):
        rows_ = F["_batch_pnl_rows"](c, F["_pnl_context"](c))
        agg = F["_pnl_agg"]([x for x in rows_ if x["month"][:4] == str(a.year)], lambda x: "t").get("t")
        if not agg:
            return 0.0, 0.0
        return agg["bp"], agg["bp"] - agg["raw"] - agg["pf"] - agg["eu"] - agg["stor"]
    (rb, pb), (ra, pa) = pl(before), pl(after)
    print(f"\n[{a.year} 손익 전 → 후] 매출 {usd(rb)} → {usd(ra)} ({usd(ra - rb)}), 실질손익 {usd(pb)} → {usd(pa)} ({usd(pa - pb)})")

    print("\n[재고 대사] 원장(입출고 메일) / 앱 창고(동기화 후)")
    try:
        fn, led = _ledger_stock()
    except Exception as e:
        fn, led = None, {}
        print(f"  ! 원장 읽기 실패: {e}")
    if fn:
        print(f"  원장 파일 {fn}")
    import re as _re
    asof = (lambda mm: f"{mm.group(1)}-{mm.group(2)}-{mm.group(3)}" if mm else None)(_re.search(r"(20\d\d)(\d\d)(\d\d)", fn or ""))
    sid_ = {s["name"]: s["id"] for s in after["scrap_types"]}
    for name, (d, kg) in led.items():
        app_kg = sa.get(name, (0, 0, 0))[0]
        # movements the app already has but the ledger file (dated in its name) cannot: taken back out for the match
        late = 0.0
        if asof and name in sid_:
            s_id = sid_[name]
            late += sum(float(p.get("quantity_kg") or 0) for p in (after.get("raw_material_inventory") or {}).get(s_id, {}).get("purchases", [])
                        if (p.get("date") or "") > asof)
            late -= sum(float(x.get("quantity_kg") or 0) for x in after.get("dispatch_records", []) + after.get("direct_sales", [])
                        if x.get("scrap_type_id") == s_id and (x.get("date") or "") > asof)
            late -= sum(float(x.get("quantity_kg") or 0) for x in after.get("stock_adjustments", [])
                        if x.get("scrap_type_id") == s_id and (x.get("date") or "") > asof)       # + = decrease
        cmp_kg = app_kg - late
        diff = cmp_kg - kg
        print(f"  {name}: 원장 {kg:,.0f} (마지막 줄 {d}) / 앱 {app_kg:,.0f}"
              + (f" (파일일 {asof} 이후 증감 {late:+,.0f} 빼면 {cmp_kg:,.0f})" if abs(late) >= 1 else "")
              + ("  일치" if abs(diff) < 1 else f"  차이 {diff:+,.0f}"))
    print("\n[임가공사 보유] 성일 보고(입고 − 투입) / 앱(당사 출고 − 투입)")
    sid = {s["name"]: s["id"] for s in after["scrap_types"]}
    pid = {p["name"]: p["id"] for p in after.get("processors", [])}
    for r in F["_production_recon"](after):
        rep = float(r["임가공사 입고"]) - float(r["투입"])
        app_kg = F["_at_processor_raw_kg"](after, sid.get(r["스크랩"]), pid.get(r["임가공사"]))
        diff = app_kg - rep
        print(f"  {r['임가공사']} {r['스크랩']} (자료 {r['자료 기준월']}): 보고 {rep:,.0f} / 앱 {app_kg:,.0f}"
              + ("  일치" if abs(diff) < 1 else f"  차이 {diff:+,.0f} (운송 중 또는 계량차)"))
    if a.log:
        print("\n[동기화 로그]\n" + msg)


def build_parser():
    p = argparse.ArgumentParser(prog="bp_ask", description="BP/BM 앱 데이터 질의 (읽기 전용)", exit_on_error=False)
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("summary"); s.add_argument("quarter", nargs="?"); s.add_argument("--buyer"); s.add_argument("--product", choices=["BP", "BM"])
    sp.add_parser("todo")
    s = sp.add_parser("ar"); s.add_argument("--buyer")
    s = sp.add_parser("ship"); s.add_argument("hbl")
    s = sp.add_parser("ships"); s.add_argument("--buyer"); s.add_argument("--status", choices=["provisional", "final", "paid"])
    s = sp.add_parser("pnl"); s.add_argument("--by", default="month", choices=["month", "quarter", "buyer", "hbl", "processor", "scrap"])
    s.add_argument("--year", type=int); s.add_argument("--buyer"); s.add_argument("--product", choices=["BP", "BM"])
    sp.add_parser("stock")
    s = sp.add_parser("feed"); s.add_argument("--product", choices=["BP", "BM"])
    s.add_argument("--product-kg", type=float); s.add_argument("--conv", type=float)
    s.add_argument("--hold", action="store_true"); s.add_argument("--asof")
    s = sp.add_parser("tolling"); s.add_argument("--year", type=int)
    s = sp.add_parser("syncpreview"); s.add_argument("--year", type=int, default=F["_today"]().year); s.add_argument("--log", action="store_true")
    return p


def load_cfg():
    """Live config.json from Drive, read-only. Local: the service-account key file next to app.py.
    Cloud Run: the service account attached to the service (Application Default Credentials)."""
    if os.path.exists(R.CREDS):
        return R.load_live()
    import google.auth
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
    svc = build("drive", "v3", credentials=creds, cache_discovery=False)
    fid = os.environ.get("DRIVE_CONFIG_FILE_ID") or svc.files().list(
        q="name='config.json' and trashed=false", fields="files(id)").execute()["files"][0]["id"]
    buf = io.BytesIO(); dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=fid)); done = False
    while not done:
        _, done = dl.next_chunk()
    return json.loads(buf.getvalue().decode("utf-8"))


def ask(argv, cfg):
    """Run one query (argv like ["ar", "--buyer", "posco"]) on cfg and return the printed answer as text."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            a = build_parser().parse_args(argv)
            m = cfg.get("_meta") or {}
            if a.cmd not in ("feed", "tolling"):   # JSON commands carry rev / saved_at themselves
                print(f"(데이터: Drive config rev {m.get('rev')} · 저장 {m.get('saved_at')})")
                print()
            globals()["cmd_" + a.cmd](cfg, a)
        except SystemExit as e:          # lookup failures exit with a message (sys.exit("..."))
            if e.code not in (None, 0):
                print(e.code)
        except argparse.ArgumentError as e:
            print(f"입력 오류: {e}")
    return out.getvalue()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    try:
        build_parser().parse_args(argv)          # show usage errors before downloading
    except argparse.ArgumentError as e:
        sys.exit(f"입력 오류: {e}")
    print(ask(argv, load_cfg()), end="")


if __name__ == "__main__":
    main()
