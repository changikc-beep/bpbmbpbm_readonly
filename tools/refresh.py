"""One command for "데이터 최신화해줘": every mail -> sheet step, then what the app sync would change.

    py -V:3.12 tools\\refresh.py                    # preview only, nothing written
    py -V:3.12 tools\\refresh.py --write            # writes 입출고 / 생산 rows and new SK prices (prices.json)
    py -V:3.12 tools\\refresh.py --png <scratch dir>  # also renders the scanned export / szamla PDFs for checking

Steps (each is the existing script, run as is):
  1. ingest.py all     입출고, 성일 생산, 수출 선적 / HBL / 수출비 (수출 선적 is preview only here: buyer and price
                       must be checked against the Commercial Invoice, then 'ingest.py export --write')
  2. sk_prices.py      SK monthly price mail -> prices.json
  3. bp_ask.py syncpreview   the app's own sheet sync on a copy: changes, input checks, stock and P&L before -> after,
                       stock ledger and Sungeel holdings next to the app stock (nothing saved; the user presses
                       '시트 동기화' in the app)
"""
import argparse, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def step(title, args):
    print(f"\n{'=' * 8} {title} {'=' * 8}", flush=True)
    t = time.time()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONWARNINGS": "ignore"}
    r = subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    out = "\n".join(ln for ln in r.stdout.splitlines() if "No runtime found" not in ln)
    print(out.rstrip())
    err = "\n".join(ln for ln in r.stderr.splitlines() if ln.strip() and "No runtime found" not in ln and "Warning" not in ln)
    if r.returncode or err:
        print(f"! 종료 코드 {r.returncode}\n{err[-1500:]}")
    print(f"({time.time() - t:.0f}초)")
    return r.returncode


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true", help="입출고/생산 행과 SK 단가를 쓴다 (수출 선적은 쓰지 않음)")
    ap.add_argument("--png", help="스캔 PDF 페이지 이미지 폴더(스크래치패드)")
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    w = ["--write"] if a.write else []
    print(f"데이터 최신화: {'쓰기' if a.write else '미리보기'}")
    rc = step("1. 메일 → 시트 (입출고, 생산, 수출 선적)",
              [os.path.join(HERE, "ingest.py"), "all", "--days", str(a.days), *w, *(["--png", a.png] if a.png else [])])
    rc |= step("2. SK 월 단가", [os.path.join(HERE, "sk_prices.py"), *w])
    rc |= step("3. 시트 동기화 미리보기", [os.path.join(ROOT, "bp_ask.py"), "syncpreview"])
    sys.exit(rc)


if __name__ == "__main__":
    main()
