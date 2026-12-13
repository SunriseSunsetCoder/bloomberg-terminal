#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipeline/tomtrack.py — SILENT forward tracker for the parked TOM-flows short book.

    python pipeline/tomtrack.py                     # record whatever is due (nightly, via run_daily.py)
    python pipeline/tomtrack.py --dry-run           # compute and print, write nothing
    python pipeline/tomtrack.py --report            # the read-date summary (run by hand, Jan 2028)
    python pipeline/tomtrack.py --selftest          # offline checks on a synthetic corpus

=============================================================================
WHAT THIS IS
=============================================================================
Source test: tom_flows_stocks_v1.ipynb (Colab, 2026-12-13). Verdict WEAK-ALIVE ->
PARKED. Spec: project doc claude/tom-flows-tracker-spec.md. This file collects
twelve months of forward paper data at zero attention cost.

IT IS SILENT BY DESIGN. No Telegram, no board card, no signal list, no exit code
that can turn the nightly task red. Tee froze JACK signals he will not act on;
this records, it does not alert. Output goes to the run_daily log and to two CSVs.

=============================================================================
THE THREE BOOKS (frozen 2026-12-13 — do not edit before the read)
=============================================================================
All: rank at the close of the LAST session of month m, hold to the close of the
3rd session of month m+1, SHORT the 20 lowest scores equal-dollar, paired with an
equal-dollar SPY long, 10 bps round-trip cost on the basket.

    PRIMARY   close > $10, 20d avg $vol > $5M,  score pri_v   (the registered pick)
    SHADOW1   close > $20, 20d avg $vol > $20M, score pri_v   (post-hoc)
    SHADOW2   close > $10, 20d avg $vol > $5M,  score mtd_v   (post-hoc)

    pri   = close(last session of m-1) / close(last session of m-2) - 1
    mtd   = close(entry) / close(last session of m-1) - 1
    vol   = st.dev of daily log returns over the 60 sessions ending at entry (>= 40)
    pri_v = pri / (vol * sqrt(sessions in m-1));  mtd_v = mtd / (vol * sqrt(sessions in m))

CONTROL (kind=CTRL): the same three books on the 10th session of every month,
held 3 sessions, with the trailing 20 sessions standing in for "this month" and
the 21 before that for "last month" (nm=20, npr=21) — as in the notebook.

=============================================================================
WHY IT NEVER NEEDS A CALENDAR
=============================================================================
Every event date is read off SPY.csv's own session list, after the fact:
"Dec 31 was the last session of December" is known the first night a January bar
exists. Entries are computed from the corpus AS OF the event date (rows after it
are ignored), so recording one night late is identical to recording on time —
and a missed night (VPS down, pull failed) self-heals on the next run. Catch-up
looks back CATCHUP_SESSIONS sessions.

=============================================================================
RAW PRICES — THE SPLIT GUARD (read this before trusting a number)
=============================================================================
The corpus is RAW (see WHY RAW PRICES in tiingo_pull.py). A 2:1 split shows as a
-50% "loss" — exactly the kind of name this book would short. So:

  · ENTRY: a ticker is excluded from an event if the pull's failure ledger has a
    kind=SPLIT row for it inside the lookback (LOOKBACK_SESSIONS before entry),
    or if any single-day close ratio in that window sits within 1% of a common
    split ratio (backstop for splits older than the ledger).
  · EXIT: a ledger split between entry and exit is undone by its splitFactor
    ("SPLIT x2.0 on ..."); a backstop-detected one drops the name from that
    window's basket (counted in n_dropped).
  · DIVIDENDS: raw closes drop on ex-div and a short owes the dividend, so a raw
    exit flatters the short by any dividend paid inside the 3 sessions — roughly
    2-3 bps per window on average. Known, small, documented, not corrected
    (the corpus has no dividend column).
  · SPY: SPY.csv is adjusted before the seed and raw after; both ends of every
    window are post-seed raw closes.

Universe = the corpus folder (~1,820 names), not Bukowski_v2's 13,390. The basket
is still the 20 lowest scores.

=============================================================================
FILES (gitignored with the rest of data/pipeline_state/)
=============================================================================
    data/pipeline_state/tomtrack/entries.csv  one row per shorted name (frozen once written)
    data/pipeline_state/tomtrack/results.csv  one row per (event, book) once the exit closes

Exit codes: 0 always under the orchestrator (problems are logged, never raised).
--selftest returns 1 on a failed check.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "corpus"
STATE_DIR = REPO_ROOT / "data" / "pipeline_state"
OUT_DIR = STATE_DIR / "tomtrack"
FAILURE_LEDGER = STATE_DIR / "pull_failures.csv"

# --- frozen rules -------------------------------------------------------------
START = date(2026, 12, 1)          # no event before this is ever recorded
BASKET_N = 20
COST = 0.0010                      # round trip, on the basket
HOLD = 3                           # sessions
CTRL_DAY = 10                      # 10th session of the month
BOOKS = (
    # name,      min_px, min_dv, score
    ("PRIMARY", 10.0, 5e6, "pri_v"),
    ("SHADOW1", 20.0, 2e7, "pri_v"),
    ("SHADOW2", 10.0, 5e6, "mtd_v"),
)
VOL_N, VOL_MIN = 60, 40
DV_N, DV_MIN = 20, 15
LOOKBACK_SESSIONS = 70             # covers vol (60) and the m-2 month-end (~42)
CATCHUP_SESSIONS = 15
TAIL_LINES = 450                   # rows read from the end of each corpus file
SPLIT_RATIOS = (2, 3, 4, 5, 10, 1.5, 20)  # forward and reverse, both directions checked

ENTRY_COLS = ("event", "kind", "month", "entry_date", "exit_date", "book", "rank",
              "ticker", "score", "entry_close", "spy_entry", "recorded_on")
RESULT_COLS = ("event", "kind", "month", "entry_date", "exit_date", "book", "n_names",
               "n_valid", "n_dropped", "basket_ret", "spy_ret", "short_hedged_ret", "recorded_on")


def log(msg: str) -> None:
    print(f"[tomtrack] {msg}", flush=True)


# ============================================================================
# Corpus I/O (stdlib only, tail reads)
# ============================================================================

def read_tail_lines(path: Path, n: int = TAIL_LINES) -> List[str]:
    """Last n lines of a text file without reading the whole thing."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        block, data = 8192, b""
        pos = end
        while pos > 0 and data.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            data = fh.read(step) + data
            block *= 2
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-n:] if pos > 0 else lines


def load_series(path: Path) -> Dict[date, Tuple[float, Optional[float]]]:
    """{date: (close, volume|None)} from the tail of a corpus CSV."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        header = fh.readline().strip().split(",")
    idx = {h.strip(): i for i, h in enumerate(header)}
    if "Date" not in idx or "Close" not in idx:
        return {}
    di, ci, vi = idx["Date"], idx["Close"], idx.get("Volume")
    out: Dict[date, Tuple[float, Optional[float]]] = {}
    for line in read_tail_lines(path):
        parts = line.split(",")
        if len(parts) <= max(di, ci) or parts[di] == "Date":
            continue
        try:
            d = datetime.strptime(parts[di].strip()[:10], "%Y-%m-%d").date()
            c = float(parts[ci])
        except ValueError:
            continue
        v: Optional[float] = None
        if vi is not None and len(parts) > vi:
            try:
                v = float(parts[vi])
            except ValueError:
                v = None
        if c > 0 and math.isfinite(c):
            out[d] = (c, v)
    return out


def load_ledger_splits(path: Path) -> Dict[str, List[Tuple[date, float]]]:
    """{ticker: [(split bar date, factor)]} from the pull's failure ledger."""
    out: Dict[str, List[Tuple[date, float]]] = {}
    if not path.is_file():
        return out
    rx = re.compile(r"SPLIT x([0-9.]+) on (\d{4}-\d{2}-\d{2})")
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (row.get("kind") or "").upper() != "SPLIT":
                    continue
                tk = (row.get("ticker") or "").upper()
                found = rx.findall(row.get("reason") or "")
                if not found:   # unparseable -> treat the run date as the split, factor unknown
                    try:
                        out.setdefault(tk, []).append((date.fromisoformat(row["run_date"]), float("nan")))
                    except (KeyError, ValueError):
                        pass
                    continue
                for fac, d in found:
                    out.setdefault(tk, []).append((date.fromisoformat(d), float(fac)))
    except OSError as exc:
        log(f"WARNING: could not read the failure ledger: {exc}")
    return out


def looks_like_split(ratio: float) -> bool:
    for r in SPLIT_RATIOS:
        for target in (1.0 / r, r):
            if abs(ratio / target - 1.0) < 0.01:
                return True
    return False


# ============================================================================
# Calendar from SPY.csv
# ============================================================================

def month_key(d: date) -> Tuple[int, int]:
    return d.year, d.month


def events_from_sessions(sessions: List[date]) -> List[dict]:
    """Every TOM and CTRL event whose entry is known from the session list.
    TOM needs a session in the following month to know the month ended."""
    by_month: Dict[Tuple[int, int], List[int]] = {}
    for i, d in enumerate(sessions):
        by_month.setdefault(month_key(d), []).append(i)
    months = sorted(by_month)
    evs = []
    for j, m in enumerate(months):
        idxs = by_month[m]
        # TOM: entry = last session of m, known only if month m+1 has started
        if j + 1 < len(months) and j >= 2:
            s = idxs[-1]
            evs.append(dict(kind="TOM", month=f"{m[0]}-{m[1]:02d}", s=s, e=s + HOLD,
                            pm=by_month[months[j - 1]][-1], ppm=by_month[months[j - 2]][-1],
                            nm=len(idxs), npr=len(by_month[months[j - 1]])))
        # CTRL: entry = 10th session of m
        if len(idxs) >= CTRL_DAY:
            s = idxs[CTRL_DAY - 1]
            evs.append(dict(kind="CTRL", month=f"{m[0]}-{m[1]:02d}", s=s, e=s + HOLD,
                            pm=s - 20, ppm=s - 41, nm=20, npr=21))
    for ev in evs:
        ev["event"] = f"{ev['kind']}-{ev['month']}"
    return evs


# ============================================================================
# Scoring one event
# ============================================================================

def score_event(ev: dict, sessions: List[date], corpus: Dict[str, dict],
                splits: Dict[str, List[Tuple[date, float]]]) -> Tuple[Dict[str, List[dict]], dict]:
    s = ev["s"]
    sd, pmd, ppmd = sessions[s], sessions[ev["pm"]], sessions[ev["ppm"]]
    win_lo = sessions[max(0, s - LOOKBACK_SESSIONS)]
    vol_lo, dv_lo = sessions[max(0, s - VOL_N)], sessions[max(0, s - DV_N)]
    stats = dict(scanned=0, no_bar=0, split_ledger=0, split_backstop=0, thin=0, scored=0)
    rows = []
    for tk, ser in corpus.items():
        stats["scanned"] += 1
        if sd not in ser or pmd not in ser or ppmd not in ser:
            stats["no_bar"] += 1
            continue
        if any(win_lo < d <= sd for d, _ in splits.get(tk, [])):
            stats["split_ledger"] += 1
            continue
        hist = sorted((d, cv) for d, cv in ser.items() if win_lo <= d <= sd)
        closes = [cv[0] for _, cv in hist]
        if any(looks_like_split(b / a) for a, b in zip(closes, closes[1:])):
            stats["split_backstop"] += 1
            continue
        vh = [cv[0] for d, cv in hist if d > vol_lo or d == vol_lo]
        lr = [math.log(b / a) for a, b in zip(vh, vh[1:])]
        dvh = [cv[0] * cv[1] for d, cv in hist if d > dv_lo and cv[1] is not None]
        if len(lr) < VOL_MIN or len(dvh) < DV_MIN:
            stats["thin"] += 1
            continue
        mu = sum(lr) / len(lr)
        vol = math.sqrt(sum((x - mu) ** 2 for x in lr) / (len(lr) - 1))
        if not vol > 0:
            stats["thin"] += 1
            continue
        c, cpm, cppm = ser[sd][0], ser[pmd][0], ser[ppmd][0]
        pri, mtd = cpm / cppm - 1.0, c / cpm - 1.0
        rows.append(dict(ticker=tk, close=c, dv=sum(dvh) / len(dvh),
                         pri_v=pri / (vol * math.sqrt(ev["npr"])),
                         mtd_v=mtd / (vol * math.sqrt(ev["nm"]))))
        stats["scored"] += 1
    picks: Dict[str, List[dict]] = {}
    for name, min_px, min_dv, sc in BOOKS:
        elig = [r for r in rows if r["close"] > min_px and r["dv"] > min_dv]
        elig.sort(key=lambda r: (r[sc], r["ticker"]))
        picks[name] = [dict(r, score=r[sc]) for r in elig[:BASKET_N]]
        stats[f"elig_{name}"] = len(elig)
    return picks, stats


def exit_returns(entries: List[dict], ev_exit: date, ev_entry: date, corpus: Dict[str, dict],
                 splits: Dict[str, List[Tuple[date, float]]]) -> Tuple[List[float], int]:
    rets, dropped = [], 0
    for r in entries:
        tk, entry = r["ticker"], float(r["entry_close"])
        ser = corpus.get(tk, {})
        avail = [d for d in ser if ev_entry < d <= ev_exit]
        if not avail:                      # stopped printing: last close on or before exit
            prior = [d for d in ser if d <= ev_exit]
            if not prior:
                dropped += 1
                continue
            avail = [max(prior)]
        xd = max(avail)
        xc = ser[xd][0]
        fac = 1.0
        for d, f in splits.get(tk, []):
            if ev_entry < d <= ev_exit:
                fac *= f
        if not math.isfinite(fac):
            dropped += 1
            continue
        path = [ser[d][0] for d in sorted(d for d in ser if ev_entry <= d <= xd)]
        if fac == 1.0 and any(looks_like_split(b / a) for a, b in zip(path, path[1:])):
            dropped += 1
            continue
        rets.append(xc * fac / entry - 1.0)
    return rets, dropped


# ============================================================================
# State files
# ============================================================================

def read_csv(path: Path) -> List[dict]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv_atomic(path: Path, cols: Sequence[str], rows: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(cols))
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})
    os.replace(tmp, path)


# ============================================================================
# Nightly run
# ============================================================================

def run(data_dir: Path, out_dir: Path, ledger: Path, dry_run: bool, today: date) -> int:
    spy_path = data_dir / "SPY.csv"
    if not spy_path.is_file():
        log(f"SPY.csv not found in {data_dir} — nothing recorded.")
        return 0
    spy = load_series(spy_path)
    sessions = sorted(d for d in spy if d <= today)
    if len(sessions) < LOOKBACK_SESSIONS + 50:
        log(f"only {len(sessions)} SPY sessions in the tail — nothing recorded.")
        return 0
    evs = events_from_sessions(sessions)
    ent_path, res_path = out_dir / "entries.csv", out_dir / "results.csv"
    entries, results = read_csv(ent_path), read_csv(res_path)
    have_entries = {r["event"] for r in entries}
    have_results = {(r["event"], r["book"]) for r in results}
    recent = set(range(max(0, len(sessions) - CATCHUP_SESSIONS), len(sessions)))

    due_entry = [ev for ev in evs if sessions[ev["s"]] >= START and ev["event"] not in have_entries
                 and ev["s"] in recent and ev["ppm"] >= 0]
    due_exit = [ev for ev in evs if ev["event"] in have_entries and ev["e"] < len(sessions)
                and any((ev["event"], b[0]) not in have_results for b in BOOKS)]
    if not due_entry and not due_exit:
        log(f"{today.isoformat()}: nothing due (last session {sessions[-1].isoformat()}).")
        return 0

    corpus: Dict[str, dict] = {}
    for p in sorted(data_dir.glob("*.csv")):
        tk = p.stem.upper()
        if tk == "SPY":
            continue
        try:
            corpus[tk] = load_series(p)
        except OSError as exc:
            log(f"  skip {tk}: {exc}")
    splits = load_ledger_splits(ledger)
    log(f"corpus {len(corpus)} names, {sum(len(v) for v in splits.values())} ledger splits")
    stamp = today.isoformat()

    for ev in due_entry:
        sd, ed = sessions[ev["s"]], (sessions[ev["e"]] if ev["e"] < len(sessions) else None)
        picks, st = score_event(ev, sessions, corpus, splits)
        log(f"ENTRY {ev['event']} @ {sd.isoformat()}: scored {st['scored']}/{st['scanned']} "
            f"(no bar {st['no_bar']}, split {st['split_ledger']}+{st['split_backstop']}, thin {st['thin']}) | "
            + ", ".join(f"{b[0]} elig {st['elig_' + b[0]]} picked {len(picks[b[0]])}" for b in BOOKS))
        for name, *_ in BOOKS:
            for rank, r in enumerate(picks[name], 1):
                entries.append(dict(event=ev["event"], kind=ev["kind"], month=ev["month"],
                                    entry_date=sd.isoformat(), exit_date=ed.isoformat() if ed else "",
                                    book=name, rank=rank, ticker=r["ticker"], score=f"{r['score']:.6f}",
                                    entry_close=f"{r['close']:.6f}", spy_entry=f"{spy[sd][0]:.6f}",
                                    recorded_on=stamp))
        have_entries.add(ev["event"])
        if ev not in due_exit and ev["e"] < len(sessions):
            due_exit.append(ev)

    for ev in due_exit:
        sd, ed = sessions[ev["s"]], sessions[ev["e"]]
        spy_ret = spy[ed][0] / spy[sd][0] - 1.0
        for name, *_ in BOOKS:
            if (ev["event"], name) in have_results:
                continue
            book_rows = [r for r in entries if r["event"] == ev["event"] and r["book"] == name]
            rets, dropped = exit_returns(book_rows, ed, sd, corpus, splits)
            basket = sum(rets) / len(rets) if rets else float("nan")
            hedged = spy_ret - basket - COST if rets else float("nan")
            results.append(dict(event=ev["event"], kind=ev["kind"], month=ev["month"],
                                entry_date=sd.isoformat(), exit_date=ed.isoformat(), book=name,
                                n_names=len(book_rows), n_valid=len(rets), n_dropped=dropped,
                                basket_ret=f"{basket:.6f}", spy_ret=f"{spy_ret:.6f}",
                                short_hedged_ret=f"{hedged:.6f}", recorded_on=stamp))
            have_results.add((ev["event"], name))
            log(f"EXIT  {ev['event']} {name} @ {ed.isoformat()}: n {len(rets)}/{len(book_rows)} "
                f"(dropped {dropped}) basket {basket * 1e4:+.0f} bps, SPY {spy_ret * 1e4:+.0f}, "
                f"short-hedged {hedged * 1e4:+.0f} bps")

    if dry_run:
        log("--dry-run: nothing written.")
        return 0
    write_csv_atomic(ent_path, ENTRY_COLS, entries)
    write_csv_atomic(res_path, RESULT_COLS, results)
    log(f"wrote {ent_path.name} ({len(entries)} rows), {res_path.name} ({len(results)} rows)")
    return 0


# ============================================================================
# Read-date report
# ============================================================================

def report(out_dir: Path) -> int:
    res = read_csv(out_dir / "results.csv")
    if not res:
        print("no results yet")
        return 0
    def tstat(xs: List[float]) -> Tuple[float, float, int]:
        n = len(xs)
        if n < 2:
            return (xs[0] if xs else float("nan")), float("nan"), n
        mu = sum(xs) / n
        sd = math.sqrt(sum((x - mu) ** 2 for x in xs) / (n - 1))
        return mu, (mu / (sd / math.sqrt(n)) if sd > 0 else float("nan")), n
    print(f"{'book':8s} {'kind':5s} {'n':>3s} {'mean bps':>9s} {'t':>6s} {'%>0':>5s}")
    for name, *_ in BOOKS:
        by = {}
        for k in ("TOM", "CTRL"):
            xs = {r["month"]: float(r["short_hedged_ret"]) for r in res
                  if r["book"] == name and r["kind"] == k and r["short_hedged_ret"] not in ("", "nan")}
            by[k] = xs
            mu, t, n = tstat(list(xs.values()))
            pos = sum(1 for x in xs.values() if x > 0) / n if n else float("nan")
            print(f"{name:8s} {k:5s} {n:3d} {mu * 1e4:9.1f} {t:6.2f} {pos:5.0%}")
        paired = [by["TOM"][m] - by["CTRL"][m] for m in by["TOM"] if m in by["CTRL"]]
        mu, t, n = tstat(paired)
        print(f"{name:8s} {'T-C':5s} {n:3d} {mu * 1e4:9.1f} {t:6.2f}")
    print("\nRead rule (spec): PRIMARY revives only if TOM mean > 0 AND T-C > 0 over >= 12 windows,"
          "\nAND a Fidelity borrow spot-check is easy/cheap. Shadows promote only by beating PRIMARY.")
    return 0


# ============================================================================
# Selftest — synthetic corpus, no network
# ============================================================================

def selftest() -> int:
    import random
    passed = failed = 0
    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if cond:
            passed += 1; print(f"  OK   {label}")
        else:
            failed += 1; print(f"  FAIL {label}" + (f" — {detail}" if detail else ""))

    holidays = {date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15)}
    days, d = [], date(2026, 5, 1)
    while d <= date(2027, 2, 26):
        if d.weekday() < 5 and d not in holidays:
            days.append(d)
        d = date.fromordinal(d.toordinal() + 1)

    print("\n[1] event dates from the session list")
    evs = {e["event"]: e for e in events_from_sessions(days)}
    tom = evs.get("TOM-2026-12")
    check("TOM-2026-12 entry is Thu 2026-12-31", tom is not None and days[tom["s"]] == date(2026, 12, 31))
    check("TOM-2026-12 exit is Wed 2027-01-06", tom is not None and days[tom["e"]] == date(2027, 1, 6))
    check("TOM-2026-12 prior month = Nov 30 / Oct 30",
          tom is not None and days[tom["pm"]] == date(2026, 11, 30) and days[tom["ppm"]] == date(2026, 10, 30))
    ct = evs.get("CTRL-2026-12")
    check("CTRL-2026-12 entry is Mon 2026-12-14, exit Thu 12-17",
          ct is not None and days[ct["s"]] == date(2026, 12, 14) and days[ct["e"]] == date(2026, 12, 17))
    check("no TOM for the last (unfinished) month", "TOM-2027-02" not in evs)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        corpus_dir, out_dir, ledger = root / "corpus", root / "out", root / "ledger.csv"
        corpus_dir.mkdir()
        rng = random.Random(7)
        def write(tk: str, closes: List[float], vol: float = 1e6) -> None:
            with (corpus_dir / f"{tk}.csv").open("w", newline="") as fh:
                fh.write("Date,Open,High,Low,Close,Volume\n")
                for dd, c in zip(days, closes):
                    fh.write(f"{dd.isoformat()},{c},{c},{c},{c},{vol}\n")
        def walk(p0: float, drift: float = 0.0) -> List[float]:
            out, p = [], p0
            for _ in days:
                p *= math.exp(rng.gauss(drift, 0.02)); out.append(p)
            return out
        write("SPY", walk(600))
        for i in range(60):
            write(f"T{i:02d}", walk(50))
        # a clear loser in November: should rank in PRIMARY for TOM-2026-12
        loser = walk(50)
        nov = [i for i, dd in enumerate(days) if dd.month == 11 and dd.year == 2026]
        for i in range(nov[0], len(loser)):
            loser[i] *= 0.6 if i >= nov[-1] else (1 - 0.4 * (i - nov[0]) / (nov[-1] - nov[0]))
        write("LOSR", loser)
        # a 2:1 split in November recorded in the ledger -> must be excluded at entry
        sp = walk(80)
        k = nov[5]
        sp = sp[:k] + [c / 2 for c in sp[k:]]
        write("SPLT", sp)
        # a 2:1 split NOT in the ledger -> backstop must exclude it
        sp2 = walk(80)
        sp2 = sp2[:k] + [c / 2 for c in sp2[k:]]
        write("SPL2", sp2)
        # penny name -> filtered out by the $10 floor
        write("PNNY", walk(3))
        with ledger.open("w", newline="") as fh:
            fh.write("run_date,ticker,kind,reason\n")
            fh.write(f"{days[k].isoformat()},SPLT,SPLIT,SPLIT x2.0 on {days[k].isoformat()}\n")

        print("\n[2] nightly run records the entry once the next month starts")
        run(corpus_dir, out_dir, ledger, dry_run=False, today=date(2026, 12, 31))
        ent = read_csv(out_dir / "entries.csv")
        check("Dec 31 night: TOM-2026-12 not yet known (no January bar)",
              not any(r["event"] == "TOM-2026-12" for r in ent))
        check("Dec 31 night: CTRL-2026-12 entry recorded (catch-up)",
              any(r["event"] == "CTRL-2026-12" for r in ent))
        res = read_csv(out_dir / "results.csv")
        check("CTRL-2026-12 results written for all three books",
              sum(1 for r in res if r["event"] == "CTRL-2026-12") == 3)
        run(corpus_dir, out_dir, ledger, dry_run=False, today=date(2027, 1, 4))
        ent = read_csv(out_dir / "entries.csv")
        prim = [r for r in ent if r["event"] == "TOM-2026-12" and r["book"] == "PRIMARY"]
        check("Jan 4 night: TOM-2026-12 PRIMARY has 20 names", len(prim) == 20, str(len(prim)))
        check("entry date stored as 2026-12-31", all(r["entry_date"] == "2026-12-31" for r in prim))
        tks = {r["ticker"] for r in prim}
        check("November loser is shorted (rank 1)", prim and prim[0]["ticker"] == "LOSR",
              prim[0]["ticker"] if prim else "")
        check("ledger split excluded", "SPLT" not in {r["ticker"] for r in ent})
        check("backstop split excluded", "SPL2" not in {r["ticker"] for r in ent})
        check("penny name excluded", "PNNY" not in tks)
        n_before = len(ent)
        run(corpus_dir, out_dir, ledger, dry_run=False, today=date(2027, 1, 5))
        check("idempotent: a re-run adds no duplicate entries",
              len(read_csv(out_dir / "entries.csv")) == n_before)
        res = read_csv(out_dir / "results.csv")
        check("no TOM result before the exit session", not any(r["event"] == "TOM-2026-12" for r in res))

        print("\n[3] exit night writes results")
        run(corpus_dir, out_dir, ledger, dry_run=False, today=date(2027, 1, 6))
        res = [r for r in read_csv(out_dir / "results.csv") if r["event"] == "TOM-2026-12"]
        check("three TOM-2026-12 results", len(res) == 3)
        r0 = next((r for r in res if r["book"] == "PRIMARY"), None)
        if r0:
            b, s, h = float(r0["basket_ret"]), float(r0["spy_ret"]), float(r0["short_hedged_ret"])
            check("short_hedged = spy - basket - 10 bps", abs(h - (s - b - COST)) < 1e-6)
            check("exit date 2027-01-06", r0["exit_date"] == "2027-01-06")

        print("\n[4] split inside the hold is undone by the ledger factor")
        ser = {days[i]: (100.0, 1e6) for i in range(len(days))}
        e_i = days.index(date(2027, 1, 6)); s_i = days.index(date(2026, 12, 31))
        for i in range(days.index(date(2027, 1, 5)), len(days)):
            ser[days[i]] = (50.0, 1e6)
        rets, dropped = exit_returns([dict(ticker="X", entry_close="100")], days[e_i], days[s_i],
                                     {"X": ser}, {"X": [(date(2027, 1, 5), 2.0)]})
        check("ledger-known 2:1 split -> 0% return, not -50%", rets and abs(rets[0]) < 1e-9, str(rets))
        rets, dropped = exit_returns([dict(ticker="X", entry_close="100")], days[e_i], days[s_i], {"X": ser}, {})
        check("unknown split in the hold -> name dropped", not rets and dropped == 1)

        print("\n[5] dry run writes nothing")
        out2 = root / "out2"
        run(corpus_dir, out2, ledger, dry_run=True, today=date(2027, 1, 6))
        check("dry run created no files", not (out2 / "entries.csv").exists())

    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


# ============================================================================

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Silent forward tracker for the parked TOM-flows short book.")
    ap.add_argument("--data-dir", type=Path, default=None,
                    help="Corpus directory (default: $JACK_CORPUS_DIR or data/corpus).")
    ap.add_argument("--date", type=str, default=None, help="Treat this date (YYYY-MM-DD) as today.")
    ap.add_argument("--dry-run", action="store_true", help="Compute and log, write nothing.")
    ap.add_argument("--report", action="store_true", help="Print the read-date summary and exit.")
    ap.add_argument("--selftest", action="store_true", help="Offline checks on a synthetic corpus.")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.report:
        return report(OUT_DIR)
    try:
        today = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else date.today()
        data_dir = args.data_dir or Path(os.environ.get("JACK_CORPUS_DIR") or DEFAULT_DATA_DIR)
        return run(data_dir, OUT_DIR, FAILURE_LEDGER, args.dry_run, today)
    except Exception as exc:  # noqa: BLE001 — silent tracker: log, never fail the night
        import traceback
        log(f"ERROR (ignored, the night continues): {type(exc).__name__}: {exc}")
        for row in traceback.format_exc().splitlines():
            log(f"  | {row}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
