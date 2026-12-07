"""Mail attachments -> bp_calculator_sync sheet. Dry run by default; --write applies the in/out and production rows.

    py -V:3.12 tools\\ingest.py all              # dry run of all four kinds (nothing written)
    py -V:3.12 tools\\ingest.py inout --write    # append new purchase / dispatch rows to 입고 / 출고, ledger adjustments to 재고조정
    py -V:3.12 tools\\ingest.py tolling --write  # overwrite 생산 rows (month, Sungeel, scrap) from the tolling file
    py -V:3.12 tools\\ingest.py tgl              # report: TGL report vs 선적 tab (HBL for TBD keys, ETD/ETA) — never writes
    py -V:3.12 tools\\ingest.py szamla           # report: HBLs with a TGL szamla mail but no export cost in 선적 — never writes

Rules follow the agreed manual procedures (memory: inout-mail-to-sheet, sungeel-production-update,
export-shipment-mail-to-sheet):
- 입출고: only CF (양극) and JR (젤리롤) sheets; a source row is new when neither (scrap, date, kg) nor its SZ Form /
  document number is already in the tab; rows dated before the tab's first row are ignored (opening stock covers them),
  ledger adjustment rows ('+') are not purchases.
  Purchase price: tools/prices.json (prices the user gives each month) -> the tab's price for the same scrap, origin and
  month -> the latest earlier price marked "임시 단가" (an empty price would make the raw-material cost 0).
  Dispatch type/processor are learned from rows already in the tab (same 출고처); unknown 출고처 are reported, not written.
- 생산: totals row after '합계(月 기준)' of each '양극 극판 26년 N월' / 'Dry JR 26년 N월' sheet, cross-checked with the sum of
  daily Output rows (weekly '소   계' rows excluded). Rows whose note was written by hand (not "성일 생산내역 …", or
  mentioning "상세 합계") are protected and only reported.
- TGL / szamla: report only (HBL key changes touch three tabs and MSC dates win over TGL — the user decides).
"""
import argparse, io, json, os, re, sys
from collections import defaultdict
from datetime import datetime, date
import openpyxl, gspread

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import mail_ingest as MI

SA_FILE = os.path.join(os.path.dirname(_HERE), "bp-calculator-498206-4308cbd64cba.json")
SHEET = "bp_calculator_sync"
SCRAP = {"CF": "양극", "JR": "젤리롤"}
_PRICES_FILE = os.path.join(_HERE, "prices.json")
PRICES = ({k: v for k, v in json.load(open(_PRICES_FILE, encoding="utf-8")).items() if not k.startswith("_")}
          if os.path.exists(_PRICES_FILE) else {})


# ── helpers ────────────────────────────────────────────────────────────────
def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None

def _day(v):
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v or "").strip()
    m = re.match(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""

def _norm_doc(s):
    """'HEL-SZ 966239' / 'HEL-SZ-966239' / 'hel sz966239' -> 'HELSZ966239' for matching."""
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())

def _table(ws, key):
    """(header list, data rows) of a sheet whose header row contains `key` (title rows above are skipped)."""
    rows = list(ws.iter_rows(values_only=True))
    hi = next(i for i, r in enumerate(rows) if any(isinstance(v, str) and key in v for v in r))
    hdr = [re.sub(r"\s+", " ", str(v)).strip() if v is not None else "" for v in rows[hi]]
    return hdr, [r for r in rows[hi + 1:] if any(v not in (None, "") for v in r)]

def _col(hdr, *names):
    for n in names:
        for i, h in enumerate(hdr):
            if h == n or (n.endswith("*") and h.startswith(n[:-1])):
                return i
    raise KeyError(f"열 없음: {names} in {hdr}")

def _latest_mail(m, kind, days=45):
    rx = MI.KINDS[kind]
    for uid, d, frm, subj, _ in MI.recent(m, days, kind):
        if rx.search(subj) and not re.match(r"\s*(re|fw|fwd)\s*:", subj, re.I):
            return uid, d, frm, subj
    return None

def _latest_with_xlsx(m, kind, days):
    """(mail, filename, workbook, skipped) for `kind`.
    Replies count too when they carry an Excel file (Sungeel sends updated production files as replies), and the file
    with the newest date in its name (…_YYYYMMDD / YYYYMMDD_…) wins, so an old file re-attached to a reply never
    replaces a newer one. Without a date in the name the newest mail wins. Newer original mails without any Excel
    attachment (a resend that forgot the file) are returned in `skipped` for the report."""
    # Attachment names come from BODYSTRUCTURE (already in the header fetch), so the choice is made before any
    # download and only the chosen mail is fetched in full.
    skipped, cands = [], []
    for uid, d, frm, subj, names in MI.recent(m, days, kind):
        xl = [n for n in names if n.lower().endswith((".xlsx", ".xlsm"))]
        if not xl:
            if not re.match(r"\s*(re|fw|fwd)\s*:", subj, re.I) and not cands:
                skipped.append((uid, d, frm, subj))
            continue
        dm = re.search(r"(20\d{6})", xl[0])
        cands.append(((dm.group(1) if dm else ""), int(uid), (uid, d, frm, subj)))
    for c in sorted(cands, key=lambda c: (c[0], c[1]), reverse=True):
        fn, wb = _xlsx(m, c[2][0])
        if wb is not None:
            return c[2], fn, wb, skipped
    return None, None, None, skipped

def _xlsx(m, uid):
    for fn, blob in MI.attachments(m, uid):
        if fn.lower().endswith((".xlsx", ".xlsm")):
            return fn, openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    return None, None

def _sheet():
    return gspread.service_account(filename=SA_FILE).open(SHEET)


# ── 입출고 ──────────────────────────────────────────────────────────────────
def _ledger_desc(wb, name):
    """{date: [description, ...]} from a '재고원장' sheet (date in column B, description in column C)."""
    out = defaultdict(list)
    if name not in wb.sheetnames:
        return out
    for r in wb[name].iter_rows(values_only=True):
        if len(r) > 2 and isinstance(r[1], (datetime, date)) and r[2] not in (None, ""):
            out[_day(r[1])].append(str(r[2]).strip())
    return out


# ledger descriptions -> the 출고처 name the sheet's earlier rows use
_LEDGER_TO = ((r"성일|sungeel", "Sungeel"), (r"모니퍼|monifer", "MONIFER"), (r"granul", "Granuline"), (r"isbm|is eco", "ISBM"))


def _to_from_ledger(descs):
    hits = {to for d in descs for rx, to in _LEDGER_TO if re.search(rx, d, re.I)}
    return hits.pop() if len(hits) == 1 else None


def parse_cellmod(wb):
    """Cell and Module movements of the logistics workbook for the 셀·모듈 tab: {'in','out','adj'} per 품목."""
    res = {"in": [], "out": [], "adj": []}
    for code, item in (("Cell", "셀"), ("Mod", "모듈")):
        if f"{code} 입고" not in wb.sheetnames:
            continue
        hdr, rows = _table(wb[f"{code} 입고"], "하역일")
        c_org, c_det, c_kg, c_pl, c_sz, c_day = (_col(hdr, "출발지"), _col(hdr, "발주일"), _col(hdr, "중량*", "SK 기준 중량 (kg)"),
                                                 _col(hdr, "Pallets", "Ton Bag"), _col(hdr, "SZ Form No."), _col(hdr, "하역일"))
        for r in rows:
            d, kg, org = _day(r[c_day]), _num(r[c_kg]), str(r[c_org] or "").strip()
            if not d or not kg:
                continue
            if org == "+":
                res["adj"].append({"scrap": item, "date": d, "delta": kg, "src": f"{code} 입고"})
                continue
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 #]*", org):
                continue
            det = str(r[c_det] or "").strip()
            res["in"].append({"item": item, "date": d, "kg": kg, "pallets": _num(r[c_pl]), "doc": str(r[c_sz] or "").strip(),
                              "origin": org, "detail": det if det not in ("", "None") and not _day(det) else ""})
        ledger = _ledger_desc(wb, f"{code} 재고원장")
        hdr, rows = _table(wb[f"{code} 출고"], "출고일")
        c_to, c_no, c_prod, c_day = _col(hdr, "출고처"), _col(hdr, "#"), _col(hdr, "제품"), _col(hdr, "출고일")
        c_kg, c_gr, c_pl = _col(hdr, "중량_net(kg)"), _col(hdr, "중량_gross(kg)"), _col(hdr, "Pallets")
        c_pr, c_doc = _col(hdr, "단가 (USD)", "단가"), _col(hdr, "서류번호")
        for r in rows:
            d, kg, to = _day(r[c_day]), _num(r[c_kg]), str(r[c_to] or "").strip()
            if not d or not kg:
                continue
            if any(str(x or "").strip() == "+" for x in r[:4]) or "재고조정" in str(r[c_prod] or ""):
                res["adj"].append({"scrap": item, "date": d, "delta": -kg, "src": f"{code} 출고"})
                continue
            if to in ("", "None"):
                to = _to_from_ledger(ledger.get(d, [])) or ""
            desc = next((x for x in ledger.get(d, []) if re.search(r"항차|#", x)), "")
            res["out"].append({"item": item, "date": d, "kg": kg, "to": to, "no": str(r[c_no] or "").strip(),
                               "prod": str(r[c_prod] or "").strip(), "gross": _num(r[c_gr]), "pallets": _num(r[c_pl]),
                               "price": _num(r[c_pr]), "doc": str(r[c_doc] or "").strip().replace("\xa0", ""), "desc": desc})
    return res


def plan_cellmod(src, sh):
    """New 셀·모듈 tab rows (matched on 품목 + date + kg + 구분, or the document number), with running 잔량."""
    ws = sh.worksheet("셀·모듈")
    v = ws.get_all_values()
    have, docs, bal, first, last = set(), set(), {}, {}, {}
    for r in v[1:]:
        r = r + [""] * 11
        it, d, kind = r[0].strip(), _day(r[1]), r[2].strip()
        if not it or not d:
            continue
        kg = _num(r[4]) or _num(r[5]) or 0
        have.add((it, d, kind, round(kg)))
        if r[9].strip():
            docs.add((it, _norm_doc(r[9])))
        if _num(r[6]) is not None:
            bal[it] = _num(r[6])
        first[it] = min(first.get(it, d), d)
        last[it] = max(last.get(it, d), d)
    # the tab was copied by hand up to its last row (shipments sometimes combined, dates and adjustments revised),
    # so only ledger movements from the tab's last date on are compared; earlier history is left as it is
    new = []
    moves = [("입고", x) for x in src["in"]] + [("출고", x) for x in src["out"]]
    for kind, x in sorted(moves, key=lambda m: (m[1]["date"], m[0] == "출고")):
        it = x["item"]
        if x["date"] < last.get(it, "9999") or (it, x["date"], kind, round(x["kg"])) in have \
                or (x["doc"] and (it, _norm_doc(x["doc"])) in docs):
            continue
        bal[it] = bal.get(it, 0) + (x["kg"] if kind == "입고" else -x["kg"])
        if kind == "입고":
            desc = f"{x['origin']} · {x['detail'] or x['origin']}"
            row = [it, x["date"], "입고", desc, f"{x['kg']:.0f}", "", f"{bal[it]:.0f}", "", "", x["doc"],
                   f"{x['pallets']:.0f} 팔레트" if x["pallets"] else ""]
        else:
            desc = " · ".join(s for s in (x["desc"] or (f"{x['to']} #{x['no']}" if x["no"] else ""), x["to"], x["prod"]) if s)
            amt = round(x["price"] * x["kg"], 2) if x["price"] else ""
            note = " · ".join(s for s in (f"gross {x['gross']:,.0f}" if x["gross"] else "",
                                          f"{x['pallets']:.0f} 팔레트" if x["pallets"] else "") if s)
            row = [it, x["date"], "출고", desc, "", f"{x['kg']:.0f}", f"{bal[it]:.0f}",
                   f"{x['price']:g}" if x["price"] else "", f"{amt:g}" if amt != "" else "", x["doc"], note]
        new.append({**x, "kind": kind, "row": row, "no_to": kind == "출고" and not x["to"]})
    adj = [a for a in src["adj"] if a["date"] > last.get(a["scrap"], "9999")]
    return {"new": new, "ws": ws, "adj": adj, "last": last}


def parse_inout(wb):
    """{'in': [...], 'out': [...], 'incomplete': [...]} from the logistics workbook (CF/JR only)."""
    res = {"in": [], "out": [], "incomplete": [], "adj": [], "blank_to": [], "filled_to": []}
    for code, scrap in SCRAP.items():
        hdr, rows = _table(wb[f"{code} 입고"], "하역일")
        c_org, c_kg, c_tb, c_sz, c_day = (_col(hdr, "출발지"), _col(hdr, "SK 기준 중량 (kg)", "중량(kg) SK기준", "중량*"),
                                          _col(hdr, "Ton Bag", "Pallets"), _col(hdr, "SZ Form No."), _col(hdr, "하역일"))
        for r in rows:
            d, kg = _day(r[c_day]), _num(r[c_kg])
            org_raw = str(r[c_org] or "").strip()
            if d and org_raw == "+" and kg:
                res["adj"].append({"scrap": scrap, "date": d, "delta": kg, "src": f"{code} 입고"})   # ledger increase
                continue
            if not d or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]+", org_raw):
                continue      # year-separator rows are not purchases
            item = {"scrap": scrap, "date": d, "kg": kg, "bags": _num(r[c_tb]), "doc": str(r[c_sz] or "").strip(),
                    "origin": str(r[c_org] or "").strip()}
            (res["in"] if kg and kg > 0 else res["incomplete"]).append(item)
        hdr, rows = _table(wb[f"{code} 출고"], "출고일")
        c_to, c_day, c_kg, c_tb = _col(hdr, "출고처"), _col(hdr, "출고일"), _col(hdr, "중량_net(kg)"), _col(hdr, "Ton Bag", "Pallets")
        c_pr = _col(hdr, "단가 (USD)", "단가")
        c_sz = _col(hdr, "SZ Form") if "SZ Form" in hdr else _col(hdr, "서류번호")
        c_doc2 = _col(hdr, "서류번호") if "SZ Form" in hdr and "서류번호" in hdr else None
        c_prod = _col(hdr, "제품") if "제품" in hdr else None
        ledger = _ledger_desc(wb, f"{code} 재고원장")
        for r in rows:
            d, kg, to = _day(r[c_day]), _num(r[c_kg]), str(r[c_to] or "").strip()
            if d and kg and (any(str(x or "").strip() == "+" for x in r[:4])
                             or (c_prod is not None and str(r[c_prod] or "").strip() == "재고조정")):
                res["adj"].append({"scrap": scrap, "date": d, "delta": -kg, "src": f"{code} 출고"})  # ledger decrease
                continue
            if d and kg and kg > 0 and to in ("", "None") and str(r[c_sz] or "").strip() not in ("", "None"):
                # a real dispatch whose 출고처 cell was left blank (2026-12-02 '성일 45항차'): the stock ledger sheet
                # still names it, so the destination is taken from there; anything else is reported, not guessed
                to = _to_from_ledger(ledger.get(d, []))
                if not to:
                    res["blank_to"].append({"scrap": scrap, "date": d, "kg": kg, "doc": str(r[c_sz] or "").strip(),
                                            "ledger": ledger.get(d, [])})
                    continue
                res["filled_to"].append({"scrap": scrap, "date": d, "kg": kg, "to": to, "ledger": ledger.get(d, [])})
            if not d or not to or to == "None" or re.fullmatch(r"[\d+]+", to):
                continue      # subtotal rows of the ledger
            docs = [str(r[c_sz] or "").strip()] + ([str(r[c_doc2] or "").strip()] if c_doc2 is not None else [])
            item = {"scrap": scrap, "date": d, "kg": kg, "bags": _num(r[c_tb]), "to": to, "price": _num(r[c_pr]),
                    "doc": " / ".join(x for x in docs if x and x != "None")}
            (res["out"] if kg and kg > 0 else res["incomplete"]).append(item)
    return res

def plan_inout(src, sh):
    ws_in, ws_out = sh.worksheet("입고"), sh.worksheet("출고")
    v_in, v_out = ws_in.get_all_values(), ws_out.get_all_values()
    in_keys, in_docs, first_in, price = set(), set(), {}, defaultdict(dict)   # price[(scrap, origin)][YYYY-MM] = p
    for r in v_in[1:]:
        r = r + [""] * 7
        sc, d, kg, p, note, org = r[0], _day(r[1]), _num(r[2]), _num(r[4]), r[5], r[6].strip()
        if not sc or not d:
            continue
        in_keys.add((sc, d, round(kg or 0)))
        in_docs.update(_norm_doc(x) for x in re.findall(r"[A-Z]{2,4}-?SZ[- ]?\d{4,7}", note.upper()))
        first_in[sc] = min(first_in.get(sc, d), d)
        if p:
            price[(sc, org)][d[:7]] = p
    out_keys, out_docs, first_out, learned = set(), set(), {}, {}
    for r in v_out[1:]:
        r = r + [""] * 8
        typ, d, sc, kg, note = r[0], _day(r[1]), r[2], _num(r[4]), r[6]
        if not sc or not d:
            continue
        out_keys.add((sc, d, round(kg or 0)))
        out_docs.update(_norm_doc(x) for x in re.findall(r"[A-Z]{2,4}-?SZ[- ]?\d{4,8}|A\d{11}", note.upper()))
        if typ != "재고조정":
            first_out[sc] = min(first_out.get(sc, d), d)
    # learn 출발지 -> origin label and 출고처 -> (type, processor) from rows that already match
    org_map = {}
    for it in src["in"]:
        for r in v_in[1:]:
            r = r + [""] * 7
            if (r[0], _day(r[1]), round(_num(r[2]) or 0)) == (it["scrap"], it["date"], round(it["kg"])) and r[6].strip():
                org_map.setdefault(it["origin"].upper(), r[6].strip())
    for it in src["out"]:
        for r in v_out[1:]:
            r = r + [""] * 8
            if (r[2], _day(r[1]), round(_num(r[4]) or 0)) == (it["scrap"], it["date"], round(it["kg"])):
                learned.setdefault(it["to"].upper(), (r[0], r[3]))
    new_in, new_out, unknown = [], [], []
    for it in src["in"]:
        if it["date"] < first_in.get(it["scrap"], "9999"):
            continue
        if (it["scrap"], it["date"], round(it["kg"])) in in_keys or (it["doc"] and _norm_doc(it["doc"]) in in_docs):
            continue
        org = org_map.get(it["origin"].upper(), it["origin"])
        hist = price.get((it["scrap"], org), {})
        p = PRICES.get(it["date"][:7], {}).get(f"{it['scrap']}/{org}")      # prices the user gave for the month
        if p is None:
            p = hist.get(it["date"][:7])
        temp = False
        if p is None:
            prev = sorted(k for k in hist if k < it["date"][:7])
            p, temp = (hist[prev[-1]], True) if prev else (None, True)
        note = f"{it['doc']} / {int(it['date'][5:7])}월 " + ("임시 단가" if temp else "단가")
        new_in.append({**it, "origin": org, "price": p, "temp": temp,
                       "row": [it["scrap"], it["date"], f"{it['kg']:.0f}", f"{it['bags']:.0f}" if it["bags"] else "",
                               "" if p is None else f"{p:g}", note, org]})
    for it in src["out"]:
        if it["date"] < first_out.get(it["scrap"], "9999"):
            continue
        docs = [_norm_doc(x) for x in it["doc"].split(" / ") if x]
        if (it["scrap"], it["date"], round(it["kg"])) in out_keys or any(dd in out_docs for dd in docs):
            continue
        kind = learned.get(it["to"].upper())
        if not kind:
            unknown.append(it)
            continue
        typ, proc = kind
        new_out.append({**it, "row": [typ, it["date"], it["scrap"], proc if typ == "임가공출고" else "", f"{it['kg']:.0f}",
                                      f"{it['bags']:.0f}" if it["bags"] else "", it["doc"],
                                      f"{it['price']:g}" if (typ == "직접판매" and it["price"]) else ""]})
    return {"new_in": new_in, "new_out": new_out, "unknown_out": unknown, "ws_in": ws_in, "ws_out": ws_out}


def plan_adj(src, sh, mail_tag):
    """Ledger adjustment rows not yet in the 재고조정 tab (matched by date + scrap + signed kg)."""
    ws = sh.worksheet("재고조정")
    rows = [r for r in ws.get_all_values()[1:] if len(r) > 2]
    have = {(_day(r[0]), r[1].strip(), round(_num(r[2]) or 0)) for r in rows}
    by_day, notes = defaultdict(list), defaultdict(str)
    for r in rows:
        by_day[(_day(r[0]), r[1].strip())].append(round(_num(r[2]) or 0))
        notes[(_day(r[0]), r[1].strip())] += " " + " ".join(r[3:5])
    new, handled = [], []
    for a in src["adj"]:
        if (a["date"], a["scrap"], round(a["delta"])) in have:
            continue
        if f"{abs(a['delta']):,.0f}" in notes.get((a["date"], a["scrap"]), ""):
            continue      # the tab entry already explains this ledger amount (04-30 양극 −29,405 → −6,273): settled
        if by_day.get((a["date"], a["scrap"])):
            # the tab already holds a hand-reconciled entry for that day (e.g. 04-30 net of the opening-stock gap)
            handled.append({**a, "tab": by_day[(a["date"], a["scrap"])]})
            continue
        new.append({**a, "row": [a["date"], a["scrap"], f"{a['delta']:g}", f"원장 재고조정 ({a['src']} '+' 행)",
                                 f"입출고 메일 {mail_tag}"]})
    return {"new": new, "handled": handled, "ws": ws}


# ── 생산 (성일 톨링) ────────────────────────────────────────────────────────
def parse_tolling(wb):
    out = []
    for ws in wb.worksheets:
        m = re.match(r"(양극 극판|Dry JR)\s*(\d{2})년\s*(\d{1,2})월", ws.title)
        if not m:
            continue
        scrap = "양극" if m.group(1) == "양극 극판" else "젤리롤"
        month = f"20{m.group(2)}-{int(m.group(3)):02d}"
        rows = list(ws.iter_rows(values_only=True))
        ti = next((i for i, r in enumerate(rows) if r and isinstance(r[0], str) and r[0].strip().startswith("합계")), None)
        if ti is None or ti + 1 >= len(rows):
            out.append({"month": month, "scrap": scrap, "error": "합계 행 없음"}); continue
        lab = [str(v or "").strip() for v in rows[ti]]
        val = rows[ti + 1]
        ix = lambda name: next(i for i, s in enumerate(lab) if name in s)
        rec = {"month": month, "scrap": scrap, "in": _num(val[ix("총입고")]), "input": _num(val[ix("총투입")]),
               "output": _num(val[ix("분말회수율") + 1]), "byprod": _num(val[ix("부산물")]), "defect": _num(val[ix("불량")])}
        # cross-check: sum of daily Output (col 5) above the totals row; weekly '소   계' rows (label in 2nd cell) excluded
        _is_sub = lambda r: any(isinstance(x, str) and "소" in x and "계" in x for x in r[:3])
        _dsum = lambda c: sum(_num(r[c]) or 0 for r in rows[3:ti] if r and len(r) > c and not _is_sub(r) and _num(r[c]))
        rec["detail_output"] = _dsum(5)
        # by-product / defect weights sit in the columns after their '부산물' / '불량' labels (June 2026: the totals
        # row said 14,888 / 2,358 while the daily rows add up to 27,659 / 5,250)
        rec["detail_byprod"], rec["detail_defect"] = _dsum(ix("부산물") + 1), _dsum(ix("불량") + 1)
        # user rule 2026-11-30: by-product and defect come from the daily rows (the totals row runs short)
        rec["sum_byprod"], rec["sum_defect"] = rec["byprod"], rec["defect"]
        rec["byprod"], rec["defect"] = rec["detail_byprod"], rec["detail_defect"]
        out.append(rec)
    return out

def plan_tolling(recs, sh, file_tag):
    ws = sh.worksheet("생산")
    v = ws.get_all_values()
    idx = {(r[0], r[1], r[2]): i for i, r in enumerate(v) if i and len(r) >= 3}
    changes = []
    for rc in recs:
        if "error" in rc:
            changes.append({"rec": rc, "action": "error"}); continue
        new = [rc["month"], "Sungeel", rc["scrap"]] + [f"{(rc[k] or 0):.0f}" for k in ("in", "input", "output", "byprod", "defect")]
        i = idx.get((rc["month"], "Sungeel", rc["scrap"]))
        cur = (v[i] + [""] * 9)[:8] if i is not None else None
        if cur and [str(_num(x) or 0) for x in cur[3:8]] == [str(_num(x) or 0) for x in new[3:8]]:
            continue
        note = (v[i] + [""] * 9)[8] if i is not None else ""
        if cur and (not note.startswith("성일 생산내역") or "상세 합계" in note):
            changes.append({"rec": rc, "action": "protected", "old": cur, "row": new, "note": note}); continue
        changes.append({"rec": rc, "action": "update" if cur else "append", "row_index": (i + 1) if i is not None else None,
                        "old": cur, "row": new + [f"성일 생산내역 {file_tag}"]})
    return {"changes": changes, "ws": ws}


# ── TGL report / szamla (report only) ───────────────────────────────────────
def parse_tgl(wb):
    hdr, rows = _table(wb.worksheets[0], "HBL")
    c = {k: _col(hdr, k) for k in ("HBL", "CONTAINER", "INVOICE", "ETD", "ETA", "VESSEL / VOY", "LOADING", "20FT", "40FT")}
    out, last, left = [], {}, 0
    for r in rows:
        inv = str(r[c["INVOICE"]] or "").strip()
        if not inv.startswith("KHEEXP"):
            continue
        hbl = str(r[c["HBL"]] or "").strip()
        if hbl and hbl != "None":
            last = {"hbl": hbl, "etd": _day(r[c["ETD"]]), "eta": _day(r[c["ETA"]]), "vessel": str(r[c["VESSEL / VOY"]] or "")}
            # the HBL row holds the container count; the next count-1 rows (HBL cell empty) belong to the same HBL
            left = int((_num(r[c["20FT"]]) or 0) + (_num(r[c["40FT"]]) or 0)) - 1
        elif left > 0:
            left -= 1
        else:
            last = {}                   # a row without HBL beyond the group: HBL not issued yet, never inherited
        out.append({"invoice": inv, "container": str(r[c["CONTAINER"]] or ""), "loading": _day(r[c["LOADING"]]), **last})
    return out

def report_tgl(items, sh):
    v = sh.worksheet("선적").get_all_values()
    by_inv = {r[1].strip(): r for r in v[1:] if len(r) > 10 and r[1].strip()}
    hbls = {re.sub(r"-\d+$", "", r[0].strip()) for r in v[1:] if r and r[0].strip()}
    recent = date.today().toordinal() - 75
    lines = []
    for it in items:
        r = by_inv.get(it["invoice"])
        if not r and it.get("hbl") in hbls:
            continue      # older shipments: several invoices in one row of the HBL
        if not r:
            lines.append(f"시트에 없는 Invoice {it['invoice']} (컨테이너 {it['container']}, 상차 {it['loading']}, TGL HBL {it.get('hbl') or '미정'})")
            continue
        if _day(r[2]) and date.fromisoformat(_day(r[2])).toordinal() < recent:
            continue      # loaded long ago: date differences are history
        hbl, etd, eta = r[0].strip(), _day(r[9]), _day(r[10])
        if hbl.upper().startswith("TBD") and it.get("hbl"):
            lines.append(f"{it['invoice']}: 시트 {hbl} → TGL HBL {it['hbl']} (선적/배치/컨테이너 탭 키 교체 필요)")
        # ETD/ETA follow the MSC container tracking (user rule 2026-11-30): TGL dates are never compared,
        # only a blank sheet date is flagged so the MSC value gets looked up
        if not etd or not eta:
            lines.append(f"{it['invoice']} ({hbl}): 시트 ETD/ETA 비어 있음 {etd or '—'} / {eta or '—'} (MSC 조회값 입력 필요)")
    return lines

def report_szamla(m, sh, days):
    v = sh.worksheet("선적").get_all_values()
    cost = defaultdict(list)
    for r in v[1:]:
        if r and r[0].strip():
            cost[re.sub(r"-\d+$", "", r[0].strip())].append(r[11].strip() if len(r) > 11 else "")
    seen, lines = set(), []
    for uid, d, frm, subj, _ in MI.recent(m, days, "szamla"):
        mh = re.search(r"SURRENDER\s*BL.*?(TGLHUS\d+)", subj, re.I)
        if not mh or mh.group(1) in seen:
            continue
        seen.add(mh.group(1))
        c = cost.get(mh.group(1))
        state = "시트에 없음" if c is None else ("수출비 입력됨" if all(c) else f"수출비 미입력 {sum(1 for x in c if not x)}행")
        lines.append(f"{mh.group(1)}: szamla 메일 {d[:16]}, {state}")
    return lines


# ── 수출 선적: 통관 메일 → 선적/배치/컨테이너, TBD → HBL, szamla → 수출비 ──────────────
# The customs mail body (Lili / 김병주 → RoyalSped) carries one line per invoice:
#   "2026.11.11. KHEEXP-2026-46 Nettó súly: 16,073 kg Bruttó súly: 16,368 kg Konténerszám: MSMU7988497 ..."
# Buyer and unit price are only on the scanned Commercial Invoice, so they default to the latest shipment and are
# shown for checking against the page images (--png); --buyer/--price/... override them.
_EXP_LINE = re.compile(r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*(KHEEXP-\d{4}-\d+)\s+Nett[oó]\s*s[uú]ly\s*:\s*([\d.,]+)\s*kg"
                       r"\s+Brutt[oó]\s*s[uú]ly\s*:\s*([\d.,]+)\s*kg\s+Kont[eé]nersz[aá]m\s*:\s*([A-Z]{4}\s?\d{7})", re.I)
SHIP_COLS = 26          # 선적 tab width (A..Z)

def _kg(s):
    """'16,073' / '16.073' / '16073' -> 16073.0 (thousand separators only; weights are whole kg)."""
    s = s.strip()
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    return float(s.replace(",", "."))

def _inv_set(cell):
    """Invoice numbers in a 선적 cell: 'KHEEXP-2026-39, 40' / 'KHEEXP-2026-11~15' / 'KHEEXP-2026-11, 12, 14, 15'."""
    out = set()
    for mm in re.finditer(r"KHEEXP-(\d{4})-([\d,\s~\-–]+)", str(cell or "")):
        y = mm.group(1)
        for tok in re.split(r"\s*,\s*", mm.group(2).strip(" ,")):
            rg = re.fullmatch(r"(\d+)\s*[~\-–]\s*(\d+)", tok)
            if rg:
                out.update(f"KHEEXP-{y}-{n}" for n in range(int(rg.group(1)), int(rg.group(2)) + 1))
            elif tok.isdigit():
                out.add(f"KHEEXP-{y}-{tok}")
    return out

def _amt(x):
    """2 decimals without trailing zeros, like the hand-entered cells ('106970', '97342.7', '101120.43')."""
    return f"{x:.2f}".rstrip("0").rstrip(".")

def _inv_no(inv):
    return int(inv.rsplit("-", 1)[1])

def _prev_month(d):
    y, mo = int(d[:4]), int(d[5:7]) - 1
    return f"{y - (mo == 0)}-{(mo or 12):02d}"

def _fetch_msg(m, uid):
    import email
    typ, rows = m.uid("fetch", uid, "(BODY.PEEK[])")
    return email.message_from_bytes(rows[0][1])

def _render_pdf(blob, png_dir, stem, dpi=110):
    import pymupdf
    os.makedirs(png_dir, exist_ok=True)
    doc, paths = pymupdf.open(stream=blob, filetype="pdf"), []
    for i, pg in enumerate(doc):
        if i >= 8:
            break
        p = os.path.join(png_dir, f"{stem}_p{i + 1}.png")
        pg.get_pixmap(dpi=dpi).save(p)
        paths.append(p)
    return paths

def parse_export_mails(m, days):
    """[{date, invoice, net, gross, container, uid, mail_date, sender}] from original customs mails, oldest first."""
    out, seen = [], set()
    for uid, d, frm, subj, names in sorted(MI.recent(m, days, "export"), key=lambda x: int(x[0])):
        if re.match(r"\s*(re|fw|fwd)\s*:", subj, re.I) or not re.search(r"@(khenergy|kheecotech)\.co\.kr", frm, re.I):
            continue        # RoyalSped's replies and forwards repeat the lines
        body = MI._body(_fetch_msg(m, uid))
        for mm in _EXP_LINE.finditer(re.sub(r"\s+", " ", body)):
            inv = mm.group(4).upper()
            if inv in seen:
                continue
            seen.add(inv)
            out.append({"date": f"{int(mm.group(1)):04d}-{int(mm.group(2)):02d}-{int(mm.group(3)):02d}", "invoice": inv,
                        "net": _kg(mm.group(5)), "gross": _kg(mm.group(6)), "container": mm.group(7).replace(" ", "").upper(),
                        "uid": uid, "mail_date": d, "sender": frm, "pdfs": [n for n in names if inv.lower() in n.lower()
                                                                            and n.lower().endswith(".pdf") and "eseti" not in n.lower()]})
    return out

def plan_export(items, sh, ov):
    """New shipments (TBD keys) for invoices not yet in 선적, with buyer / price defaults from the latest shipment."""
    v_s, v_b, v_c = (sh.worksheet(t).get_all_values() for t in ("선적", "배치", "컨테이너"))
    have = set().union(*(_inv_set(r[1]) for r in v_s[1:] if len(r) > 1)) if len(v_s) > 1 else set()
    keys = {r[0].strip() for r in v_s[1:] if r and r[0].strip()}
    conts = {r[1].strip().upper() for r in v_c[1:] if len(r) > 1}
    rows = [r + [""] * SHIP_COLS for r in v_s[1:] if r and r[0].strip() and _day(r[2])]
    last = max(rows, key=lambda r: (_day(r[2]), r[0])) if rows else None
    batch = {r[0].strip(): r + [""] * 9 for r in v_b[1:] if r and r[0].strip()}
    lb = batch.get(last[0].strip(), [""] * 9) if last else [""] * 9
    dflt = {"buyer": last[3].strip() if last else "", "contract": last[23].strip() if last else "",
            "processor": lb[1].strip(), "scrap": lb[2].strip(), "price": _num(lb[6]),
            "from": f"{last[0].strip()} ({last[1].strip()}, {_day(last[2])})" if last else "—"}
    if dflt["price"] is None and last and _num(last[4]):
        dflt["price"] = round(_num(last[5]) / _num(last[4]), 4)
    pick = {k: (ov.get(k) if ov.get(k) not in (None, "") else dflt[k]) for k in ("buyer", "contract", "processor", "scrap", "price")}
    new, skipped = [], []
    for it in items:
        if it["invoice"] in have:
            continue
        key = f"TBD-{_inv_no(it['invoice'])}"
        if key in keys:
            skipped.append((it, f"키 {key} 이미 있음")); continue
        if it["container"] in conts:
            skipped.append((it, f"컨테이너 {it['container']} 이미 컨테이너 탭에 있음(Invoice No 확인)")); continue
        p = pick["price"]
        usd = round(it["net"] * p, 2) if p else None
        note = (f"통관 메일 {it['date']} 자동 입력(ingest.py export): 컨테이너 {it['container']}, gross {it['gross']:,.0f} kg, "
                f"단가 {p:g}" if p else f"통관 메일 {it['date']} 자동 입력(ingest.py export): 컨테이너 {it['container']}")
        ship = [key, it["invoice"], it["date"], pick["buyer"], f"{it['net']:.0f}", "" if usd is None else _amt(usd),
                _prev_month(it["date"]), it["date"][:7], "provisional"] + [""] * 14 + [pick["contract"], note, ""]
        bat = [key, pick["processor"], pick["scrap"], "", f"{it['net']:.0f}", "", "" if p is None else f"{p:g}", "",
               f"{it['invoice']}, 투입 미기재(성일 생산 회수율로 역산)"]
        con = [key, it["container"], f"{it['net']:.0f}", "" if usd is None else _amt(usd), "", "", ""]
        new.append({**it, "key": key, "usd": usd, "ship": ship, "batch": bat, "cont": con})
    missing = [k for k in ("buyer", "price", "processor", "scrap") if pick[k] in (None, "")]
    return {"new": new, "skipped": skipped, "pick": pick, "dflt": dflt, "missing": missing,
            "overridden": [k for k in ("buyer", "contract", "processor", "scrap", "price") if ov.get(k) not in (None, "")]}

def plan_hbl_swap(tgl_items, sh):
    """TBD-<n> keys whose invoice now has an HBL in the TGL report -> HBL / HBL-1 / … (one row per invoice)."""
    v_s = sh.worksheet("선적").get_all_values()
    keys = [r[0].strip() for r in v_s[1:] if r and r[0].strip()]
    tbd = {r[1].strip().upper(): r[0].strip() for r in v_s[1:] if len(r) > 1 and r[0].strip().upper().startswith("TBD")}
    by_hbl = defaultdict(list)
    for it in tgl_items:
        if it.get("hbl") and it["invoice"].upper() in tbd:
            by_hbl[it["hbl"]].append(it["invoice"].upper())
    swaps = []
    for hbl, invs in sorted(by_hbl.items()):
        used = {k for k in keys if re.sub(r"-\d+$", "", k) == hbl}
        free = (f"{hbl}" if i == 0 else f"{hbl}-{i}" for i in range(50))
        for inv in sorted(invs, key=_inv_no):
            new = next(k for k in free if k not in used)
            used.add(new)
            swaps.append({"invoice": inv, "old": tbd[inv], "new": new})
    return swaps

def apply_hbl_swap(sh, swaps, tag):
    """Rename the key in column A of 선적 / 배치 / 컨테이너 (the app matches the shipment by date + buyer + weight)."""
    done = defaultdict(int)
    mp = {s["old"]: s["new"] for s in swaps}
    for t in ("선적", "배치", "컨테이너"):
        ws = sh.worksheet(t)
        v = ws.get_all_values()
        upd = []
        for i, r in enumerate(v[1:], start=2):
            if r and r[0].strip() in mp:
                upd.append({"range": f"A{i}", "values": [[mp[r[0].strip()]]]})
                if t == "선적" and len(r) > 24:
                    note = r[24].strip()
                    upd.append({"range": f"Y{i}", "values": [[(note + " / " if note else "") + f"HBL {mp[r[0].strip()]}(TGL 리포트 {tag})"]]})
                done[t] += 1
        if upd:
            ws.batch_update(upd, value_input_option="USER_ENTERED")
    return dict(done)

def _ecb(day):
    """(rate date, EUR/USD) from Frankfurter (ECB reference rate; the last business day for weekends/holidays)."""
    import requests
    r = requests.get(f"https://api.frankfurter.dev/v1/{day}?base=EUR&symbols=USD", timeout=10)
    r.raise_for_status()
    j = r.json()
    return j["date"], round(float(j["rates"]["USD"]), 4)

def plan_costs(sh, costs):
    """--cost HBL=<net EUR>@<issue date>[#szamla no] -> 수출비 (USD per container) for the rows of that HBL."""
    v = sh.worksheet("선적").get_all_values()
    out = []
    for spec in costs:
        mm = re.fullmatch(r"\s*([A-Z0-9]+)\s*=\s*([\d.,]+)\s*@\s*(\d{4}-\d{2}-\d{2})\s*(?:#\s*(\S+))?\s*", spec, re.I)
        if not mm:
            out.append({"error": f"형식 오류 '{spec}' (예: TGLHUS26110005=1800@2026-11-25#TH26/002476)"}); continue
        hbl, eur, day, no = mm.group(1).upper(), float(mm.group(2).replace(",", "")), mm.group(3), mm.group(4) or ""
        rows = [(i, r + [""] * SHIP_COLS) for i, r in enumerate(v[1:], start=2) if r and re.sub(r"-\d+$", "", r[0].strip()) == hbl]
        if not rows:
            out.append({"error": f"{hbl}: 선적 탭에 없음"}); continue
        rd, rate = _ecb(day)
        n = len(rows)
        per_eur = round(eur / n, 2)
        usd = round(per_eur * rate, 2)
        note = (f"수출비 TGL szamla {no + ' ' if no else ''}net EUR {eur:,.2f}" + (f" / {n} = EUR {per_eur:,.2f}" if n > 1 else "")
                + f" x ECB {rd} {rate} = USD {usd:,.2f} (VAT 27% 별도)")
        out.append({"hbl": hbl, "eur": eur, "n": n, "rate": rate, "rate_date": rd, "usd": usd, "note": note,
                    "rows": [(i, r[0].strip(), r[11].strip(), r[24].strip()) for i, r in rows]})
    return out

def apply_costs(sh, plans):
    ws, upd, n = sh.worksheet("선적"), [], 0
    for p in plans:
        for i, key, cur, note in p.get("rows", []):
            if cur:
                continue                    # an export cost already in the sheet is never overwritten
            upd += [{"range": f"L{i}", "values": [[_amt(p["usd"])]]},
                    {"range": f"Y{i}", "values": [[(note + " / " if note else "") + p["note"]]]}]
            n += 1
    if upd:
        ws.batch_update(upd, value_input_option="USER_ENTERED")
    return n

def szamla_pdfs(m, sh, days, png_dir):
    """Page images of the TGL szamla PDFs for HBLs whose 수출비 is still empty (scanned: Claude reads the net EUR)."""
    v = sh.worksheet("선적").get_all_values()
    empty = {re.sub(r"-\d+$", "", r[0].strip()) for r in v[1:] if r and r[0].strip() and not (r + [""] * 12)[11].strip()}
    out = {}
    for uid, d, frm, subj, names in MI.recent(m, days, "szamla"):
        for n in names:
            mh = re.match(r"SZAMLA_(TGLHUS\d+)", n, re.I)
            if mh and mh.group(1).upper() in empty and mh.group(1).upper() not in out:
                blob = next((b for fn, b in MI.attachments(m, uid) if fn == n), None)
                if blob:
                    out[mh.group(1).upper()] = _render_pdf(blob, png_dir, f"szamla_{mh.group(1)}", dpi=130)
    return out


# ── CLI ────────────────────────────────────────────────────────────────────
def _mark_done(m, kind, mail, write, replies=False):
    """With --write: routine mails of this kind up to the one just processed are marked read (user 2026-12-03)."""
    if not (write and mail):
        return
    hits = MI.unread_of_kind(m, kind, mail[0], replies)
    if hits:
        MI.mark_read(m, "inbox", [u for u, _ in hits])
        print(f"  -> 읽음 처리 {len(hits)}통: " + ", ".join(s for _, s in hits))


def run(kinds, write, days, opts=None):
    m, user = MI.connect()
    sh = _sheet()
    print(f"IMAP {user}, 시트 {SHEET}, {'쓰기' if write else '미리보기(쓰지 않음)'}")
    if "inout" in kinds:
        mail, fn, wb, _skip = _latest_with_xlsx(m, "inout", days)
        for s in _skip:
            print(f"\n  ! 엑셀 첨부 없는 메일 건너뜀: {s[3].strip()} ({s[2]}, {s[1][:22]})")
        if wb is None:
            print(f"\n[입출고] 엑셀이 첨부된 메일 없음 (기간 안)")
        if wb is not None:
            print(f"\n[입출고] {mail[3]} ({mail[2]}, {mail[1][:22]}) 첨부 {fn}")
            src = parse_inout(wb)
            cm = parse_cellmod(wb)
            pc = plan_cellmod(cm, sh)
            src["adj"] += pc["adj"]          # cell/module adjustments after the tab's last date -> 재고조정 tab
            p = plan_inout(src, sh)
            for it in src["filled_to"]:
                print(f"  ! 출고처 칸이 빈 출고: {it['scrap']} {it['date']} {it['kg']:,.0f}kg → 재고원장 '{', '.join(it['ledger'])}' 기준 {it['to']}로 봄")
            for it in src["blank_to"]:
                print(f"  ? 출고처 칸이 빈 출고(쓰지 않음): {it['scrap']} {it['date']} {it['kg']:,.0f}kg {it['doc']} 재고원장 {it['ledger']}")
            for it in p["new_in"]:
                print(f"  + 입고 {it['row']}" + ("  <- 임시 단가" if it["temp"] else "") + ("  <- 단가 없음(쓰지 않음)" if it["price"] is None else ""))
            for it in p["new_out"]:
                print(f"  + 출고 {it['row']}")
            for it in p["unknown_out"]:
                print(f"  ? 출고처 분류 불명(쓰지 않음): {it['scrap']} {it['date']} {it['to']} {it['kg']:.0f}kg {it['doc']}")
            try:
                pa = plan_adj(src, sh, (re.search(r"\((\d{6})\)", mail[3]) or [None, mail[1][:10]])[1])
            except gspread.exceptions.WorksheetNotFound:
                pa = {"new": [], "ws": None}
                print("  ! 재고조정 탭 없음: 원장 재고조정은 건너뜀")
            for it in pa["new"]:
                print(f"  + 재고조정 {it['row']}")
            for it in pa.get("handled", []):
                print(f"  = 재고조정 원장 {it['date']} {it['scrap']} {it['delta']:+,.0f}kg: 탭에 같은 날 {it['tab']} 있음(수동 조정으로 보고 쓰지 않음)")
            if write and pa["new"]:
                pa["ws"].append_rows([it["row"] for it in pa["new"]], value_input_option="USER_ENTERED")
                print(f"  -> 재고조정 {len(pa['new'])}행 추가함")
            for it in [x for x in src["incomplete"] if x["date"] >= "2026-10-01"]:
                print(f"  ! 원본 중량 비어 있음(쓰지 않음): {it['scrap']} {it['date']} {it['doc']}")
            for it in pc["new"]:
                print(f"  + 셀·모듈 {it['row']}" + ("  <- 출고처 불명(쓰지 않음)" if it["no_to"] else ""))
            ok_cm = [it["row"] for it in pc["new"] if not it["no_to"]]
            if write and ok_cm:
                pc["ws"].append_rows(ok_cm, value_input_option="USER_ENTERED")
                print(f"  -> 셀·모듈 {len(ok_cm)}행 추가함")
            if not (p["new_in"] or p["new_out"] or pc["new"]):
                print("  새 행 없음")
            _mark_done(m, "inout", mail, write)
            if write and (p["new_in"] or p["new_out"]):
                ok_in = [it["row"] for it in p["new_in"] if it["price"] is not None]
                if ok_in:
                    p["ws_in"].append_rows(ok_in, value_input_option="USER_ENTERED")
                if p["new_out"]:
                    p["ws_out"].append_rows([it["row"] for it in p["new_out"]], value_input_option="USER_ENTERED")
                print(f"  -> 입고 {len(ok_in)}행, 출고 {len(p['new_out'])}행 추가함")
    if "tolling" in kinds:
        mail, fn, wb, _skip = _latest_with_xlsx(m, "tolling", max(days, 60))
        for s in _skip:
            print(f"\n  ! 엑셀 첨부 없는 메일 건너뜀: {s[3].strip()} ({s[2]}, {s[1][:22]})")
        if wb is None:
            print(f"\n[생산] 엑셀이 첨부된 메일 없음 (기간 안)")
        if wb is not None:
            tag = (re.match(r"(\d{8})", fn or "") or [None, mail[1][:10]])[1]
            print(f"\n[생산] {mail[3].strip()} ({mail[1][:22]}) 첨부 {fn}")
            recs = parse_tolling(wb)
            for rc in recs:
                if "error" in rc:
                    continue
                # by-product / defect already use the daily rows; only the powder output is still taken from the
                # totals row, so only that one is worth a warning
                if rc["output"] and abs(rc["detail_output"] - rc["output"]) > 1:
                    print(f"  ! {rc['month']} {rc['scrap']}: 성일 파일 합계 생산 {rc['output']:,.0f} vs 상세 합 {rc['detail_output']:,.0f} (파일 안에서 불일치)")
            p = plan_tolling(recs, sh, tag)
            for ch in p["changes"]:
                if ch["action"] == "error":
                    print(f"  ! {ch['rec']['month']} {ch['rec']['scrap']}: {ch['rec']['error']}")
                elif ch["action"] == "protected":
                    print(f"  = 보호(수동 조정 행, 쓰지 않음) {ch['row'][:3]} 파일 {ch['row'][3:8]} / 시트 {ch['old'][3:8]}")
                else:
                    print(f"  {'~ 변경' if ch['action'] == 'update' else '+ 추가'} {ch['row'][:8]}" + (f"  (기존 {ch['old'][3:8]})" if ch["old"] else ""))
            if not [c for c in p["changes"] if c["action"] in ("update", "append")]:
                print("  바뀐 월 없음")
            if write:
                n = 0
                for ch in p["changes"]:
                    if ch["action"] == "update":
                        p["ws"].update(range_name=f"A{ch['row_index']}:I{ch['row_index']}", values=[ch["row"]], value_input_option="USER_ENTERED"); n += 1
                    elif ch["action"] == "append":
                        p["ws"].append_rows([ch["row"]], value_input_option="USER_ENTERED"); n += 1
                if n:
                    print(f"  -> 생산 {n}행 반영함")
            _mark_done(m, "tolling", mail, write, replies=True)   # 성일 replies in the same thread each time
    if "tgl" in kinds:
        mail, fn, wb, _skip = _latest_with_xlsx(m, "tgl", days)
        for s in _skip:
            print(f"\n  ! 엑셀 첨부 없는 메일 건너뜀: {s[3].strip()} ({s[2]}, {s[1][:22]})")
        if wb is None:
            print(f"\n[TGL 리포트] 엑셀이 첨부된 메일 없음 (기간 안)")
        if wb is not None:
            print(f"\n[TGL 리포트] {mail[3]} ({mail[1][:22]}) 첨부 {fn} — 보고만")
            lines = report_tgl(parse_tgl(wb), sh)
            print("\n".join("  " + x for x in lines) if lines else "  시트와 차이 없음")
            _mark_done(m, "tgl", mail, write)
    if "szamla" in kinds and "export" not in kinds:
        print("\n[TGL szamla] — 보고만 (PDF 금액은 직접 확인)")
        lines = report_szamla(m, sh, days)
        print("\n".join("  " + x for x in lines) if lines else "  최근 szamla 메일 없음")
    if "export" in kinds:
        # 'all --write' writes only in/out and production: new shipments carry guessed buyer / price and are written
        # only by an explicit 'export --write' after the Commercial Invoice check
        _ex_write = write and not (opts or {}).get("from_all")
        if write and not _ex_write:
            print("\n(수출 선적은 'all'에서 미리보기만. 쓰려면 'export --write')")
        run_export(m, sh, _ex_write, max(days, 45), opts or {})
    m.logout()


def run_export(m, sh, write, days, o):
    png = o.get("png")
    # 1) new shipments from the customs mails
    items = parse_export_mails(m, days)
    p = plan_export(items, sh, o)
    print(f"\n[수출 선적] 통관 메일 {len(items)}건(최근 {days}일)")
    if p["new"]:
        pk, df = p["pick"], p["dflt"]
        src = lambda k: "지정" if k in p["overridden"] else f"직전 선적 {df['from']}"
        print(f"  매입사 {pk['buyer'] or '—'} [{src('buyer')}], 단가 {pk['price'] if pk['price'] is not None else '—'} [{src('price')}], "
              f"계약 {pk['contract'] or '—'} [{src('contract')}], 배치 {pk['processor'] or '—'}/{pk['scrap'] or '—'} [{src('processor')}]")
        print("  ! 매입사, 단가는 Commercial Invoice(스캔 PDF)와 대조한 뒤 쓴다. 다르면 --buyer/--price/--contract/--scrap로 지정.")
    for it in p["new"]:
        print(f"  + 선적 {it['ship'][:9]}")
        print(f"    배치 {it['batch'][:7]} / 컨테이너 {it['cont'][:4]}")
        if png:
            for fn, blob in MI.attachments(m, it["uid"]):
                if fn in it["pdfs"]:
                    paths = _render_pdf(blob, png, it["invoice"])
                    print(f"    페이지 이미지 {len(paths)}장: {paths[0]} …")
    for it, why in p["skipped"]:
        print(f"  ? {it['invoice']} 건너뜀: {why}")
    if not p["new"]:
        print("  새 선적 없음")
    if write and p["new"]:
        if p["missing"]:
            print(f"  ! 값이 비어 쓰지 않음: {', '.join(p['missing'])} (옵션으로 지정)")
        else:
            for t, k in (("선적", "ship"), ("배치", "batch"), ("컨테이너", "cont")):
                sh.worksheet(t).append_rows([it[k] for it in p["new"]], value_input_option="USER_ENTERED")
            print(f"  -> 선적/배치/컨테이너 각 {len(p['new'])}행 추가함 (키 {', '.join(it['key'] for it in p['new'])})")
    # 2) TBD -> HBL from the latest TGL report
    mail, fn, wb, _skip = _latest_with_xlsx(m, "tgl", 30)
    if wb is not None:
        tag = (re.search(r"REPORT\s*(\d{4})", mail[3], re.I) or [None, mail[1][:16]])[1]
        tgl = parse_tgl(wb)
        swaps = plan_hbl_swap(tgl, sh)
        print(f"\n[HBL 키 교체] TGL 리포트 {tag}")
        for s in swaps:
            print(f"  ~ {s['invoice']}: {s['old']} → {s['new']}")
        if not swaps:
            print("  바꿀 TBD 없음")
        if write and swaps:
            print(f"  -> {apply_hbl_swap(sh, swaps, tag)} 행 키 교체함")
        for x in report_tgl(tgl, sh):
            if "키 교체" not in x:
                print("  " + x)
    # 3) export costs
    print("\n[수출비 szamla]")
    for x in report_szamla(m, sh, days):
        print("  " + x)
    if png:
        for hbl, paths in szamla_pdfs(m, sh, days, png).items():
            print(f"  {hbl} szamla 이미지: {paths[0]}  (net EUR, 발행일 읽고 --cost {hbl}=<EUR>@<YYYY-MM-DD>#<번호>)")
    plans = plan_costs(sh, o.get("cost") or [])
    for c in plans:
        if "error" in c:
            print(f"  ! {c['error']}"); continue
        for i, key, cur, _ in c["rows"]:
            print(f"  {'= 이미 입력' if cur else '+ 수출비'} {key}: {cur or c['usd']:}  ({c['note']})")
    if write and plans:
        n = apply_costs(sh, plans)
        if n:
            print(f"  -> 수출비 {n}행 입력함")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["all", "inout", "tolling", "tgl", "szamla", "export"])
    ap.add_argument("--write", action="store_true", help="입출고/생산/수출 선적을 시트에 반영 (tgl/szamla 단독은 항상 보고만)")
    ap.add_argument("--days", type=int, default=30)
    g = ap.add_argument_group("export")
    g.add_argument("--png", help="스캔 PDF(Commercial Invoice, szamla) 페이지 이미지를 저장할 폴더(스크래치패드)")
    g.add_argument("--buyer", help="새 선적 매입사(예: 'GSE (BM)'), 기본: 직전 선적")
    g.add_argument("--price", type=float, help="새 선적 단가 USD/kg, 기본: 직전 선적 배치 단가")
    g.add_argument("--contract", help="계약ID, 기본: 직전 선적")
    g.add_argument("--processor", help="배치 임가공사, 기본: 직전 선적")
    g.add_argument("--scrap", help="배치 스크랩유형(양극/젤리롤), 기본: 직전 선적")
    g.add_argument("--cost", action="append", help="수출비: HBL=<net EUR>@<szamla 발행일>[#번호], 여러 번 가능")
    a = ap.parse_args()
    opts = {k: getattr(a, k) for k in ("png", "buyer", "price", "contract", "processor", "scrap", "cost")}
    opts["from_all"] = a.kind == "all"
    # 'all' previews everything; export replaces the separate tgl/szamla reports (it prints them itself)
    kinds = ["inout", "tolling", "export"] if a.kind == "all" else [a.kind]
    run(kinds, a.write, a.days, opts)
