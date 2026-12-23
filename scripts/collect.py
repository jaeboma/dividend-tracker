#!/usr/bin/env python3
"""종목별 자료 수집.

tickers.json 에 적힌 종목(과 비교 기준 종목)마다 아래 자료를 모아 data/t/<티커>.json 으로 저장합니다.
- 일별 종가와 배당 재투자 수정주가: Yahoo Finance
- 배당·분배 이력: Yahoo Finance(금액) + Nasdaq.com(기준일·지급일, 소수 자릿수가 더 많은 금액)
- 지급일 원/달러 환율: Yahoo Finance KRW=X 종가
- 종목 정보, ETF 상위 보유종목·섹터 비중: Yahoo Finance

한 종목이 실패해도 나머지는 계속하며, 실패한 종목은 기존 파일을 그대로 둡니다.
결과 요약은 data/index.json 의 log 에 남습니다.
"""
import datetime as dt
import json
import math
import pathlib
import sys
import time
import traceback
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import requests
import yfinance as yf

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
TDIR = DATA / "t"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
KST = dt.timezone(dt.timedelta(hours=9))
NEW_YORK = ZoneInfo("America/New_York")
CLOSE_DELAY = dt.timedelta(minutes=15)


def completed_us_equity_sessions(since, observed_at):
    """Supported watchlist: US-listed stocks/ETFs, using the US equity calendar."""
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("관측 시각에 시간대가 필요함")
    market_day = observed_at.astimezone(NEW_YORK).date()
    start = dt.date.fromisoformat(since)
    if start > market_day:
        return frozenset()
    cal = xcals.get_calendar("XNYS", start=(start - dt.timedelta(days=7)).isoformat(),
                            end=(market_day + dt.timedelta(days=7)).isoformat())
    # A post-close delay reduces snapshot races; Yahoo daily bars have no finality flag.
    cutoff = observed_at - CLOSE_DELAY
    return frozenset(iso(session) for session, closes_at in cal.closes.items()
                     if session.date() >= start and closes_at <= cutoff)


def session_date(timestamp):
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(NEW_YORK)
    return iso(timestamp)


def check_price_regression(old, new, completed):
    # A previously leaked non-session/in-progress row must not block recovery.
    last_eligible = max((r[0] for r in old if r[0] in completed), default="")
    if new[-1][0] < last_eligible:
        raise RuntimeError("마지막 거래일이 기존보다 과거")
    lost = sorted({r[0] for r in old if r[0] in completed} - {r[0] for r in new})
    if lost:
        raise RuntimeError(f"기존 마감 가격 누락({len(lost)}일, 마지막 {lost[-1]})")


def price_freshness(prices, completed):
    """Check all completed sessions from the first known price, not only the last date."""
    expected = max(completed, default=None)
    dates = {r[0] for r in prices if r[0] in completed}
    actual = max(dates, default=None)
    first = min(dates, default=None)
    missing = sorted(d for d in completed if first is not None and d >= first and d not in dates)
    return dict(fresh=bool(expected and actual == expected and not missing),
                expectedAsOf=expected, asOf=actual, missingSessions=missing)


def iso(d):
    return d.strftime("%Y-%m-%d")


def days_between(a, b):
    return abs((dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days)


# ---------------------------------------------------------------- 순수 계산 (시험 가능)
def split_factor(ex, splits):
    """ex 이후에 일어난 액면분할 비율의 곱. Nasdaq 원금액을 분할 반영 금액으로 바꿀 때 나눕니다."""
    f = 1.0
    for d, ratio in splits:
        if d > ex and ratio > 0:
            f *= ratio
    return f


def merge_dividends(yahoo, nasdaq, splits, since):
    """yahoo: [(ex, 금액)] 분할 반영. nasdaq: [{ex, record, pay, amount}] 원금액.
    Yahoo 를 기준으로 Nasdaq 의 지급일·기준일을 붙이고, 금액이 1% 안에서 일치하면 자릿수가 많은 Nasdaq 금액을 씁니다."""
    out, used = [], set()
    for ex, amt in yahoo:
        row = dict(ex=ex, record=None, pay=None, amount=round(amt, 6), source="Yahoo Finance")
        for i, n in enumerate(nasdaq):
            if i in used or days_between(n["ex"], ex) > 4:
                continue
            used.add(i)
            row["record"], row["pay"] = n.get("record"), n.get("pay")
            adj = n["amount"] / split_factor(n["ex"], splits)
            if amt > 0 and abs(adj / amt - 1) < 0.01:
                row["amount"], row["source"] = round(adj, 6), "Nasdaq.com"
            else:
                row["source"] = "Yahoo Finance (지급일: Nasdaq.com)"
            break
        out.append(row)
    last_y = yahoo[-1][0] if yahoo else ""
    for i, n in enumerate(nasdaq):  # Yahoo 에 아직 없는 최신 공시분
        if i not in used and n["ex"] > last_y and n["ex"] >= since:
            out.append(dict(ex=n["ex"], record=n.get("record"), pay=n.get("pay"),
                            amount=round(n["amount"] / split_factor(n["ex"], splits), 6), source="Nasdaq.com"))
    out.sort(key=lambda r: r["ex"])
    return out


def on_or_before(table, dates, day):
    """dates(정렬된 목록)에서 day 이하인 가장 가까운 날짜의 값을 돌려줍니다."""
    lo, hi = 0, len(dates) - 1
    if not dates or day < dates[0]:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if dates[mid] <= day:
            lo = mid
        else:
            hi = mid - 1
    return table[dates[lo]]


def attach_close_fx(divs, prices, fx, today):
    close = {r[0]: r[1] for r in prices}
    fdates = sorted(fx)
    for r in divs:
        # Never label an earlier session as the ex-date close.
        r["close"] = close.get(r["ex"])
        pay = r["pay"] or r["ex"]
        r["fx"] = on_or_before(fx, fdates, pay) if (fx and pay <= today) else None
    return divs


# ---------------------------------------------------------------- 수집
def fetch_history(sym, since, completed=None, *, diagnostics=None, end=None):
    if completed is None:
        completed = completed_us_equity_sessions(since, dt.datetime.now(dt.timezone.utc))
    kwargs = dict(start=since, auto_adjust=False, actions=True)
    if end is not None:
        kwargs["end"] = end
    h = yf.Ticker(sym).history(**kwargs)
    if diagnostics is not None:
        diagnostics["providerLastDate"] = max((session_date(ts) for ts in h.index), default=None)
        diagnostics["invalidCloseDates"] = []
        diagnostics["excludedUnclosedDates"] = []
    if "Close" not in h:
        raise RuntimeError("가격 자료에 Close 열이 없음")
    adj = h["Adj Close"] if "Adj Close" in h else h["Close"]
    accepted, skipped = {}, set()
    for ts, raw_close, adjusted in zip(h.index, h["Close"], adj):
        day = session_date(ts)
        if not math.isfinite(raw_close) or raw_close <= 0:
            if diagnostics is not None:
                diagnostics["invalidCloseDates"].append(day)
            continue
        if day not in completed:
            skipped.add(day)
            if diagnostics is not None:
                diagnostics["excludedUnclosedDates"].append(day)
            continue
        if not math.isfinite(adjusted) or adjusted <= 0:
            raise RuntimeError(f"수정주가가 비정상임({day})")
        accepted[day] = [day, round(float(raw_close), 4), round(float(adjusted), 4)]
    prices = [accepted[day] for day in sorted(accepted)]
    if len(prices) < 30:
        raise RuntimeError(f"마감 확인된 가격 자료가 너무 적음({len(prices)}행)")
    # Keep dividend and split events independent from price-row finality.
    divs = [(session_date(d), float(v)) for d, v in h["Dividends"].items() if v and v > 0] if "Dividends" in h else []
    splits = [(session_date(d), float(v)) for d, v in h["Stock Splits"].items() if v and v > 0] if "Stock Splits" in h else []
    return prices, sorted(divs), sorted(splits), sorted(skipped)


def fetch_nasdaq_dividends(sym, kinds):
    def mdy(s):
        try:
            return dt.datetime.strptime(s.strip(), "%m/%d/%Y").date().isoformat()
        except Exception:  # noqa: BLE001  'N/A' 등
            return None
    last, errs, summary = None, [], {}
    for kind in kinds:
        try:
            r = requests.get(f"https://api.nasdaq.com/api/quote/{sym}/dividends?assetclass={kind}",
                             headers={"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                                      "Accept-Language": "en-US,en;q=0.9"}, timeout=25)
            data = r.json().get("data") or {}
            rows = ((data.get("dividends") or {}).get("rows")) or []
            ex0, pay0 = mdy(str(data.get("exDividendDate") or "")), mdy(str(data.get("dividendPaymentDate") or ""))
            if ex0 and not summary:
                summary.update(ex=ex0, pay=pay0, source="Nasdaq.com")
            out = []
            for x in rows:
                ex = mdy(x.get("exOrEffDate") or "")
                try:
                    amt = float(str(x.get("amount", "")).replace("$", "").replace(",", ""))
                except ValueError:
                    continue
                if ex and amt > 0:
                    out.append(dict(ex=ex, record=mdy(x.get("recordDate") or ""), pay=mdy(x.get("paymentDate") or ""), amount=amt))
            if out:
                return sorted(out, key=lambda r: r["ex"]), None, summary
            last = f"{kind}: 이력 없음"
            errs.append(last)
        except Exception as e:  # noqa: BLE001
            last = f"{kind}: {e}"
            errs.append(last)
        time.sleep(1)
    return [], " | ".join(errs), summary


def fetch_calendar(sym):
    """Yahoo Finance 일정: 다음(또는 최근) 배당락일과 지급일."""
    cal = yf.Ticker(sym).calendar or {}
    def d(v):
        if isinstance(v, (list, tuple)):
            v = v[0] if v else None
        if isinstance(v, dt.datetime):
            v = v.date()
        return v.isoformat() if isinstance(v, dt.date) else None
    ex, pay = d(cal.get("Ex-Dividend Date")), d(cal.get("Dividend Date"))
    return dict(ex=ex, pay=pay, source="Yahoo Finance") if ex else {}


def pick_schedule(cands, divs):
    """후보 일정에서 (다음 지급 예정, 배당락일→지급일 간격 일수)를 고릅니다."""
    last_ex = divs[-1]["ex"] if divs else ""
    lag, nxt = None, None
    for c in cands:
        if not c or not c.get("ex"):
            continue
        pay = c.get("pay")
        if pay and pay < c["ex"]:  # 지급일이 배당락일보다 앞이면 서로 다른 회차의 날짜
            pay = None
        if pay and lag is None and days_between(pay, c["ex"]) <= 75:
            lag = days_between(pay, c["ex"])
        if nxt is None and c["ex"] > last_ex and days_between(c["ex"], last_ex or c["ex"]) <= 400:
            nxt = dict(ex=c["ex"], pay=pay, source=c["source"])
    if lag is None:  # Nasdaq 이력에 지급일이 있으면 최근 간격의 중앙값
        gaps = sorted(days_between(r["pay"], r["ex"]) for r in divs[-12:] if r.get("pay") and r["pay"] >= r["ex"])
        lag = gaps[len(gaps) // 2] if gaps else None
    return nxt, lag


def fetch_info(sym):
    i = yf.Ticker(sym).info or {}
    def num(k):
        v = i.get(k)
        return v if isinstance(v, (int, float)) else None
    exp = num("netExpenseRatio")
    if exp is None and num("annualReportExpenseRatio") is not None:
        exp = num("annualReportExpenseRatio") * 100
    exd = num("exDividendDate")
    return dict(
        name=i.get("longName") or i.get("shortName") or sym,
        type=i.get("quoteType") or "",
        currency=i.get("currency") or "USD",
        expenseRatio=exp, aum=num("totalAssets"), nav=num("navPrice"), marketCap=num("marketCap"),
        payoutRatio=num("payoutRatio"), sector=i.get("sector"), industry=i.get("industry"),
        category=i.get("category"), family=i.get("fundFamily"),
        exDividendDate=dt.datetime.fromtimestamp(exd, dt.timezone.utc).date().isoformat() if exd else None,
    )


def fetch_fund(sym):
    fd = yf.Ticker(sym).funds_data
    top = []
    th = fd.top_holdings
    if th is not None and len(th):
        for symbol, row in th.iterrows():
            w = float(row.get("Holding Percent", 0) or 0) * 100
            top.append(dict(symbol=str(symbol), name=str(row.get("Name", symbol)), weight=round(w, 4)))
    sectors = {k: round(float(v) * 100, 4) for k, v in (fd.sector_weightings or {}).items() if v}
    assets = {k: round(float(v) * 100, 4) for k, v in (fd.asset_classes or {}).items() if v}
    if not top and not sectors:
        raise RuntimeError("보유종목·섹터 자료 없음")
    return dict(top=top, sectors=sectors, assets=assets)


def collect(sym, since, fx, today, completed=None, *, diagnostics=None):
    if completed is None:
        completed = completed_us_equity_sessions(since, dt.datetime.now(dt.timezone.utc))
    notes = []
    initial = {}
    attempts = [initial]
    if diagnostics is not None:
        diagnostics["priceAttempts"] = attempts
    prices, ydivs, splits, skipped = fetch_history(sym, since, completed, diagnostics=initial)
    initial.update(price_freshness(prices, completed))
    if not initial["fresh"]:
        # One retry with explicit exclusive end; never splice adjusted prices
        # across provider snapshots or replace verified dates with fewer rows.
        retry = {}
        attempts.append(retry)
        end = (dt.datetime.now(dt.timezone.utc).astimezone(NEW_YORK).date() + dt.timedelta(days=1)).isoformat()
        retry["requestedEnd"] = end
        try:
            candidate = fetch_history(sym, since, completed, diagnostics=retry, end=end)
            retry.update(price_freshness(candidate[0], completed))
            retry["selected"] = {r[0] for r in prices} < {r[0] for r in candidate[0]}
            if retry["selected"]:
                prices, ydivs, splits, skipped = candidate
        except Exception as e:
            retry["error"] = f"{type(e).__name__}: {e}"
            notes.append("종가 재조회 실패: " + retry["error"])
    initial["selected"] = not any(a.get("selected") for a in attempts[1:])
    if skipped:
        notes.append(f"정규장 마감 미확인 가격 {len(skipped)}일 제외(마지막 {skipped[-1]})")
    try:
        info = fetch_info(sym)
    except Exception as e:  # noqa: BLE001
        info, _ = dict(name=sym, type="", currency="USD"), notes.append(f"종목 정보 실패: {e}")
    is_etf = (info.get("type") or "").upper() in ("ETF", "MUTUALFUND")
    ndivs, nerr, nsum = fetch_nasdaq_dividends(sym, ["etf", "stocks"] if is_etf or not info.get("type") else ["stocks", "etf"])
    if nerr:
        notes.append("Nasdaq.com에 지급일 이력이 없어(나스닥 상장 종목만 제공) 최근 배당락일→지급일 간격으로 지급일을 추정")
    divs = attach_close_fx(merge_dividends(ydivs, ndivs, splits, since), prices, fx, today)
    try:
        ycal = fetch_calendar(sym)
    except Exception as e:  # noqa: BLE001
        ycal, _ = {}, notes.append(f"Yahoo 일정 실패: {e}")
    nxt, lag = pick_schedule([nsum, ycal], divs)
    holdings = None
    if is_etf:
        try:
            holdings = fetch_fund(sym)
        except Exception as e:  # noqa: BLE001
            notes.append(f"보유종목 실패: {e}")
    return dict(symbol=sym, name=info.get("name") or sym, type=(info.get("type") or "").upper(), asOf=prices[-1][0],
                info=info, splits=splits, next=nxt, payLag=lag, dividends=divs, prices=prices, holdings=holdings), notes


def main():
    cfg = json.loads((ROOT / "tickers.json").read_text(encoding="utf-8"))
    since = cfg.get("since", "2006-01-01")
    tickers = [str(t).strip().upper() for t in cfg.get("tickers", []) if str(t).strip()]
    bench = [str(t).strip().upper() for t in cfg.get("benchmarks", []) if str(t).strip()]
    every = list(dict.fromkeys(tickers + bench))
    # Freeze eligibility before fetching any prices, even if the job crosses the close.
    observed_at = dt.datetime.now(dt.timezone.utc)
    today = observed_at.astimezone(KST).date().isoformat()
    completed = completed_us_equity_sessions(since, observed_at)
    TDIR.mkdir(parents=True, exist_ok=True)

    fx = {}
    try:
        h = yf.Ticker("KRW=X").history(start=since, auto_adjust=False)
        fx = {iso(d): round(float(v), 2) for d, v in h["Close"].items() if v == v and 500 < v < 3000}
    except Exception as e:  # noqa: BLE001
        print("환율 실패:", e)

    log, entries, changed = {}, [], []
    expected = max(completed, default=None)
    for sym in every:
        dst = TDIR / f"{sym}.json"
        old = json.loads(dst.read_text(encoding="utf-8")) if dst.exists() else None
        diagnostics = {}
        try:
            new, notes = collect(sym, since, fx, today, completed, diagnostics=diagnostics)
            if old:
                check_price_regression(old["prices"], new["prices"], completed)
                if len(new["dividends"]) < len(old["dividends"]) - 1:
                    raise RuntimeError(f"배당 이력이 줄어듦({len(old['dividends'])}→{len(new['dividends'])})")
                if new["holdings"] is None and old.get("holdings"):
                    new["holdings"] = old["holdings"]
            if new != old:
                dst.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
                changed.append(sym)
            log[sym] = dict(ok=True, rows=len(new["prices"]), dividends=len(new["dividends"]), notes=notes)
            cur = new
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            log[sym] = dict(ok=False, error=f"{type(e).__name__}: {e}")
            cur = old
        freshness = price_freshness(cur["prices"] if cur else [], completed)
        log[sym].update(freshness, **diagnostics)
        log[sym]["priceStatus"] = ("error" if not log[sym]["ok"] else
                                  "fresh" if freshness["fresh"] else "stale")
        if cur:
            entries.append(dict(symbol=sym, name=cur["name"], type=cur["type"], asOf=cur["asOf"],
                                priceStatus=log[sym]["priceStatus"], listed=sym in tickers))
        print(sym, json.dumps(log[sym], ensure_ascii=False))
        time.sleep(1.5)

    idx_path = DATA / "index.json"
    old_idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else {}
    idx = dict(updated=old_idx.get("updated"), checked=today, checkedAt=observed_at.isoformat(), expectedAsOf=expected,
               since=since, fxSource="Yahoo Finance KRW=X 종가" if fx else None,
               tickers=[e for e in entries if e["listed"]], extra=[e for e in entries if not e["listed"]],
               benchmarks=[b for b in bench if any(e["symbol"] == b for e in entries)], log=log)
    if changed or not idx["updated"]:
        idx["updated"] = today
    for e in idx["tickers"] + idx["extra"]:
        e.pop("listed", None)
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("바뀐 종목:", ", ".join(changed) or "없음")
    incomplete = [sym for sym, v in log.items() if not (v["ok"] and v["fresh"])]
    if incomplete:
        print(f"::warning::가격 갱신 미완료({expected} 기준): {', '.join(incomplete)}")
    # Workflow commits any usable data even if the collector exits nonzero.
    return 0 if log and not incomplete else 1


if __name__ == "__main__":
    sys.exit(main())
