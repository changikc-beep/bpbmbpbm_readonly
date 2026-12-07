"""KHE Ecotech sales invoice ledger from the NAV invoice PDFs attached to Daou mail (read-only, in memory).

    py -V:3.12 tools\\invoice_ledger.py --since 2026-01-01 --out ledger.json      # parse every KHEE-YYYY-N PDF found
    py -V:3.12 tools\\invoice_ledger.py --load ledger.json --compare --bp data_2611.json --xlsx recon.xlsx

Invoices are linked into chains:  original -> "Módosított számla / Modified invoice: X" (the modifying invoice shows
the full corrected invoice, so the latest version replaces the earlier one)  and  "Érvénytelenített számla /
Annulled invoice: X" (annulment: the chain counts zero). Advance invoices ("Előleg", "Advance invoice No. N" deducted
in the final invoice) are separate chains of the same shipment. A shipment is found from "KHEEXP-YYYY-N" (commercial
invoice) and the B/L number in the text or file name.

  shipment total (= final amount)  = sum over its chains of the latest version's net total
  provisional value                = qty x unit price of the product line on the first full invoice of the shipment

--compare puts three sources side by side per shipment: invoices, the bp_calculator app (Drive config, read-only)
and optionally the user's BP 정산 자료 as captured in a monthly report data file (bpbm_rows).
"""
import argparse, json, os, re, sys
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import mail_ingest as MI

NUM = re.compile(r"^-?[\d,]+\.\d{2,4}$")
INV = re.compile(r"KHEE-(20\d\d)-(\d+)")
EXP = re.compile(r"KHEEXP-(20\d\d)-(\d+)")
BL = re.compile(r"\b(TGLHUS?\d{8}|FSKBUDS\d{8})\b")
SKIP_LINE = re.compile(r"^(VTSZ|Fordított adózás|Adómentes|exemption:|VAT exempt|Előleg / Prepayment|\((?!Advance)|Reverse|third country\))", re.I)
PRODUCTS = {"black powder": "BP", "black mass": "BM", "cathode foil": "CF", "jelly roll": "JR"}


def _f(s):
    return float(s.replace(",", ""))


def _bl(s):
    b = BL.search(s or "")
    return re.sub(r"^TGLHU(?=\d)", "TGLHUS", b.group(1)) if b else None


def _hu_to_bilingual(t):
    """Hungarian-only NAV layout -> the bilingual layout the parser reads: numbers '12 025,00' -> '12,025.00',
    labels that follow their value ('2026.11.13. / Teljesítés:') moved in front of it, header labels renamed."""
    out = []
    for ln in t:
        ln = re.sub(r"[    ]", " ", ln)        # NAV prints thousands with narrow spaces
        hu = lambda x: x.replace(" ", ",").rsplit(",", 1)[0] + "." + x.rsplit(",", 1)[1]   # '12 025,00' -> '12,025.00'
        if re.fullmatch(r"-?\d{1,3}(?: \d{3})*,\d{2,4}", ln):
            ln = hu(ln)
        m = re.fullmatch(r"(-?\d{1,3}(?: \d{3})*,\d{2}) ([A-Z]{3})", ln)
        if m:
            ln = hu(m.group(1)) + " " + m.group(2)
        out.append(ln)
    t, res, i = out, [], 0
    after = {"Teljesítés:": "Teljesítés /", "Keltezés:": "Keltezés /", "Pénznem:": "Pénznem /"}
    while i < len(t):
        ln = t[i]
        if i + 1 < len(t) and t[i + 1] in after:
            res += [after[t[i + 1]], ln]; i += 2; continue
        ln = (ln.replace("Sorszám:", "Sorszám / Invoice number:")
                .replace("Módosított számla:", "Módosított számla / Modified invoice:")
                .replace("Érvénytelenített számla:", "Érvénytelenített számla / Annulled invoice:")
                .replace("Vevő:", "Vevő / Customer:").replace("Számla összesítő:", "Számla összesítő / Invoice summary:"))
        if ln == "Számla nettó értéke":
            ln = "Net total"
        if ln == "áfával együtt":
            ln = "including VAT"
        res.append(ln); i += 1
    return res


def parse(text, fname=""):
    """One invoice PDF's text -> dict (None if the PDF has no text layer)."""
    t = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not t:
        return None
    if not any("Invoice number:" in ln for ln in t):
        t = _hu_to_bilingual(t)
    full = "\n".join(t)
    num = re.search(r"Invoice number:\s*(KHEE-20\d\d-\d+)", full)
    d = {"no": num.group(1) if num else (INV.search(fname).group(0) if INV.search(fname) else None)}
    head = t[0].upper()
    d["kind"] = ("annulment" if "ÉRVÉNYTELENÍTŐ" in head else "modifying" if "MÓDOSÍTÓ" in head
                 else "final" if "VÉGSZÁMLA" in head else "advance" if "ELŐLEG" in head else "invoice")
    if re.search(r"Előleg|Advance payment of \d+%", full) and d["kind"] == "invoice":
        d["kind"] = "advance"
    m = re.search(r"(?:Módosított számla / Modified invoice|Érvénytelenített számla / Annulled invoice):\s*(KHEE-20\d\d-\d+)", full)
    d["ref"] = m.group(1) if m else None
    m = re.search(r"Vevő / Customer:\s*(.+)", full); d["customer"] = m.group(1).strip() if m else None
    for key, label in (("fulfil", r"Teljesítés /\n(\d{4}\.\d{2}\.\d{2})"), ("issued", r"Keltezés /\n(\d{4}\.\d{2}\.\d{2})")):
        m = re.search(label, full); d[key] = m.group(1).replace(".", "-") if m else None
    m = re.search(r"Pénznem /\n([A-Z]{3})", full); d["ccy"] = m.group(1) if m else None
    m = re.search(r"Net total\n(-?[\d,]+\.\d{2}) ([A-Z]{3})", full); d["net"] = _f(m.group(1)) if m else None
    d["exp"] = sorted({f"KHEEXP-{a}-{b}" for a, b in EXP.findall(full + " " + fname)})
    d["bl"] = _bl(full) or _bl(fname)
    y = INV.search(d["no"] or fname).group(1) if INV.search(d["no"] or fname) else "2026"
    d["advance_refs"] = [f"KHEE-{y}-{n}" for n in re.findall(r"Advance invoice No\.?\s*(\d+)", full)]
    # item lines: [name lines] [qty, unit lines, unit price] VAT-code vat net gross  (first page block only)
    lines, items = t, []
    try:
        s = next(i for i, ln in enumerate(lines) if ln == "including VAT") + 1
        e = next(i for i in range(s, len(lines)) if lines[i].startswith("Számla összesítő"))
    except StopIteration:
        s = e = 0
    i, cur = s, []
    while i < e:
        ln = lines[i]
        if re.fullmatch(r"[A-Z]{3}|\d{1,2}%", ln) and i + 3 < e + 1 and all(NUM.match(lines[i + k]) for k in (1, 2, 3)):
            nums = [x for x in cur if NUM.match(x)]
            name = " ".join(x for x in cur if not NUM.match(x) and not re.match(r"^(Kilogramm|Kilogram|db|piece)", x, re.I))
            qty = _f(nums[0]) if len(nums) >= 2 else None
            price = _f(nums[-1]) if len(nums) >= 2 else None
            net = _f(lines[i + 2])
            mq = re.search(r"\s(\d{1,3}(?:,\d{3})+\.\d{2})$", name)       # 'Black Powder 19,980.00' (no price column)
            if qty is None and mq:
                qty, name = _f(mq.group(1)), name[:mq.start()].strip()
                price = round(abs(net) / qty, 4) if qty else None
                if net < 0:
                    qty = -qty
            items.append({"name": name, "qty": qty, "price": price, "net": net})
            i, cur = i + 4, []
            while i < e and SKIP_LINE.match(lines[i]):
                i += 1
            continue
        cur.append(ln); i += 1
    d["items"] = items
    d["product"] = next((PRODUCTS[k] for it in items for k in PRODUCTS if k in it["name"].lower()), None)
    m = re.search(r"Moisture deduction \(([\d.]+)%", full); d["moisture_pct"] = float(m.group(1)) if m else None
    return d


def scan(m, since):
    """[(folder, uid, date, filename)] of every KHEE invoice PDF attachment since a date (header data only)."""
    out = []
    for f in ("inbox", "sent"):
        m.select(MI.FOLDERS[f], readonly=True)
        uids = m.uid("search", None, f"(SINCE {since:%d-%b-%Y})")[1][0].split()
        for i in range(0, len(uids), 200):
            typ, rows = m.uid("fetch", b",".join(uids[i:i + 200]), "(INTERNALDATE BODYSTRUCTURE)")
            for r in rows:
                b = r if isinstance(r, bytes) else r[0]
                uid = re.search(rb"UID (\d+)", b)
                if not uid:
                    continue
                dt = re.search(rb'INTERNALDATE "([^"]+)"', b)
                for n in re.findall(rb'"(?:FILENAME|NAME)" "([^"]+)"', b, re.I):
                    n = MI._dec(n.decode(errors="replace"))
                    if INV.search(n) and n.lower().endswith(".pdf"):
                        out.append((f, uid.group(1).decode(), dt.group(1).decode() if dt else "", n))
    return out


def build(since):
    import pymupdf
    from datetime import date
    m, _ = MI.connect()
    found = scan(m, date.fromisoformat(since))
    # one file per invoice number: the file whose name starts with (or brackets) that number, newest mail first
    best = {}
    for f, uid, dt, n in sorted(found, key=lambda x: x[1], reverse=True):
        own = re.search(r"(?:^|\]\s*)(KHEE-20\d\d-\d+)", n)
        key = own.group(1) if own else INV.search(n).group(0)
        best.setdefault(key, (f, uid, n))
    ledger, notext = [], []
    for key, (f, uid, n) in sorted(best.items(), key=lambda kv: (kv[0][:9], int(kv[0][10:]))):
        m.select(MI.FOLDERS[f], readonly=True)
        blob = next((b for fn, b in MI.attachments(m, uid) if fn == n), None)
        if blob is None:
            continue
        doc = pymupdf.open(stream=blob, filetype="pdf")
        d = parse("\n".join(p.get_text() for p in doc[:1]), n)
        if d is None:
            notext.append({"no": key, "file": n, "mail": f"{f}:{uid}", "pages": len(doc)})
            continue
        if d.get("no") and d["no"] != key and not d.get("ref"):
            d["file_key"] = key
        d.update(file=n, mail=f"{f}:{uid}")
        ledger.append(d)
    m.logout()
    return {"since": since, "invoices": ledger, "no_text": notext}


def shipments(L):
    """Group invoices into shipments: {key: {...}} keyed by commercial invoice (KHEEXP) or B/L."""
    by = {d["no"]: d for d in L["invoices"] if d.get("no")}
    # chain roots: follow ref (modified/annulled) back to the original
    def root(no):
        seen = set()
        while no in by and by[no].get("ref") and no not in seen:
            seen.add(no); no = by[no]["ref"]
        return no
    chains = defaultdict(list)
    for d in by.values():
        chains[root(d["no"])].append(d)
    ships = {}
    for r, ds in chains.items():
        ds.sort(key=lambda d: int(d["no"][10:]))
        annulled = any(d["kind"] == "annulment" for d in ds)
        latest = [d for d in ds if d["kind"] != "annulment"][-1] if not annulled else None
        exp = sorted({e for d in ds for e in d["exp"]})
        bl = next((d["bl"] for d in ds if d["bl"]), None)
        key = exp[0] if exp else (bl or r)
        s = ships.setdefault(key, {"key": key, "exp": set(), "bl": None, "chains": [], "customer": None,
                                   "product": None, "fulfil": None})
        s["exp"].update(exp); s["bl"] = s["bl"] or bl
        s["customer"] = s["customer"] or ds[0]["customer"]; s["product"] = s["product"] or latest and latest["product"]
        s["chains"].append({"root": r, "versions": [d["no"] for d in ds], "annulled": annulled,
                            "kind": ds[0]["kind"], "net": latest["net"] if latest else 0.0,
                            "first": ds[0], "latest": latest})
    # advance chains referenced from a final invoice ("Advance invoice No. N") belong to that shipment
    adv_owner = {}
    for s in ships.values():
        for c in s["chains"]:
            for d in [c["latest"]] if c["latest"] else []:
                for a in d.get("advance_refs", []):
                    adv_owner[a] = s["key"]
    for a, owner in adv_owner.items():
        for k, s in list(ships.items()):
            if k != owner and any(c["root"] == a for c in s["chains"]) and not s["exp"]:
                ships[owner]["chains"] += s["chains"]; del ships[k]
    for s in ships.values():
        # one full invoice per commercial invoice: when a chain's original is missing from mail (e.g. a re-issue),
        # two chains of the same KHEEXP would both count, so only the newest one is kept
        newest = {}
        for c in s["chains"]:
            if c["kind"] == "advance" or c["annulled"] or not c["latest"]:
                continue
            k = tuple(sorted(c["latest"]["exp"])) or (c["root"],)
            if k not in newest or int(c["latest"]["no"][10:]) > int(newest[k]["latest"]["no"][10:]):
                newest[k] = c
        for c in s["chains"]:
            if c["kind"] != "advance" and not c["annulled"] and c["latest"]:
                k = tuple(sorted(c["latest"]["exp"])) or (c["root"],)
                if newest[k] is not c:
                    c["superseded_by"] = newest[k]["latest"]["no"]; c["net"] = 0.0
        # shipment value = lines of its full invoices without the advance deduction. A contract-level advance
        # invoice (Sungeel 271/272, EcoPro 308) is deducted piece by piece in each shipment's final invoice, so
        # advance chains are left out here and checked separately in advances().
        tot = 0.0
        for c in s["chains"]:
            if c["kind"] == "advance" or c["annulled"] or not c["latest"] or c.get("superseded_by"):
                continue
            its = c["latest"]["items"]
            if its:
                tot += sum(it["net"] for it in its if not it["name"].lower().startswith("advance payment"))
            elif c["latest"]["net"] is not None:
                tot += c["latest"]["net"]
        s["total"] = round(tot, 2)
        s["advance_only"] = all(c["kind"] == "advance" for c in s["chains"])
        full = [c for c in s["chains"] if c["kind"] != "advance" and not c["annulled"] and not c.get("superseded_by")]             or s["chains"]
        full = sorted(full, key=lambda c: int(c["first"]["no"][10:]))
        first = full[0]["first"]
        # provisional = product lines of the first version of every full invoice of the shipment
        prod = [it for c in full for it in c["first"]["items"] if it["qty"] and it["price"]]
        s["prov_qty"] = sum(it["qty"] for it in prod) or None
        s["prov_price"] = prod[0]["price"] if prod else None
        s["prov_value"] = round(sum(it["qty"] * it["price"] for it in prod), 2) if prod else None
        s["fulfil"] = first.get("fulfil")
        s["final_done"] = any(c["latest"] and (c["latest"]["kind"] in ("final", "modifying")
                              or "final settlement" in json.dumps(c["latest"]["items"]).lower()) for c in s["chains"])
        s["exp"] = sorted(s["exp"])
    return ships


def advances(L):
    """Advance invoices still in force and what the final invoices have deducted from them."""
    by = {d["no"]: d for d in L["invoices"] if d.get("no")}
    annulled = {d["ref"] for d in L["invoices"] if d["kind"] == "annulment" and d.get("ref")}
    modified = {d["ref"] for d in L["invoices"] if d["kind"] == "modifying" and d.get("ref")}
    out = {}
    for d in by.values():
        if d["kind"] == "advance" and d["no"] not in annulled:
            out[d["no"]] = {"no": d["no"], "customer": d["customer"], "fulfil": d["fulfil"], "amount": d["net"],
                            "deducted": 0.0, "by": []}
    for d in by.values():
        if d["no"] in modified or d["no"] in annulled:          # only the latest version of each invoice counts
            continue
        ded = sum(-it["net"] for it in d["items"] if it["name"].lower().startswith("advance payment"))
        if ded and d.get("advance_refs"):
            a = d["advance_refs"][0]
            x = out.setdefault(a, {"no": a, "customer": d["customer"], "fulfil": None, "amount": None,
                                   "deducted": 0.0, "by": []})
            x["deducted"] += ded; x["by"].append(f"{d['no']} {ded:,.2f}")
    return list(out.values())


def compare(ships, bp_rows=None):
    sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "tests"))
    from regression_live import load_live
    cfg = load_live()
    buyers = {b["id"]: b for b in cfg["buyers"]}
    app = []
    for s in cfg["shipments"]:
        b = buyers.get(s.get("buyer_id"), {})
        if b.get("product") not in ("BP", "BM"):
            continue
        app.append({"hbl": s.get("hbl"), "inv": s.get("invoice_no"), "buyer": b.get("name"), "product": b.get("product"),
                    "kg": s.get("weight_kg"), "invoice": s.get("invoice_usd"), "final": s.get("final_amount_usd"),
                    "adj": s.get("other_adj_usd") or 0,
                    "status": s.get("status"), "etd": s.get("etd"), "loading": s.get("loading_date")})
    bp = defaultdict(lambda: {"q": 0, "amt": 0.0, "fix": 0.0, "etd": None})
    for r in bp_rows or []:
        x = bp[r["inv"]]; x["q"] += r["q"]; x["amt"] += r["amt"]; x["fix"] += r["fix"]; x["etd"] = x["etd"] or r.get("etd")
    # compare per B/L: an HBL split into HBL / HBL-1 (sheet convention) shares one B/L and often one final invoice
    grp = {}
    for a in app:
        base = re.sub(r"-\d+$", "", a["hbl"] or "")
        g = grp.setdefault(base, {"hbl": base, "inv": [], "buyer": a["buyer"], "product": set(), "kg": 0, "invoice": 0.0,
                                  "final": 0.0, "final_n": 0, "n": 0, "status": set(), "etd": a["etd"], "loading": a["loading"]})
        g["inv"].append(a["inv"] or ""); g["product"].add(a["product"]); g["kg"] += a["kg"] or 0
        g["invoice"] += a["invoice"] or 0; g["final"] += a["final"] or 0; g["adj"] = g.get("adj", 0) + a["adj"]; g["final_n"] += bool(a["final"]); g["n"] += 1
        g["status"].add(a["status"]); g["etd"] = min(filter(None, [g["etd"], a["etd"]]), default=None)
    app = []
    for g in grp.values():
        g["inv"] = ", ".join(g["inv"]); g["product"] = "/".join(sorted(g["product"])); g["status"] = "/".join(sorted(g["status"]))
        g["final"] = g["final"] if g["final_n"] == g["n"] else (g["final"] or None)   # partly final -> shown as is
        app.append(g)
    # one KHEEXP number should belong to one HBL; a range written in the sheet ('11~15') can swallow a number that
    # another HBL lists on its own (IS ECO 'KHEEXP-2026-13'), so explicit numbers win and the overlap is reported
    explicit = defaultdict(set)
    for a in app:
        for part in re.split(r",", a["inv"]):
            if "~" not in part:
                for e in expand_exp(part if "KHEEXP" in part else a["inv"].split(",")[0].rsplit("-", 1)[0] + "-" + part.strip()):
                    explicit[e].add(a["hbl"])
    rows = []
    for a in app:
        exps = expand_exp(a["inv"])
        taken = {e for e in exps if explicit.get(e) and a["hbl"] not in explicit[e]}
        a["exp_conflict"] = sorted(taken, key=lambda e: int(e.rsplit("-", 1)[1]))
        exps -= taken
        ss = [s for s in ships.values() if (exps & set(s["exp"])) or (s["bl"] and s["bl"] == a["hbl"])]
        inv = {"kg": sum(s["prov_qty"] or 0 for s in ss) or None,
               "prov": round(sum(s["prov_value"] or 0 for s in ss), 2) if ss else None,
               "total": round(sum(s["total"] for s in ss), 2) if ss else None,
               "final_done": all(s["final_done"] for s in ss) if ss else None,
               "fulfil": min((s["fulfil"] for s in ss if s["fulfil"]), default=None),
               "invoices": ", ".join(v for s in ss for c in s["chains"] for v in c["versions"])}
        b = [bp[e] for e in exps if e in bp]
        bpv = {"kg": sum(x["q"] for x in b), "amt": round(sum(x["amt"] for x in b), 2),
               "fix": round(sum(x["fix"] for x in b), 2), "etd": b[0]["etd"]} if b else None
        rows.append({"app": a, "inv": inv, "bp": bpv})
    matched = {e for r in rows for e in (r["inv"]["invoices"] or "").split(", ")}
    orphans = [s for s in ships.values() if s["product"] in ("BP", "BM") and not s["advance_only"]
               and not any(v in matched for c in s["chains"] for v in c["versions"])]
    return rows, orphans


def expand_exp(s):
    """'KHEEXP-2026-1~4' / 'KHEEXP-2026-18~21, 23' / 'KHEEXP-2026-6, 7' -> {'KHEEXP-2026-1', ...}"""
    out, year = set(), None
    for part in re.split(r"[,/]", s or ""):
        m = re.search(r"KHEEXP-(20\d\d)-(\d+)(?:\s*~\s*(\d+))?", part)
        if m:
            year, a, b = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
        else:
            m = re.fullmatch(r"\s*(\d+)(?:\s*~\s*(\d+))?\s*", part)
            if not (m and year):
                continue
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        out |= {f"KHEEXP-{year}-{n}" for n in range(a, b + 1)}
    return out


def _flags(r):
    a, i, b = r["app"], r["inv"], r["bp"]
    f = [f"앱 Invoice No 범위가 다른 HBL의 번호 포함: {', '.join(a['exp_conflict'])}"] if a.get("exp_conflict") else []
    near = lambda x, y, tol=1.0: x is not None and y is not None and abs(x - y) <= tol
    if i["prov"] is None:
        f.append("인보이스 없음(메일)")
    else:
        if a["invoice"] and not near(a["invoice"], i["prov"]):
            f.append(f"앱 가정산 {a['invoice']:,.2f} ≠ 인보이스 {i['prov']:,.2f}")
        # the app's revenue is final + 기타조정 (e.g. a -200 tonbag cost the invoice already nets off)
        if a["final"] and not near(a["final"] + a.get("adj", 0), i["total"]):
            f.append(f"앱 확정액+기타조정 {a['final'] + a.get('adj', 0):,.2f} ≠ 인보이스 합계 {i['total']:,.2f}")
        if i["final_done"] and not a["final"]:
            f.append(f"확정 인보이스 있음({i['total']:,.2f})인데 앱 확정액 없음")
        if a["kg"] and i["kg"] and abs(a["kg"] - i["kg"]) > 1:
            f.append(f"중량 앱 {a['kg']:,.0f} ≠ 인보이스 {i['kg']:,.0f}")
    if b:
        if i["prov"] is not None and not near(b["amt"], i["prov"]):
            f.append(f"정산자료 가정산 {b['amt']:,.2f} ≠ 인보이스 {i['prov']:,.2f}")
        if b["etd"] and a["etd"] and b["etd"][:7] != a["etd"][:7]:
            f.append(f"ETD 월 정산자료 {b['etd'][:7]} ≠ 앱 {a['etd'][:7]}")
    return f


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2026-01-01"); ap.add_argument("--out"); ap.add_argument("--load")
    ap.add_argument("--compare", action="store_true"); ap.add_argument("--bp", help="monthly report data_*.json (bpbm_rows)")
    ap.add_argument("--xlsx")
    a = ap.parse_args()
    L = json.load(open(a.load, encoding="utf-8")) if a.load else build(a.since)
    if a.out:
        json.dump(L, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    kinds = defaultdict(int)
    for d in L["invoices"]:
        kinds[d["kind"]] += 1
    print(f"인보이스 {len(L['invoices'])}건 파싱 ({dict(kinds)}), 텍스트 없는 PDF {len(L['no_text'])}건")
    ships = shipments(L)
    print(f"선적/거래 묶음 {len(ships)}개 (BP/BM {sum(1 for s in ships.values() if s['product'] in ('BP', 'BM'))}개)")
    if not a.compare:
        return
    bp_rows = json.load(open(a.bp, encoding="utf-8"))["bpbm_rows"] if a.bp else None
    rows, orphans = compare(ships, bp_rows)
    bad = [(r, _flags(r)) for r in rows]
    for r, f in bad:
        tag = "OK " if not f else "!! "
        print(f"{tag}{r['app']['hbl']:18s} {r['app']['inv'] or '-':16s} {r['app']['buyer'] or '':8s} " + (" | ".join(f) if f else ""))
    print(f"\n앱 선적 {len(rows)}건 중 차이 있음 {sum(1 for _, f in bad if f)}건")
    if orphans:
        print(f"앱에 없는 BP/BM 인보이스 묶음 {len(orphans)}개: " + ", ".join(f"{s['key']}({s['customer'][:20] if s['customer'] else ''})" for s in orphans))
    custs = {s["customer"] for s in ships.values() if s["product"] in ("BP", "BM")}
    adv = [x for x in advances(L) if x["deducted"] or (x["customer"] in custs and x["amount"])]
    if adv:
        print("\n선수금(advance) 인보이스 잔액:")
        for x in adv:
            bal = (x["amount"] or 0) - x["deducted"]
            print(f"  {x['no']} {(x['customer'] or '')[:22]:22s} 발행 {x['amount'] or 0:>14,.2f}  차감 {x['deducted']:>14,.2f}"
                  f"  잔액 {bal:>12,.2f}  ({'; '.join(x['by']) or '차감 없음'})" + ("  ← 원 인보이스가 메일에 없음" if x["amount"] is None else ""))
    if L["no_text"]:
        print("\n텍스트 없는 PDF(스캔본, 금액 미확인): " + ", ".join(x["no"] for x in L["no_text"]))
    if a.xlsx:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "대사표"
        hdr = ["HBL", "Invoice No (앱)", "매입사", "제품", "앱 중량", "인보이스 중량", "앱 가정산", "인보이스 가정산",
               "정산자료 가정산", "앱 확정액", "인보이스 합계", "정산자료 확정", "확정 인보이스", "앱 상태", "앱 ETD",
               "정산자료 ETD", "인보이스 이행일", "관련 인보이스", "차이"]
        ws.append(hdr)
        for r, f in bad:
            A, I, B = r["app"], r["inv"], r["bp"] or {}
            ws.append([A["hbl"], A["inv"], A["buyer"], A["product"], A["kg"], I["kg"], A["invoice"], I["prov"], B.get("amt"),
                       A["final"], I["total"], B.get("fix"), {True: "있음", False: "없음"}.get(I["final_done"], "-"),
                       A["status"], A["etd"], B.get("etd"), I["fulfil"], I["invoices"], "\n".join(f)])
            if f:
                for c in ws[ws.max_row]:
                    c.fill = PatternFill("solid", fgColor="FFF4D6")
        for c in ws[1]:
            c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="E9EFF4")
        for col, w in zip("ABCDEFGHIJKLMNOPQRS", [18, 16, 9, 6, 10, 10, 12, 12, 12, 12, 12, 12, 8, 11, 11, 11, 11, 34, 60]):
            ws.column_dimensions[col].width = w
        for row in ws.iter_rows(min_row=2):
            for c in row[4:12]:
                c.number_format = "#,##0.00"
            row[-1].alignment = Alignment(wrap_text=True, vertical="top")
        ws.freeze_panes = "B2"
        ws2 = wb.create_sheet("인보이스 원장")
        ws2.append(["인보이스", "종류", "원 인보이스", "거래처", "제품", "이행일", "발행일", "통화", "순액", "KHEEXP", "B/L", "메일", "파일"])
        for d in L["invoices"]:
            ws2.append([d["no"], d["kind"], d["ref"], d["customer"], d["product"], d["fulfil"], d["issued"], d["ccy"], d["net"],
                        ", ".join(d["exp"]), d["bl"], d["mail"], d["file"]])
        for x in L["no_text"]:
            ws2.append([x["no"], "텍스트 없음", None, None, None, None, None, None, None, None, None, x["mail"], x["file"]])
        wb.save(a.xlsx)
        print("→", a.xlsx)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
