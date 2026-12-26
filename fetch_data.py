"""
Pulls daily data from NSE's public archives and stores it in SQLite.

Run this once a day after market close (e.g. via Windows Task Scheduler,
same pattern as your NSEBand pipeline).

NSE quirks handled here:
  - archives.nseindia.com wants a browser-like User-Agent, or it 403s.
  - You generally need to hit the homepage first to pick up cookies before
    the archive endpoints will serve you.
  - Weekends/holidays have no file -> we just skip those dates quietly.

NOTE: NSE occasionally renames/moves these files. If a sector's constituent
list starts 404ing, check config.py -> SECTORS and update the filename.
"""
import csv
import io
import time
import datetime as dt
import requests
import pandas as pd

from config import NSE_BASE, SECTORS, INDEX_HISTORY_DAYS, STOCK_HISTORY_DAYS, TOTAL_MARKET_URL, NIFTY500_INDUSTRY_URL, MIDSMALL_INDEX, SMALLCAP_INDEX, CIRCUIT_BANDS_URL
from db import get_conn, init_db

# Extra dates to fetch even if weekend/holiday-looking; set via --dates=YYYY-MM-DD,...
MANUAL_DATES: set = set()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,*/*",
}


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    # NOTE: no longer priming via www.nseindia.com's homepage first. Live
    # testing showed archives.nseindia.com issues its own _abck/bm_sz
    # cookies on the very first request and works fine unprimed -- while
    # the homepage is on the much more aggressively Akamai-protected main
    # site, and if THAT request gets soft-blocked/challenged, the
    # resulting cookie rides along on every later archives request in
    # this session and can get them silently rejected too, even though a
    # fresh unprimed request would have worked. If this ever needs
    # priming again, prime against archives.nseindia.com itself, not
    # www.nseindia.com.
    return s


def trading_days_back(n: int):
    """Yield the last n calendar days (we filter out weekends; NSE holidays
    just come back as failed downloads and get skipped)."""
    d = dt.date.today()
    days = []
    while len(days) < n:
        # Mon-Fri, plus any dates passed manually via --dates= (e.g. Muhurat)
        if d.weekday() < 5 or d in MANUAL_DATES:
            days.append(d)
        d -= dt.timedelta(days=1)
    return days


def _fetch_csv(session: requests.Session, url: str, timeout: int, label: str) -> pd.DataFrame | None:
    """Shared fetch+parse with a visible reason on failure -- previously
    fetch_index_file/fetch_bhavcopy returned None on ANY failure (bad
    status, empty body, bad parse) and the caller just counted it as
    'missed', with no way to tell a genuine holiday apart from a block or
    a schema change. Now prints exactly which one it was."""
    try:
        r = session.get(url, timeout=timeout)
    except requests.RequestException as e:
        print(f"  [miss] {label}: request failed -- {e}")
        return None
    if r.status_code != 200:
        preview = (r.text or "")[:150].replace("\n", " ")
        print(f"  [miss] {label}: status={r.status_code}, preview={preview!r}")
        return None
    if not r.text.strip():
        print(f"  [miss] {label}: status=200 but empty body (likely a holiday)")
        return None
    try:
        df = pd.read_csv(io.StringIO(r.text))
    except Exception as e:
        preview = r.text[:150].replace("\n", " ")
        print(f"  [miss] {label}: status=200 but couldn't parse as CSV -- {e} -- preview={preview!r}")
        return None
    df.columns = [c.strip() for c in df.columns]
    return df


def _validate_file_date(df: pd.DataFrame, expected_date: dt.date, label: str) -> bool:
    """Cross-checks a fetched file's OWN date column against the date we
    requested it for, before the caller stores anything under that date's
    key.

    Added after a real incident: on a trading holiday, NSE's archive
    served a 200 with parseable CSV content for that day's bhavcopy URL,
    which the old code accepted at face value and stored under the
    REQUESTED date (`ds = date.isoformat()`) -- not anything read back out
    of the file itself. That silently created a phantom trading day in
    stock_prices, which then never got revisited (already-fetched dates
    are skipped on future runs), corrupting EMA/breadth history and
    making the 'as of' date on every stock-level tab (Industry Analytics/
    Scanner/Market Breadth/Top Gainers) disagree with the Sectors tab,
    whose date comes from the separate index_prices table.

    Returns True only if the file's own date column genuinely contains
    the requested date. If no date column can be found at all, this fails
    OPEN (returns True) rather than turning every future schema change
    into a mass outage -- but prints a warning either way so a silent
    schema drift doesn't go unnoticed."""
    date_col = next((c for c in df.columns if "date" in c.lower()), None)
    if date_col is None:
        print(f"  [warn] {label}: no date column found to cross-check against "
              f"{expected_date.isoformat()} (columns: {list(df.columns)}) -- "
              f"proceeding without this safety check.")
        return True
    parsed = pd.to_datetime(df[date_col], dayfirst=True, errors="coerce").dropna()
    found = sorted({d for d in parsed.dt.date})
    if expected_date in found:
        return True
    found_str = ", ".join(d.isoformat() for d in found) or "no parseable dates"
    print(f"  [miss] {label}: status=200, parsed OK, but the file's own date "
          f"column doesn't contain the requested date {expected_date.isoformat()} "
          f"(found: {found_str}) -- likely a stale/cached NSE response (e.g. a "
          f"holiday serving a previous day's file under today's URL). Treating "
          f"as unavailable rather than storing it under the wrong date.")
    return False


def _log_fetch_event(conn, date: str, status: str, detail: str):
    conn.execute(
        "INSERT INTO fetch_log (run_at, date, status, detail) VALUES (?, ?, ?, ?)",
        (dt.datetime.now().isoformat(), date, status, detail),
    )


def fetch_index_file(session: requests.Session, date: dt.date) -> pd.DataFrame | None:
    fname = f"ind_close_all_{date.strftime('%d%m%Y')}.csv"
    url = f"{NSE_BASE}/content/indices/{fname}"
    return _fetch_csv(session, url, timeout=15, label=f"index {date.isoformat()}")


def fetch_bhavcopy(session: requests.Session, date: dt.date) -> pd.DataFrame | None:
    fname = f"sec_bhavdata_full_{date.strftime('%d%m%Y')}.csv"
    url = f"{NSE_BASE}/products/content/{fname}"
    return _fetch_csv(session, url, timeout=20, label=f"bhavcopy {date.isoformat()}")


def fetch_constituents(session: requests.Session, list_url: str) -> list[str]:
    r = session.get(list_url, timeout=15)
    if r.status_code != 200:
        print(f"  [warn] constituent list not found: {list_url} ({r.status_code})")
        return []
    try:
        df = pd.read_csv(io.StringIO(r.text))
    except Exception:
        return []
    symbol_col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
    if not symbol_col:
        return []
    return df[symbol_col].dropna().astype(str).str.strip().tolist()


def update_constituents(force: bool = False):
    """Fetches each sector's constituent list -- but only for sectors that
    don't already have one, unless force=True. Per-sector check, not a
    single global 'does the table have any rows' flag: that global-flag
    version was a real bug (found via live testing) -- once your first
    sectors populated this table, the whole function stopped running
    forever, silently starving any NEW sector added to config.py later of
    its constituent list (breadth/stock-detail then show empty for that
    sector, even though its index-level price data backfills fine). Same
    fix pattern as the index_prices brand-new-index backfill above."""
    print("Refreshing sector constituent lists...")
    session = make_session()
    with get_conn() as conn:
        for sector_name, (_, list_url) in SECTORS.items():
            if not force:
                existing = conn.execute(
                    "SELECT COUNT(*) FROM sector_constituents WHERE sector = ?", (sector_name,)
                ).fetchone()[0]
                if existing > 0:
                    continue
            symbols = fetch_constituents(session, list_url)
            if not symbols:
                continue
            conn.execute("DELETE FROM sector_constituents WHERE sector = ?", (sector_name,))
            conn.executemany(
                "INSERT OR IGNORE INTO sector_constituents (symbol, sector) VALUES (?, ?)",
                [(sym, sector_name) for sym in symbols],
            )
            print(f"  {sector_name}: {len(symbols)} symbols")


def update_total_market():
    """NO LONGER CALLED by default (see run_daily_update). This was used to
    widen Sector breadth beyond the narrow official index constituents --
    reverted at your request, since 'All Industries' now covers the
    broader picture properly via screener.in classification instead.
    Kept here in case you want to bring widening back for Sectors later."""
    print("Refreshing Total Market industry classifications...")
    session = make_session()
    r = session.get(TOTAL_MARKET_URL, timeout=20)
    if r.status_code != 200:
        print(f"  [warn] Total Market list not found ({r.status_code})")
        return
    try:
        df = pd.read_csv(io.StringIO(r.text))
    except Exception as e:
        print(f"  [warn] couldn't parse Total Market list: {e}")
        return
    df.columns = [c.strip() for c in df.columns]
    sym_col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
    ind_col = next((c for c in df.columns if "industry" in c.lower()), None)
    if not sym_col or not ind_col:
        print(f"  [warn] unexpected columns: {list(df.columns)}")
        return
    rows = [
        (str(r[sym_col]).strip(), str(r[ind_col]).strip())
        for _, r in df.iterrows()
        if pd.notna(r[sym_col]) and pd.notna(r[ind_col])
    ]
    with get_conn() as conn:
        conn.execute("DELETE FROM total_market_constituents")
        conn.executemany(
            "INSERT OR REPLACE INTO total_market_constituents (symbol, industry) VALUES (?, ?)",
            rows,
        )
    print(f"  {len(rows)} stocks classified across {df[ind_col].nunique()} industries")


def update_nifty500_industries():
    """Populates basic_industry_map from NSE's Nifty 500 constituent list --
    a plain CSV (not behind Akamai, unlike the quote API).

    CORRECTED: this file's Industry column turned out to be the SAME
    22-category scheme as the Total Market file (confirmed via live data --
    NSE apparently retired the older, finer classification scheme at this
    URL sometime before Nov 2024). So this does NOT give finer-than-sector
    detail -- it's a reasonable ~500-stock fallback so the 'All Industries'
    tab has something to show, but it won't be meaningfully different from
    the widened Sectors tab. classify_industries_playwright.py is what
    actually gets you real, finer categories -- see that file."""
    print("Refreshing Nifty 500 industry classifications (coarse fallback)...")
    session = make_session()
    r = session.get(NIFTY500_INDUSTRY_URL, timeout=20)
    if r.status_code != 200:
        print(f"  [warn] Nifty 500 list not found ({r.status_code})")
        return
    try:
        df = pd.read_csv(io.StringIO(r.text))
    except Exception as e:
        print(f"  [warn] couldn't parse Nifty 500 list: {e}")
        return
    df.columns = [c.strip() for c in df.columns]
    sym_col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
    ind_col = next((c for c in df.columns if "industry" in c.lower()), None)
    name_col = next((c for c in df.columns if "company" in c.lower() and "name" in c.lower()), None)
    if not sym_col or not ind_col:
        print(f"  [warn] unexpected columns: {list(df.columns)}")
        return
    rows = [
        (
            str(r[sym_col]).strip(),
            str(r[ind_col]).strip(),
            str(r[name_col]).strip() if name_col else None,
            dt.datetime.now().isoformat(),
        )
        for _, r in df.iterrows()
        if pd.notna(r[sym_col]) and pd.notna(r[ind_col])
    ]
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO basic_industry_map (symbol, basic_industry, company_name, classified_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(symbol) DO UPDATE SET
                 basic_industry=excluded.basic_industry,
                 company_name=excluded.company_name,
                 classified_at=excluded.classified_at""",
            rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO classification_meta (key, value) VALUES ('basic_industry_source', 'csv_coarse_22cat')"
        )
    print(f"  {len(rows)} stocks classified across {df[ind_col].nunique()} categories "
          f"(coarse -- same scheme as sector widening, not finer)")


def update_listing_dates():
    """Populates basic_industry_map.listing_date from NSE's own public IPO
    record (api/public-past-issues) -- for the Scanner's 'listed in the
    last N months' filter.

    THIRD AND FINAL reversal on the source, this time backed by hard
    evidence rather than a preference:

    EQUITY_L.csv's "DATE OF LISTING" (v1 and v3) was abandoned for good --
    hand-inspecting the actual database showed 145 symbols sharing the
    exact date 2026-08-17 and 101 sharing 2026-04-20 (58% of all "recent"
    listings on just two dates), including companies like Goodyear India,
    Novartis India, and Andrew Yule & Co (150+ years old). This is NSE
    doing some kind of bulk metadata refresh on that file and stamping
    the refresh date into "DATE OF LISTING" for a large fraction of
    long-established companies -- not a filtering problem, a fundamental
    reliability problem with that field. No SERIES filter fixes this.

    public-past-issues, by contrast, was hand-verified clean: every date
    in it traces to a real ipoStartDate/ipoEndDate/issuePrice subscription
    window. Its only known limitations: doesn't carry demerger-created
    listings (TMCV, VAML, etc. -- they never do a subscription, so they
    correctly don't appear here) and has some coverage gaps for specific
    mainboard IPOs (confirmed absent: Tata Capital's actual equity
    listing). Both accepted as known trade-offs for a source that's
    actually trustworthy on dates, which EQUITY_L.csv is not.

    EQ/BE/SME confirmed (debug_ipo_types.py, full type breakdown of all
    1429 records) as the genuine-equity types -- SME is the majority
    (766 records) and was originally missed. IV/RR (InvIT/REIT units)
    and the ~25 DEBT/NCD-adjacent codes are deliberately excluded.

    Confirmed live: the homepage priming request 403s but this specific
    endpoint returns 200 anyway -- unlike quote-equity, which stayed
    hard-blocked even through a real browser. No session priming here.

    Resolves NSE's ticker reuse (e.g. an unrelated 2017 company and a
    real Nov 2025 IPO both traded as "BETA") by keeping whichever listing
    is most recent per symbol, rather than whatever order the API
    happens to return them in."""
    print("Refreshing listing dates from NSE's public IPO record...")
    session = requests.Session()
    session.headers.update({
        "User-Agent": HEADERS["User-Agent"],
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
    })
    try:
        r = session.get("https://www.nseindia.com/api/public-past-issues", timeout=20)
    except Exception as e:
        print(f"  [warn] request failed: {e}")
        return
    if r.status_code != 200:
        print(f"  [warn] public-past-issues not reachable ({r.status_code}) -- "
              f"leaving existing listing_date data untouched.")
        return
    try:
        records = r.json()
    except ValueError as e:
        print(f"  [warn] couldn't parse response as JSON: {e}")
        return

    EQUITY_SECURITY_TYPES = {"EQ", "BE", "SME"}

    best_by_symbol = {}
    skipped_non_equity = 0
    for rec in records:
        symbol = (rec.get("symbol") or "").strip()
        raw_date = rec.get("listingDate")
        if not symbol or not raw_date or raw_date == "-":
            continue  # "-" = not yet listed (still in the upcoming/open window)
        if rec.get("securityType") not in EQUITY_SECURITY_TYPES:
            skipped_non_equity += 1
            continue
        parsed = pd.to_datetime(raw_date, dayfirst=True, errors="coerce")
        if pd.isna(parsed):
            continue
        if symbol not in best_by_symbol or parsed > best_by_symbol[symbol][0]:
            best_by_symbol[symbol] = (parsed, parsed.date().isoformat())

    rows = [(symbol, iso_date) for symbol, (_, iso_date) in best_by_symbol.items()]
    print(f"  ({skipped_non_equity} non-equity records skipped)")

    if not rows:
        print("  [warn] parsed zero valid IPO listing dates -- not touching "
              "existing data, something's likely wrong with the response shape.")
        return

    with get_conn() as conn:
        # Clear first -- a symbol previously marked via the EQUITY_L.csv
        # pass needs a clean slate too, or its stale (possibly bulk-
        # placeholder) date would linger untouched.
        conn.execute("UPDATE basic_industry_map SET listing_date = NULL")
        # basic_industry is NOT NULL on this table -- a symbol that
        # classify_via_screener.py hasn't classified yet doesn't have a
        # row here at all, and inserting listing_date alone for it would
        # violate that constraint. Skip those for now; this function
        # re-runs daily, so they pick up their listing_date automatically
        # once classified -- no separate backfill needed.
        known_symbols = {row[0] for row in conn.execute("SELECT symbol FROM basic_industry_map").fetchall()}
        rows = [row for row in rows if row[0] in known_symbols]
        if not rows:
            print("  [warn] none of the parsed IPO symbols are classified yet -- "
                  "listing_date cleared for everyone, nothing to repopulate this run.")
            return
        conn.executemany(
            "UPDATE basic_industry_map SET listing_date = ? WHERE symbol = ?",
            [(listing_date, symbol) for symbol, listing_date in rows],
        )
    print(f"  {len(rows)} symbols with a genuine IPO listing date "
          f"({len(records) - len(rows)} skipped -- not yet listed, unclassified, or unparseable)")


def _parse_symbol_changes(text):
    """new symbol -> latest change date. Columns: name, old, new, date."""
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 4:
            continue
        d = pd.to_datetime(row[3].strip(), format="%d-%b-%Y", errors="coerce")
        new = row[2].strip()
        if new and not pd.isna(d):
            out[new] = max(d.date().isoformat(), out.get(new, ""))
    return out


def _parse_equity_list(text):
    """symbol -> NSE's "DATE OF LISTING" (only used to reject a guess)."""
    out = {}
    for row in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        d = pd.to_datetime(row.get("DATE OF LISTING"), format="%d-%b-%Y", errors="coerce")
        if row.get("SYMBOL") and not pd.isna(d):
            out[row["SYMBOL"]] = d.date().isoformat()
    return out


NSE_REFERENCE_FILES = {
    # kind: (url, parser, fewest rows we accept as a complete file)
    "symbol_change": ("https://archives.nseindia.com/content/equities/symbolchange.csv",
                      _parse_symbol_changes, 100),
    "equity_list": ("https://archives.nseindia.com/content/equities/EQUITY_L.csv",
                    _parse_equity_list, 1000),
}


def update_nse_reference():
    """Saves NSE's symbol-change and equity lists. A failed or short
    download keeps the previous copy and never stops the run."""
    failed = []
    session = make_session()
    for kind, (url, parse, min_rows) in NSE_REFERENCE_FILES.items():
        try:
            r = session.get(url, timeout=30)
            r.raise_for_status()
            data = parse(r.content.decode("utf-8", errors="replace"))
            if len(data) < min_rows:
                raise ValueError(f"only {len(data)} usable rows")
            with get_conn() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS nse_reference "
                             "(kind TEXT, symbol TEXT, date TEXT, PRIMARY KEY (kind, symbol))")
                conn.execute("DELETE FROM nse_reference WHERE kind = ?", (kind,))
                conn.executemany("INSERT INTO nse_reference VALUES (?, ?, ?)",
                                 [(kind, s, d) for s, d in data.items()])
            print(f"  {kind}: {len(data)} symbols saved")
        except Exception as e:
            print(f"  [warn] {kind} not refreshed, keeping last copy: {e}")
            failed.append(kind)
    if failed:
        with open("nse_ref_warning.txt", "w") as f:
            f.write(", ".join(failed))


def update_index_prices():
    print(f"Fetching index history ({INDEX_HISTORY_DAYS} days)...")
    session = make_session()
    wanted = {v[0] for v in SECTORS.values()} | {"NIFTY 50", MIDSMALL_INDEX, SMALLCAP_INDEX}
    got, missed = 0, 0
    with get_conn() as conn:
        # If any wanted index has zero rows so far (e.g. just added to
        # config), the normal per-date skip below would mean it only
        # starts accumulating from today -- ema_block() needs 25+ days
        # before showing anything, 200+ for the 200 EMA. So: force a full
        # backfill this run whenever that's the case. INSERT OR REPLACE
        # makes re-fetching already-stored dates harmless, just slower.
        rows_per_index = {
            name: conn.execute(
                "SELECT COUNT(*) FROM index_prices WHERE sector = ?", (name,)
            ).fetchone()[0]
            for name in wanted
        }
        brand_new = [name for name, n in rows_per_index.items() if n == 0]
        if brand_new:
            print(f"  new index(es) with no history yet: {brand_new} -- doing a full backfill this run")
            existing_dates = set()
        else:
            # A date counts as "already fetched" only if EVERY wanted index
            # has a row for it. Previously ANY row for the date was enough,
            # so if NSE's index-close file was incomplete when first
            # fetched (some indices missing), those indices never got that
            # date back -- the date was skipped forever. Only recent dates
            # are re-checked (older gaps are left alone to keep runs fast);
            # re-fetching is harmless because the insert below replaces.
            recheck_from = (dt.date.today() - dt.timedelta(days=10)).isoformat()
            ph = ",".join("?" * len(wanted))
            existing_dates = {
                row[0] for row in conn.execute(
                    f"SELECT date FROM index_prices WHERE sector IN ({ph}) "
                    f"GROUP BY date HAVING COUNT(DISTINCT sector) >= ? OR date < ?",
                    (*wanted, len(wanted), recheck_from),
                ).fetchall()
            }
        for date in trading_days_back(INDEX_HISTORY_DAYS):
            ds = date.isoformat()
            if ds in existing_dates and date not in MANUAL_DATES:
                continue
            df = fetch_index_file(session, date)
            if df is None:
                missed += 1
                continue
            if not _validate_file_date(df, date, label=f"index {ds}"):
                missed += 1
                _log_fetch_event(conn, ds, "date_mismatch",
                                  "index file content's own date didn't match the requested date -- rejected, not stored")
                continue
            name_col = next((c for c in df.columns if "index" in c.lower() and "name" in c.lower()), None)
            close_col = next((c for c in df.columns if c.strip().lower() == "closing index value"), None)
            if not name_col or not close_col:
                missed += 1
                continue
            rows = []
            for _, r in df.iterrows():
                idx_name = str(r[name_col]).strip().upper()
                if idx_name in wanted:
                    try:
                        rows.append((idx_name, ds, float(r[close_col])))
                    except (ValueError, TypeError):
                        continue
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO index_prices (sector, date, close) VALUES (?, ?, ?)",
                    rows,
                )
                got += 1
            time.sleep(0.3)
    print(f"  index files parsed: {got}, missed/holidays: {missed}")


def update_stock_prices(refetch_days: int = 0):
    """Stores EVERY EQ/BE-series stock's daily close/high/low/volume, not
    just the ones in your tracked sectors -- this is what makes the
    basic-industry view AND the stock scanner possible.

    'existing_dates' only counts dates where volume IS NOT NULL -- so any
    date stored back when this only saved 'close' (before high/low/volume
    were added) looks unfetched and gets pulled again automatically here,
    filling in the full row via INSERT OR REPLACE. Self-healing, no
    separate backfill script needed -- same trick update_index_prices()
    already uses for brand-new indices.

    That self-healing check is per-DATE, not per-symbol though -- so it
    can't catch a symbol that was silently dropped on dates where OTHER
    stocks succeeded (e.g. BE-series rows before the EQ-only filter was
    fixed). refetch_days re-checks the last N calendar days regardless of
    whether they're already marked done, so a fix like the EQ->EQ/BE
    change actually gets applied retroactively instead of only affecting
    fetches going forward.
    """
    print(f"Fetching stock bhavcopy history ({STOCK_HISTORY_DAYS} days, full universe)...")
    if refetch_days > 0:
        print(f"  --refetch-days={refetch_days}: re-checking the last {refetch_days} days "
              f"even if already marked fetched (use this after a fix that changes which "
              f"rows get kept, so it applies retroactively, not just to future runs).")
    session = make_session()
    refetch_cutoff = None
    if refetch_days > 0:
        refetch_cutoff = (dt.date.today() - dt.timedelta(days=refetch_days)).isoformat()
    with get_conn() as conn:
        existing_dates = {
            row[0] for row in conn.execute(
                "SELECT DISTINCT date FROM stock_prices WHERE volume IS NOT NULL"
            ).fetchall()
        }
        got, missed, total_rows = 0, 0, 0
        for date in trading_days_back(STOCK_HISTORY_DAYS):
            ds = date.isoformat()
            if ds in existing_dates and date not in MANUAL_DATES and not (refetch_cutoff and ds >= refetch_cutoff):
                continue
            df = fetch_bhavcopy(session, date)
            if df is None:
                missed += 1
                continue
            if not _validate_file_date(df, date, label=f"bhavcopy {ds}"):
                missed += 1
                _log_fetch_event(conn, ds, "date_mismatch",
                                  "bhavcopy content's own date didn't match the requested date -- rejected, not stored")
                continue
            sym_col = next((c for c in df.columns if c.strip().upper() == "SYMBOL"), None)
            close_col = next((c for c in df.columns if c.strip().upper() == "CLOSE_PRICE"), None)
            high_col = next((c for c in df.columns if c.strip().upper() == "HIGH_PRICE"), None)
            low_col = next((c for c in df.columns if c.strip().upper() == "LOW_PRICE"), None)
            vol_col = next((c for c in df.columns if c.strip().upper() == "TTL_TRD_QNTY"), None)
            series_col = next((c for c in df.columns if c.strip().upper() == "SERIES"), None)
            if not sym_col or not close_col:
                missed += 1
                continue
            rows = []
            for _, r in df.iterrows():
                # EQ is normal settlement; BE and BZ are NSE's Trade-to-
                # Trade series -- triggered when a stock gets flagged
                # under ASM (Additional Surveillance Measure) for an
                # unusually sharp price move (BZ additionally bars F&O
                # trading on the stock, a stricter tier of the same
                # thing). Still real, actively traded, non-delisted
                # companies -- e.g. MTARTECH after its ~400% one-year
                # run. EQ-only was silently dropping every row for any
                # stock flagged this way, which looked identical to
                # "delisted" downstream even though nothing was actually
                # wrong with the company. Deliberately NOT including SM/
                # ST/SZ (NSE Emerge/SME platform) here -- that's a
                # genuinely different market segment (own lot sizes,
                # liquidity, disclosure norms), not a dropped-row bug.
                if series_col and str(r[series_col]).strip().upper() not in ("EQ", "BE", "BZ"):
                    continue
                sym = str(r[sym_col]).strip()
                try:
                    close = float(r[close_col])
                except (ValueError, TypeError):
                    continue
                # high/low/volume are best-effort -- a missing/malformed
                # value on any of these shouldn't drop the whole row, since
                # close alone still feeds every EMA/breadth/RS calc that
                # already existed before this change.
                def _optional_float(col):
                    if not col:
                        return None
                    try:
                        return float(r[col])
                    except (ValueError, TypeError):
                        return None
                high = _optional_float(high_col)
                low = _optional_float(low_col)
                volume = _optional_float(vol_col)
                rows.append((sym, ds, close, high, low, volume))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO stock_prices (symbol, date, close, high, low, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
                got += 1
                total_rows += len(rows)
            time.sleep(0.3)
        # Same corporate-actions safety net as clear_price_dates.py: any
        # date this run re-fetched (refetch_cutoff onward) just got
        # overwritten with RAW, unadjusted NSE prices. Any action whose
        # ex_date falls after refetch_cutoff had potentially adjusted some
        # of those now-overwritten dates -- reset it so
        # apply_corporate_actions.py (which runs right after this in the
        # daily pipeline) picks it back up instead of skipping it as
        # already-applied.
        if refetch_cutoff:
            reset = conn.execute(
                "UPDATE corporate_actions SET applied = 0 WHERE ex_date > ? AND applied = 1",
                (refetch_cutoff,),
            ).rowcount
            if reset:
                print(f"  --refetch-days touched dates from {refetch_cutoff} onward -- "
                      f"reset {reset} corporate action(s) back to applied=0 for reprocessing.")
    print(f"  bhavcopy files parsed: {got}, missed/holidays: {missed}, rows stored: {total_rows}")


def update_circuit_bands():
    """Refreshes the circuit_bands table from NSE's own daily-updated
    'Complete List of Price Bands' file -- a full replace each run, not
    accumulated history, since only today's assignment is meaningful and
    NSE revises these periodically (a stock can move between bands, or
    drop the band entirely if it becomes F&O-eligible)."""
    print("Fetching circuit band list...")
    session = make_session()
    try:
        r = session.get(CIRCUIT_BANDS_URL, timeout=20)
    except requests.RequestException as e:
        print(f"  [miss] circuit bands: request failed -- {e}")
        return
    if r.status_code != 200 or not r.text.strip():
        preview = (r.text or "")[:150].replace("\n", " ")
        print(f"  [miss] circuit bands: status={r.status_code}, preview={preview!r}")
        return
    try:
        df = pd.read_csv(io.StringIO(r.text))
    except Exception as e:
        print(f"  [miss] circuit bands: couldn't parse as CSV -- {e}")
        return
    df.columns = [c.strip() for c in df.columns]
    sym_col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
    band_col = next((c for c in df.columns if c.strip().lower() == "band"), None)
    if not sym_col or not band_col:
        print(f"  [miss] circuit bands: expected columns not found, got {list(df.columns)}")
        return

    now = dt.datetime.now().isoformat()
    rows = []
    for _, row in df.iterrows():
        sym = str(row[sym_col]).strip()
        try:
            band = int(row[band_col])
        except (ValueError, TypeError):
            continue
        if sym:
            rows.append((sym, band, now))

    with get_conn() as conn:
        conn.execute("DELETE FROM circuit_bands")
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO circuit_bands (symbol, band, updated_at) VALUES (?, ?, ?)",
                rows,
            )
    print(f"  circuit bands: {len(rows)} symbols with an assigned band")


def check_date_consistency():
    """Compares the latest date in index_prices (what the Sectors tab's
    'as of' date comes from) against the latest date in stock_prices (what
    every other tab -- Industry Analytics/Scanner/Market Breadth/Top
    Gainers -- comes from). These are fetched from two separate NSE files
    independently, so a genuine same-day lag between them (NSE publishing
    one before the other) is expected and self-corrects on the next
    successful run -- this is a visibility/audit check, not a hard gate,
    since blocking the whole export over an expected timing gap would mean
    NO tab updates on days it happens, which is worse than the current
    'Sectors is a few hours ahead' state. Logged to fetch_log either way so
    there's a durable record of how often and how long these gaps last."""
    with get_conn() as conn:
        idx_max = conn.execute("SELECT MAX(date) FROM index_prices").fetchone()[0]
        stock_max = conn.execute("SELECT MAX(date) FROM stock_prices").fetchone()[0]
        if idx_max and stock_max and idx_max != stock_max:
            msg = (f"index_prices is current through {idx_max}, stock_prices only "
                   f"through {stock_max} -- Sectors tab will show a different "
                   f"'as of' date than Industry Analytics/Scanner/Market Breadth/"
                   f"Top Gainers until the next run catches stock_prices up.")
            print(f"\n[NOTE] {msg}")
            _log_fetch_event(conn, max(idx_max, stock_max), "date_mismatch_crosstable", msg)
        else:
            print(f"\nindex_prices and stock_prices both current through "
                  f"{idx_max or stock_max or 'n/a'} -- consistent.")


def run_daily_update(refetch_days: int = 0):
    init_db()
    with get_conn() as conn:
        has_basic_industry = conn.execute(
            "SELECT COUNT(*) FROM basic_industry_map"
        ).fetchone()[0] > 0
    # Always call this -- it's per-sector idempotent now (skips sectors
    # that already have data), so it's cheap even when nothing's new, and
    # it's what catches any newly-added sector automatically going forward.
    update_constituents()
    if not has_basic_industry:
        update_nifty500_industries()
    update_listing_dates()
    update_nse_reference()
    update_index_prices()
    update_stock_prices(refetch_days=refetch_days)
    update_circuit_bands()
    check_date_consistency()
    print("Done.")


if __name__ == "__main__":
    import sys
    refetch_days = 0
    for arg in sys.argv[1:]:
        if arg.startswith("--refetch-days="):
            refetch_days = int(arg.split("=", 1)[1])
        elif arg.startswith("--dates="):
            MANUAL_DATES.update(dt.date.fromisoformat(x.strip()) for x in arg.split("=", 1)[1].split(",") if x.strip())
    run_daily_update(refetch_days=refetch_days)
