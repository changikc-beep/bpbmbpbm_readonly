"""Weekly work digest for Claude to summarise: what was done this week and what is open for next week.

Sources (all read-only):
  - Daou mail over IMAP: mails sent in the period, mails received in the period grouped by thread, and mails addressed
    to the user (To, not only Cc) in the last 30 days that have no reply yet (IMAP \\Answered flag not set)
  - Aside context awareness (local activity log): the 10-minute activity summaries of the period

    py -V:3.12 tools\\weekly_review.py                    # Monday of this week .. today
    py -V:3.12 tools\\weekly_review.py --from 2026-11-23 --to 2026-11-29
    py -V:3.12 tools\\weekly_review.py --no-aside         # mail only

The output is raw material, not the report: Claude turns it into "이번 주 한 일 / 다음 주 할 일".
Nothing is written anywhere; the Aside database is opened read-only.
"""
import argparse, email, os, re, sqlite3, sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import mail_ingest as MI

ASIDE_DB = os.path.expanduser(r"~\.aside\u\0\context-awareness\ledger.db")
ME = "chois0521@"                          # the user's mailbox local part on every company domain
# senders that never need a reply (system notices, newsletters, course offices)
_AUTO = re.compile(r"no-?reply|notif|mailer|authentication|시스템관리자|생산성본부|교육|newsletter|automatikus|auto.?reply|결재 완료|급여|statement|értesítés", re.I)
_PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|wg|회신|답장|전달)\s*:\s*|\[(re|fw|ext|external)\]\s*)+", re.I)


def core(subj):
    return re.sub(r"\s+", " ", _PREFIX.sub("", subj or "")).strip()


def _n_addr(s):
    return len(re.findall(r"@", s or ""))


def fetch(m, folder, since, before=None, answered_only=None):
    """[(datetime, from, to, cc, subject, flags)] for a folder between dates (header fetch only)."""
    m.select(MI.FOLDERS[folder], readonly=True)
    crit = f"(SINCE {since:%d-%b-%Y})" if not before else f"(SINCE {since:%d-%b-%Y} BEFORE {before:%d-%b-%Y})"
    uids = m.uid("search", None, crit)[1][0].split()
    out = []
    for i in range(0, len(uids), 100):
        typ, rows = m.uid("fetch", b",".join(uids[i:i + 100]), "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE)])")
        for r in rows:
            if not isinstance(r, tuple):
                continue
            h = email.message_from_bytes(r[1])
            try:
                dt = parsedate_to_datetime(h.get("Date")).astimezone()
            except Exception:
                continue
            flags = re.search(rb"FLAGS \(([^)]*)\)", r[0])
            out.append((dt, MI._dec(h.get("From")), MI._dec(h.get("To")), MI._dec(h.get("Cc")),
                        MI._dec(h.get("Subject")), flags.group(1).decode() if flags else ""))
    return out


def _who(s, n=2):
    names = [re.sub(r"\s*<.*?>", "", p).strip(' "') or p for p in re.split(r",\s*(?=[^,]*<)|,\s*(?=\S+@)", s) if p.strip()]
    names = [re.sub(r"/.*", "", x)[:18] for x in names]
    return ", ".join(names[:n]) + (f" 외 {len(names) - n}" if len(names) > n else "")


def aside(d0, d1):
    if not os.path.exists(ASIDE_DB):
        return []
    c = sqlite3.connect(f"file:{ASIDE_DB.replace(os.sep, '/')}?mode=ro", uri=True)
    t0 = int(datetime.combine(d0, datetime.min.time()).timestamp() * 1000)
    t1 = int(datetime.combine(d1 + timedelta(days=1), datetime.min.time()).timestamp() * 1000)
    rows = c.execute("select window_from, title, description from context_awareness_summaries "
                     "where kind='10min' and status='completed' and window_from >= ? and window_from < ? "
                     "order by window_from", (t0, t1)).fetchall()
    c.close()
    return [(datetime.fromtimestamp(a / 1000), t, d) for a, t, d in rows]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    today = date.today()
    ap.add_argument("--from", dest="d0", default=(today - timedelta(days=today.weekday())).isoformat())
    ap.add_argument("--to", dest="d1", default=today.isoformat())
    ap.add_argument("--no-aside", action="store_true")
    ap.add_argument("--open-days", type=int, default=30, help="미회신 메일을 찾는 기간")
    a = ap.parse_args()
    d0, d1 = date.fromisoformat(a.d0), date.fromisoformat(a.d1)
    before = d1 + timedelta(days=1)
    print(f"# 주간 업무 자료 {d0} ~ {d1}\n")

    m, _ = MI.connect()
    # 1. sent mail = work actually done and handed over
    sent = sorted(fetch(m, "sent", d0, before))
    print(f"## 1. 보낸 메일 {len(sent)}통")
    for dt, frm, to, cc, subj, fl in sent:
        print(f"- {dt:%m-%d %H:%M} → {_who(to)} | {subj.strip()[:90]}")

    # 2. received mail of the period, grouped by thread (what came in)
    inbox = fetch(m, "inbox", d0 - timedelta(days=max(0, a.open_days - (d1 - d0).days)), before)
    week = [x for x in inbox if d0 <= x[0].date() <= d1]
    threads = defaultdict(list)
    for x in week:
        threads[core(x[4])].append(x)
    print(f"\n## 2. 받은 메일 {len(week)}통, 스레드 {len(threads)}개 (최근 순, 2통 이상 또는 나에게 직접 온 것)")
    for subj, xs in sorted(threads.items(), key=lambda kv: max(x[0] for x in kv[1]), reverse=True):
        direct = any(ME in x[2].lower() for x in xs)
        if len(xs) < 2 and not direct:
            continue
        last = max(xs)
        print(f"- [{len(xs)}통{' / 수신' if direct else ''}] {subj[:80]} (마지막 {last[0]:%m-%d} {_who(last[1], 1)})")

    # 3. open: addressed to me (To), not answered, and no later sent mail on the same thread
    sent_all = fetch(m, "sent", d1 - timedelta(days=a.open_days), before)
    replied = {core(x[4]).lower() for x in sent_all}
    # broadcast mails (입출고, 미팅 보고, 공지) list the user in To among many people and rarely need a reply
    open_ = [x for x in inbox if ME in x[2].lower() and _n_addr(x[2]) <= 3 and not _AUTO.search(x[1] + x[4])
             and "\\Answered" not in x[5] and core(x[4]).lower() not in replied]
    print(f"\n## 3. 나에게 직접 온 미회신 메일 (최근 {a.open_days}일, 받는 사람 3명 이하에 포함, 같은 제목으로 보낸 메일 없음,"
          f" 시스템 알림 제외) {len(open_)}통")
    for dt, frm, to, cc, subj, fl in sorted(open_, reverse=True):
        print(f"- {dt:%m-%d} {_who(frm, 1)} | {subj.strip()[:90]}")
    m.logout()

    # 4. Aside activity log
    if not a.no_aside:
        rows = aside(d0, d1)
        print(f"\n## 4. Aside 활동 기록 (10분 단위 요약 {len(rows)}건)")
        day = None
        for t, title, desc in rows:
            if t.date() != day:
                day = t.date(); print(f"\n### {day:%m-%d (%a)}")
            print(f"- {t:%H:%M} {title} — {desc[:220]}")
        if not rows:
            print("(기간 안 기록 없음. Aside의 context awareness가 켜져 있는지 확인)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
