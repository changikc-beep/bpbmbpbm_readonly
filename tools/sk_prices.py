"""SK monthly variable price mail ("[SKBM/OH] 양극폐기물 월별 변동단가 공유") -> metal indexes and scrap unit prices.

Since 2026-05 SK sends the tables in the HTML body (the image is only a header snapshot), so nothing has to be typed.

    py -V:3.12 tools\\sk_prices.py                 # latest mail: indexes, prices, formula check, prices.json diff
    py -V:3.12 tools\\sk_prices.py --write         # add the new month to prices.json (existing months are never changed)
    py -V:3.12 tools\\sk_prices.py --json out.json # full parsed table (all months) for the monthly report

prices.json keys: 양극/SKI = SKOH2 Cathode Foil, 양극/SKBM = SKBM Cathode Foil, 젤리롤/SKBM = SKBM Jelly Roll,
젤리롤/SKI = SKOH2 Jelly Roll.
Formula check (memory scrap-purchase-pricing): A x [Ni%·Ni + Co%·Co + Li%·5.323·Li2CO3](M-1) / [same](base month).
"""
import argparse, email, json, os, re, sys
from html.parser import HTMLParser

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import mail_ingest as MI

PRICES_FILE = os.path.join(_HERE, "prices.json")
KEYS = {("SKOH2", "Cathode Foil"): "양극/SKI", ("SKBM", "Cathode Foil"): "양극/SKBM", ("SKBM", "Jelly Roll"): "젤리롤/SKBM",
        ("SKOH2", "Jelly Roll"): "젤리롤/SKI"}   # SKI jelly roll arrives too (2026-09-03, 2026-12-04)
LI_FACTOR = 5.323                     # Li -> Li2CO3


class _Tables(HTMLParser):
    """Every <table> as a list of rows of cell texts (nested tables are flattened into their own entries)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack and self._stack[-1]:
            self._stack[-1][-1].append("")

    def handle_endtag(self, tag):
        if tag == "table" and self._stack:
            t = [r for r in self._stack.pop() if any(c.strip() for c in r)]
            if t:
                self.tables.append(t)

    def handle_data(self, data):
        if self._stack and self._stack[-1] and self._stack[-1][-1]:
            self._stack[-1][-1][-1] += data


def _clean(s):
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _month(s):
    """"'26.11" / "’26.11" -> "2026-11"."""
    m = re.search(r"(\d{2})\.(\d{2})", s)
    return f"20{m.group(1)}-{m.group(2)}" if m else None


def _money(s):
    s = s.replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def parse(html):
    """{'index': {month: {Ni, Co, Li}}, 'prices': {month: {(plant, item): price}}, 'items': {(plant, item): {...}}}"""
    p = _Tables(); p.feed(html)
    out = {"index": {}, "prices": {}, "items": {}}
    # The metal table and the price table come in one HTML table, so rows are scanned in order: a row with month
    # headers sets the months of the current section. The body also quotes SK's earlier mails (older, sometimes
    # revised tables) below the current one, so the first value seen for a month wins.
    for t in p.tables:
        mode, months, plant = None, [], None
        for r in ([_clean(c) for c in r] for r in t):
            line = " ".join(r)
            mcount = sum(1 for c in r if _month(c))
            if line.startswith("Metal Price") or (r and r[0] == "Metal"):
                mode = "metal"
            if "Scrap Item" in line:
                mode = "price"
            if mcount >= 3 and not any(c.startswith("$") for c in r):
                months = [_month(c) for c in r if _month(c)]
                continue
            metal = next((k for k in ("Ni", "Co", "Li") if r and r[0].startswith(k)), None)   # 'Li2CO3' -> Li
            if mode == "metal" and metal:
                vals = [v for v in (_money(c) for c in r[3:]) if v is not None]
                # SK leaves the current month's index column empty (prices use M-1), so align from the left
                for mth, v in zip(months, vals):
                    out["index"].setdefault(mth, {}).setdefault(metal, v)
            elif mode == "price" and any(c.startswith("$") for c in r):
                if r[0] in ("SKBM", "SKOH", "SKOH2"):
                    plant, r = r[0], r[1:]
                cells = [c for c in r if c]
                # cells: company, item, Ni%, Co%, Li%, base month, base price, monthly prices...
                pct = [float(c.rstrip("%")) / 100 for c in cells[2:5]]
                nums = [_money(c) for c in cells[6:]]
                base_p, monthly = nums[0], [v for v in nums[1:] if v is not None]
                out["items"].setdefault((plant, cells[1]), {"pct": pct, "base_month": _month(cells[5]), "base_price": base_p})
                for mth, v in zip(months[-len(monthly):], monthly):
                    out["prices"].setdefault(mth, {}).setdefault((plant, cells[1]), v)
    return out


def formula(item, index, month):
    """SK formula price for `month` (uses the M-1 index) — None when an index is missing."""
    y, m = map(int, month.split("-"))
    prev = f"{y if m > 1 else y - 1}-{(m - 1) or 12:02d}"
    ni, co, li = item["pct"]
    val = lambda k: ni * index[k]["Ni"] + co * index[k]["Co"] + li * LI_FACTOR * index[k]["Li"]
    try:
        return item["base_price"] * val(prev) / val(item["base_month"])
    except KeyError:
        return None


def latest(m, days=120):
    """(mail id, date, subject, parsed) of the newest original SK price mail."""
    rows = MI._find(m, ["변동단가"], days, ["inbox"], keys=("SUBJECT",))
    for mid, dt, frm, to, subj, names in rows:                  # newest first
        if re.match(r"\s*(re|fw|fwd)\s*:", subj, re.I):
            continue
        m.select("INBOX", readonly=True)
        raw = m.uid("fetch", mid.split(":")[1], "(BODY.PEEK[])")[1][0][1]
        msg = email.message_from_bytes(raw)
        html = next((MI._part_text(p) for p in msg.walk() if p.get_content_type() == "text/html"), "")
        data = parse(html)
        if data["prices"]:
            return mid, dt, subj, data
    return None, None, None, None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true"); ap.add_argument("--json"); ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()
    m, _ = MI.connect()
    mid, dt, subj, d = latest(m, a.days)
    if a.write and mid:                    # the user need not open SK's routine price mail (2026-12-03)
        hits = MI.unread_of_kind(m, "skprice", mid.split(":")[1])
        if hits:
            MI.mark_read(m, "inbox", [u for u, _ in hits])
            print(f"  -> 읽음 처리 {len(hits)}통")
    m.logout()
    if not d:
        sys.exit(f"최근 {a.days}일 SK 변동단가 메일 없음 (또는 본문 표 없음)")
    month = max(d["prices"])
    print(f"{mid} | {MI._fmt_dt(dt)} | {subj.strip()} → 최신 단가월 {month}")
    lm = max(k for k in d["index"] if k < month) if any(k < month for k in d["index"]) else None
    if lm:
        ix = d["index"][lm]
        print(f"  지수({lm}, M-1): Ni {ix.get('Ni')} / Co mid {ix.get('Co')} / Li2CO3 {ix.get('Li')} $/kg")
    store = json.load(open(PRICES_FILE, encoding="utf-8"))
    new = {}
    for (plant, item), key in KEYS.items():
        sk = d["prices"][month].get((plant, item))
        f = formula(d["items"][(plant, item)], d["index"], month)
        have = store.get(month, {}).get(key)
        note = f"산식 {f:.4f}" if f is not None else "산식 지수 없음"
        if f is not None and abs(round(f, 2) - sk) >= 0.005:
            note += " ← SK 표와 다름"
        if have is not None and abs(have - sk) >= 0.005:
            note += f" | prices.json {have} (SK 표와 다름, 기존 값 유지)"
        print(f"  {key:12s} SK {plant} {item}: {sk:.2f}  ({note})")
        if have is None:
            new[key] = sk
    if a.json:
        ser = {"index": d["index"], "items": {f"{p}|{i}": v for (p, i), v in d["items"].items()},
               "prices": {mth: {f"{p}|{i}": v for (p, i), v in row.items()} for mth, row in d["prices"].items()}}
        json.dump(ser, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"  전체 표 → {a.json}")
    if not new:
        print(f"  prices.json에 {month} 값이 이미 있음 — 쓰지 않음")
    elif a.write:
        store.setdefault(month, {}).update(new)
        txt = json.dumps(store, ensure_ascii=False, indent=1)
        open(PRICES_FILE, "w", encoding="utf-8").write(txt + "\n")
        print(f"  prices.json에 {month} 추가: {new}")
    else:
        print(f"  (미리보기) --write 시 prices.json에 {month} 추가: {new}")


if __name__ == "__main__":
    main()
