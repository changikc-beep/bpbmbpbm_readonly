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
def parse_inout(wb):
    """{'in': [...], 'out': [...], 'incomplete': [...]} from the logistics workbook (CF/JR only)."""
    res = {"in": [], "out": [], "incomplete": [], "adj": []}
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
        for r in rows:
            d, kg, to = _day(r[c_day]), _num(r[c_kg]), str(r[c_to] or "").strip()
            if d and kg and (any(str(x or "").strip() == "+" for x in r[:4])
                             or (c_prod is not None and str(r[c_prod] or "").strip() == "재고조정")):
                res["adj"].append({"scrap": scrap, "date": d, "delta": -kg, "src": f"{code} 출고"})  # ledger decrease
                continue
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
    c = {k: _col(hdr, k) for k in ("HBL", "CONTAINER", "INVOICE", "ETD", "ETA", "VESSEL / VOY", "LOADING")}
    out, last = [], {}
    for r in rows:
        inv = str(r[c["INVOICE"]] or "").strip()
        if not inv.startswith("KHEEXP"):
            continue
        hbl = str(r[c["HBL"]] or "").strip()
        if hbl and hbl != "None":       # a second container row of the same HBL leaves these cells empty
            last = {"hbl": hbl, "etd": _day(r[c["ETD"]]), "eta": _day(r[c["ETA"]]), "vessel": str(r[c["VESSEL / VOY"]] or "")}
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


# ── CLI ────────────────────────────────────────────────────────────────────
def run(kinds, write, days):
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
            p = plan_inout(src, sh)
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
            if not (p["new_in"] or p["new_out"]):
                print("  새 행 없음")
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
    if "szamla" in kinds:
        print("\n[TGL szamla] — 보고만 (PDF 금액은 직접 확인)")
        lines = report_szamla(m, sh, days)
        print("\n".join("  " + x for x in lines) if lines else "  최근 szamla 메일 없음")
    m.logout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["all", "inout", "tolling", "tgl", "szamla"])
    ap.add_argument("--write", action="store_true", help="입출고/생산을 시트에 반영 (TGL/szamla는 항상 보고만)")
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    run(["inout", "tolling", "tgl", "szamla"] if a.kind == "all" else [a.kind], a.write, a.days)
