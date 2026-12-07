"""Daou Office mail -> attachments, read over IMAP (read-only). Step 1: connection test and mail listing.

Credentials live in Windows Credential Manager (generic credential "daou-imap"); store them once with
    cmdkey /generic:daou-imap /user:<your mail address> /pass
(cmdkey asks for the password; it is never written to a file or shown to anyone.)

Usage (Python 3.12):
    py -V:3.12 tools\\mail_ingest.py test [--days 30]        # log in, list recent mails we care about
    py -V:3.12 tools\\mail_ingest.py peek <kind> [--days 30] # latest mail of a kind: attachment sheets + first rows
kinds: inout (입출고), tolling (성일 톨링 처리 내역), tgl (TGL KHE REPORT), szamla (TGL SURRENDER BL + INSURANCE)
    py -V:3.12 tools\\mail_ingest.py find NMP [성일] [--days 90] [--folder inbox|sent|all]
        # subject/from/to contain every word; --body also searches bodies (server BODY search; TEXT is unsupported)
    py -V:3.12 tools\\mail_ingest.py read inbox:12251 [--thread] [--attach] [--png <dir>] [--full]
        # headers + body (quoted history cut), attachments listed; --attach reads xlsx/docx/pdf/txt in memory

Safety: the mailbox is opened with EXAMINE (read-only) and bodies are fetched with BODY.PEEK, so nothing is
marked read, moved or deleted. Attachments are parsed in memory and never saved to disk (the document security
program on this PC encrypts .xlsx files written under the user folders).
"""
import argparse, ctypes, ctypes.wintypes as wt, email, imaplib, io, re, sys
from datetime import date, timedelta
from email.header import decode_header, make_header

HOST, PORT, CRED_TARGET = "imap.daouoffice.com", 993, "daou-imap"

# subject patterns per kind (matched on the decoded subject, case-insensitive)
KINDS = {
    "inout":   re.compile(r"입출고"),
    "tolling": re.compile(r"톨링\s*처리\s*내역"),
    "tgl":     re.compile(r"KHE\s*REPORT", re.I),
    "szamla":  re.compile(r"SURRENDER\s*BL", re.I),
    "export":  re.compile(r"export", re.I),
    "skprice": re.compile(r"양극폐기물 월별 변동단가"),
}


def read_credential(target=CRED_TARGET):
    """(user, password) of a generic Windows credential, via advapi32 CredReadW (no extra packages)."""
    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR), ("Comment", wt.LPWSTR),
                    ("LastWritten", wt.FILETIME), ("CredentialBlobSize", wt.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)), ("Persist", wt.DWORD),
                    ("AttributeCount", wt.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR)]
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    adv.CredFree.argtypes = [ctypes.c_void_p]
    p = ctypes.POINTER(CREDENTIAL)()
    if not adv.CredReadW(target, 1, 0, ctypes.byref(p)):     # 1 = CRED_TYPE_GENERIC
        sys.exit(f"자격 증명 '{target}' 없음. 먼저 실행: cmdkey /generic:{target} /user:<메일 주소> /pass")
    try:
        c = p.contents
        blob = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        return c.UserName, blob.decode("utf-16-le")          # cmdkey stores the password as UTF-16
    finally:
        adv.CredFree(p)


def connect():
    user, pw = read_credential()
    m = imaplib.IMAP4_SSL(HOST, PORT)
    try:
        m.login(user, pw)
    except imaplib.IMAP4.error as e:
        sys.exit(f"로그인 실패 ({user}): {e}\n"
                 "- 아이디는 전체 메일 주소인지, 비밀번호가 웹메일과 같은지 확인\n"
                 "- 계속 실패하면 다우오피스 관리자에게 이 계정의 IMAP 사용 허용 여부 확인")
    return m, user


def _dec(v):
    """Decoded header. Korean senders often label cp949 text as euc-kr, which strict decoding rejects."""
    if not v:
        return ""
    try:
        return str(make_header(decode_header(v)))
    except (UnicodeDecodeError, LookupError):
        out = []
        for part, cs in decode_header(v):
            if isinstance(part, str):
                out.append(part); continue
            cs = (cs or "utf-8").lower()
            cs = "cp949" if cs in ("euc-kr", "ks_c_5601-1987", "euc_kr") else cs
            try:
                out.append(part.decode(cs, "replace"))
            except LookupError:
                out.append(part.decode("utf-8", "replace"))
        return "".join(out)


# one plain word per kind for the server-side SUBJECT search (fast); KINDS regexes then filter the hits exactly
SEARCH_WORD = {"inout": "입출고", "tolling": "톨링", "tgl": "REPORT", "szamla": "SURRENDER", "export": "export",
               "skprice": "변동단가"}


def recent(m, days, kind=None):
    """[(uid, date, from, subject, attachment names)] for INBOX mails of the last `days`, newest first.
    With `kind`, the IMAP server searches the subject first, so only a handful of headers are fetched
    (fetching all ~1,000 headers of 60 days takes over a minute on this server; the search takes 0.1 s)."""
    m.select("INBOX", readonly=True)                           # EXAMINE: read-only
    since = (date.today() - timedelta(days=days)).strftime("%d-%b-%Y")
    if kind:
        m.literal = SEARCH_WORD[kind].encode("utf-8")
        typ, data = m.uid("search", "CHARSET", "UTF-8", "SINCE", since, "SUBJECT")
    else:
        typ, data = m.uid("search", None, f"(SINCE {since})")
    uids = data[0].split()
    out = []
    for i in range(0, len(uids), 50):
        chunk = b",".join(uids[i:i + 50])
        typ, rows = m.uid("fetch", chunk, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)] BODYSTRUCTURE)")
        # each mail arrives as (prefix, header literal) followed by a bytes item that holds the BODYSTRUCTURE
        # (it comes after the literal), so the trailing item is joined to its mail before reading attachment names
        msgs = []
        for r in rows:
            if isinstance(r, tuple):
                msgs.append([r[0], r[1]])
            elif isinstance(r, bytes) and msgs:
                msgs[-1][0] += r
        for meta, hdr in msgs:
            uid = re.search(rb"UID (\d+)", meta).group(1).decode()
            h = email.message_from_bytes(hdr)
            names = [_dec(n.decode(errors="replace")) for n in re.findall(rb'"(?:FILENAME|NAME)" "([^"]+)"', meta, re.I)]
            out.append((uid, h.get("Date", ""), _dec(h.get("From")), _dec(h.get("Subject")), sorted(set(names))))
    out.sort(key=lambda x: int(x[0]), reverse=True)
    if kind:
        out = [r for r in out if KINDS[kind].search(r[3])]
    return out


def attachments(m, uid):
    """[(filename, bytes)] of one mail, fetched with BODY.PEEK (not marked read)."""
    typ, rows = m.uid("fetch", uid, "(BODY.PEEK[])")
    msg = email.message_from_bytes(rows[0][1])
    out = []
    for part in msg.walk():
        fn = part.get_filename()
        # skip inline pictures (signatures, pasted photos): only real document attachments
        if fn and part.get_content_maintype() != "image":
            out.append((_dec(fn), part.get_payload(decode=True) or b""))
    return out


# ── find / read: any mail for Claude, without copy-paste or .eml export ──────────────────────────────
FOLDERS = {"inbox": "INBOX", "sent": "Sent"}
_QUOTE = re.compile(r"^\s*(-{2,}\s*(Original Message|원본 메시지|전달된 메시지|Forwarded message)"
                    r"|(From|보낸 사람|보낸사람|Von|Feladó)\s*:|On .{6,80} wrote:|.{6,80}님이 작성:)", re.I)


_TOTAL = {}


def _search(m, folder, key, word, since):
    """UIDs matching one key. This Daou server answers a search with NO hit (and unsupported keys such as TEXT)
    by returning EVERY mail of the period, so a result as large as the whole period is read as 'no match'."""
    m.select(FOLDERS[folder], readonly=True)
    if (folder, since) not in _TOTAL:
        typ, data = m.uid("search", None, f"(SINCE {since})")
        _TOTAL[folder, since] = len(data[0].split())
    m.literal = word.encode("utf-8")
    typ, data = m.uid("search", "CHARSET", "UTF-8", "SINCE", since, key)
    uids = data[0].split() if typ == "OK" else []
    return [] if len(uids) >= _TOTAL[folder, since] else uids


def _headers(m, folder, uids):
    """[(id, datetime, from, to, subject, attachment names)] — id is 'folder:uid'."""
    from email.utils import parsedate_to_datetime
    m.select(FOLDERS[folder], readonly=True)
    out = []
    for i in range(0, len(uids), 50):
        typ, rows = m.uid("fetch", b",".join(uids[i:i + 50]),
                          "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)] BODYSTRUCTURE)")
        msgs = []
        for r in rows:
            if isinstance(r, tuple):
                msgs.append([r[0], r[1]])
            elif isinstance(r, bytes) and msgs:
                msgs[-1][0] += r
        for meta, hdr in msgs:
            uid = re.search(rb"UID (\d+)", meta).group(1).decode()
            h = email.message_from_bytes(hdr)
            try:
                dt = parsedate_to_datetime(h.get("Date"))
            except Exception:
                dt = None
            names = [_dec(n.decode(errors="replace")) for n in re.findall(rb'"(?:FILENAME|NAME)" "([^"]+)"', meta, re.I)]
            out.append((f"{folder}:{uid}", dt, _dec(h.get("From")), _dec(h.get("To")), _dec(h.get("Subject")),
                        sorted(set(n for n in names if not re.search(r"\.(png|jpe?g|gif|bmp)$", n, re.I)))))
    return out


def _find(m, words, days, folders, keys=("SUBJECT", "FROM", "TO")):
    """Mails whose subject/from/to contain every word (server matches one key per query; results are intersected)."""
    since = (date.today() - timedelta(days=days)).strftime("%d-%b-%Y")
    rows = []
    for f in folders:
        hit = None
        for w in words:
            ids = set()
            for k in keys:
                ids |= set(_search(m, f, k, w, since))
            hit = ids if hit is None else hit & ids
        if hit:
            rows += _headers(m, f, sorted(hit, key=int))
    rows.sort(key=lambda r: (r[1] is not None, r[1] and r[1].timestamp()), reverse=True)
    return rows


def _fmt_dt(dt):
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "?"


def cmd_find(args):
    m, _ = connect()
    folders = list(FOLDERS) if args.folder == "all" else [args.folder]
    keys = ("SUBJECT", "FROM", "TO") + (("BODY",) if args.body else ())
    rows = _find(m, args.words, args.days, folders, keys)
    print(f"'{' '.join(args.words)}' ({'제목/보낸 사람/받는 사람' + ('/본문' if args.body else '')}, "
          f"최근 {args.days}일, {args.folder}) {len(rows)}통")
    for mid, dt, frm, to, subj, names in rows[:args.limit]:
        who = f"to {to[:38]}" if mid.startswith("sent") else frm[:42]
        print(f"  {mid:12s} | {_fmt_dt(dt)} | {who} | {subj[:70]} | 첨부 {', '.join(names) or '-'}")
    if len(rows) > args.limit:
        print(f"  ... {len(rows) - args.limit}통 더 (--limit)")
    m.logout()


class _HTMLText(__import__("html.parser").parser.HTMLParser):
    """Plain text from an HTML mail body (stdlib only): keeps line breaks, drops style/script."""
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)

    def text(self):
        t = re.sub(r"[ \t\xa0]+", " ", "".join(self.out))
        return re.sub(r"\n\s*\n+", "\n\n", t).strip()


def _part_text(part):
    raw = part.get_payload(decode=True) or b""
    for cs in (part.get_content_charset(), "utf-8", "euc-kr", "cp949", "latin-1"):
        if not cs:
            continue
        try:
            return raw.decode(cs)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", "replace")


def _body(msg):
    plain = html = None
    for part in msg.walk():
        if part.get_filename() or part.get_content_maintype() == "multipart":
            continue
        ct = part.get_content_type()
        if ct == "text/plain" and plain is None:
            plain = _part_text(part)
        elif ct == "text/html" and html is None:
            html = _part_text(part)
    if html is not None:            # Daou mails are HTML-first; the plain part is often a stub
        p = _HTMLText(); p.feed(html); return p.text()
    return (plain or "").strip()


def _cut_quote(text):
    """Text above the first quoted-history marker (previous mails in the thread). A marker with almost nothing
    above it ("공유드립니다", an empty forward) is skipped, so a forward keeps the forwarded mail up to the next one."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if _QUOTE.match(ln) and len(re.sub(r"\s", "", "\n".join(lines[:i]))) >= 40:
            return "\n".join(lines[:i]).rstrip(), len(lines) - i
    return text, 0


def _attachment_text(fn, blob, max_chars, png_dir=None):
    """Readable text of a document attachment, parsed in memory only."""
    low = fn.lower()
    try:
        if low.endswith((".xlsx", ".xlsm")):
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
            out = []
            for ws in wb.worksheets:
                out.append(f"[시트 '{ws.title}' {ws.max_row}x{ws.max_column}]")
                for row in ws.iter_rows(max_row=40, values_only=True):
                    vals = ["" if v is None else str(v)[:18] for v in row[:16]]
                    if any(vals):
                        out.append(" | ".join(vals).rstrip(" |"))
            return "\n".join(out)[:max_chars]
        if low.endswith(".docx"):
            import zipfile
            xml = zipfile.ZipFile(io.BytesIO(blob)).read("word/document.xml").decode("utf-8")
            paras = [re.sub(r"<[^>]+>", "", p) for p in re.split(r"</w:p>", xml)]
            return "\n".join(p for p in paras if p.strip())[:max_chars]
        if low.endswith(".pdf"):
            import pymupdf
            doc = pymupdf.open(stream=blob, filetype="pdf")
            text = "\n".join(pg.get_text() for pg in doc).strip()
            note = ""
            if png_dir:                        # scanned PDFs have no text layer: render pages for image reading
                import os
                os.makedirs(png_dir, exist_ok=True)
                stem = re.sub(r"[^\w.-]+", "_", fn.rsplit(".", 1)[0])[:40]
                for i, pg in enumerate(doc):
                    if i >= 10:
                        break
                    pg.get_pixmap(dpi=110).save(os.path.join(png_dir, f"{stem}_p{i + 1}.png"))
                note = f"\n(페이지 이미지 {min(len(doc), 10)}장 → {png_dir})"
            if not text:
                return f"(PDF {len(doc)}쪽, 텍스트 레이어 없음: 스캔본. --png <폴더>로 이미지 저장 후 읽기){note}"
            return text[:max_chars] + note
        if low.endswith((".txt", ".csv")):
            return blob.decode("utf-8", "replace")[:max_chars]
    except Exception as e:
        return f"(읽기 실패: {e})"
    return None


def cmd_read(args):
    m, _ = connect()
    ids = list(args.ids)
    if args.thread:                         # every mail (inbox + sent) whose subject carries the same core subject
        folder, uid = args.ids[0].split(":")
        subj = _headers(m, folder, [uid.encode()])[0][4]
        core = re.sub(r"^\s*((re|fw|fwd|aw|wg|답장|전달)\s*:\s*|\[[^\]]{1,20}\]\s*)+", "", subj, flags=re.I).strip()
        rows = _find(m, [core[:60]], args.days, list(FOLDERS), keys=("SUBJECT",))
        ids = [r[0] for r in sorted(rows, key=lambda r: r[1].timestamp() if r[1] else 0)]
        print(f"스레드 '{core}' {len(ids)}통 (오래된 순, 인용 부분은 잘라 냄)\n")
    for mid in ids:
        folder, uid = mid.split(":")
        m.select(FOLDERS[folder], readonly=True)
        typ, rows = m.uid("fetch", uid, "(BODY.PEEK[])")
        if not rows or not isinstance(rows[0], tuple):
            print(f"== {mid}: 없음\n"); continue
        msg = email.message_from_bytes(rows[0][1])
        print(f"== {mid}\n날짜: {msg.get('Date', '')}\n보낸 사람: {_dec(msg.get('From'))}\n받는 사람: {_dec(msg.get('To'))}")
        if msg.get("Cc"):
            print(f"참조: {_dec(msg.get('Cc'))}")
        print(f"제목: {_dec(msg.get('Subject'))}\n")
        body = _body(msg)
        if not args.full or args.thread:
            body, cut = _cut_quote(body)
            if cut:
                body += f"\n\n(이전 메일 인용 {cut}줄 생략, 전체는 --full)"
        print(body[:args.max] + ("\n...(본문 잘림, --max)" if len(body) > args.max else ""))
        atts = attachments(m, uid)
        for fn, blob in atts:
            print(f"\n-- 첨부 {fn} ({len(blob):,} bytes)")
            if args.attach:
                t = _attachment_text(fn, blob, args.max, args.png)
                if t is not None:
                    print(t)
        print()
    m.logout()


def mark_read(m, folder, uids):
    """Set the \\Seen flag (the only write this module does): routine data mails the scripts already took into
    the sheet need not be opened by the user. Undo in webmail with '안읽음'."""
    uids = [str(u) for u in uids]
    if not uids:
        return 0
    m.select(FOLDERS[folder])                                   # read-write for this one STORE
    m.uid("store", ",".join(uids), "+FLAGS", "(\\Seen)")
    m.select(FOLDERS[folder], readonly=True)
    return len(uids)


def unread_of_kind(m, kind, upto_uid, replies=False):
    """Unread INBOX mails of a routine kind up to (and including) the mail a script just processed."""
    m.select("INBOX", readonly=True)
    uids = m.uid("search", None, "UNSEEN")[1][0].split()
    rows = _headers(m, "inbox", uids) if uids else []
    out = []
    for mid, dt, frm, to, subj, names in rows:
        uid = int(mid.split(":")[1])
        if uid > int(upto_uid) or not KINDS[kind].search(subj):
            continue
        if not replies and re.match(r"\s*(re|fw|fwd)\s*:", subj, re.I):
            continue
        out.append((uid, subj.strip()))
    return out


def cmd_test(args):
    m, user = connect()
    print(f"로그인 성공: {user} @ {HOST}")
    rows = recent(m, args.days)
    print(f"최근 {args.days}일 INBOX {len(rows)}통, 그중 처리 대상:")
    for uid, d, frm, subj, names in rows:
        kind = next((k for k, rx in KINDS.items() if rx.search(subj)), None)
        if kind:
            print(f"  [{kind:7s}] uid {uid} | {d[:22]} | {frm[:40]} | {subj[:60]} | 첨부 {', '.join(names) or '-'}")
    m.logout()


def cmd_peek(args):
    import openpyxl
    m, _ = connect()
    rx = KINDS[args.kind]
    # newest original mail of the kind (replies/forwards skipped: they repeat or drop the attachment)
    hit = next((r for r in recent(m, args.days, args.kind) if rx.search(r[3]) and not re.match(r"\s*(re|fw|fwd)\s*:", r[3], re.I)), None)
    if not hit:
        sys.exit(f"최근 {args.days}일 '{args.kind}' 메일 없음")
    uid, d, frm, subj, _ = hit
    print(f"uid {uid} | {d} | {frm} | {subj}")
    for fn, blob in attachments(m, uid):
        print(f"- 첨부 {fn} ({len(blob):,} bytes)")
        if fn.lower().endswith((".xlsx", ".xlsm")):
            wb = openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True)   # in memory only
            for ws in wb.worksheets:
                print(f"  시트 '{ws.title}' ({ws.max_row} x {ws.max_column})")
                for row in ws.iter_rows(min_row=1, max_row=args.rows, values_only=True):
                    vals = ["" if v is None else str(v)[:14] for v in row[:14]]
                    if any(vals):
                        print("    " + " | ".join(vals))
    m.logout()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    t = sp.add_parser("test"); t.add_argument("--days", type=int, default=30)
    p = sp.add_parser("peek"); p.add_argument("kind", choices=list(KINDS)); p.add_argument("--days", type=int, default=30)
    p.add_argument("--rows", type=int, default=8)
    f = sp.add_parser("find"); f.add_argument("words", nargs="+")
    f.add_argument("--days", type=int, default=90); f.add_argument("--folder", choices=["inbox", "sent", "all"], default="all")
    f.add_argument("--limit", type=int, default=30)
    f.add_argument("--body", action="store_true", help="본문까지 검색(서버 BODY 검색, 결과가 많아질 수 있음)")
    r = sp.add_parser("read"); r.add_argument("ids", nargs="+", help="find가 보여 준 id (예: inbox:12251)")
    r.add_argument("--thread", action="store_true", help="같은 제목의 받은/보낸 메일 전체를 오래된 순으로")
    r.add_argument("--full", action="store_true", help="이전 메일 인용 부분도 출력")
    r.add_argument("--attach", action="store_true", help="첨부(xlsx/docx/pdf/txt) 내용도 읽기(메모리에서만)")
    r.add_argument("--png", help="PDF 페이지 이미지 저장 폴더(스캔본용, 스크래치패드 권장)")
    r.add_argument("--max", type=int, default=6000); r.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    {"test": cmd_test, "peek": cmd_peek, "find": cmd_find, "read": cmd_read}[a.cmd](a)
