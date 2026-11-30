"""
Robot harian Screener Saham IDX.

Langkah:
  1. Daftar SEMUA emiten IDX (situs BEI -> Yahoo screener -> tickers.txt sebagai cadangan)
  2. Harga penutupan & volume harian semua saham (Yahoo Finance)         -> data/prices.json
  3. Data fundamental (EPS, nilai buku, dividen, ROE, DER, jumlah saham) -> data/fundamentals.json
     (diperbarui seminggu sekali karena jarang berubah; PER/PBV/yield dihitung ulang
      di website memakai harga terbaru setiap hari)
  4. Broker summary harian: GRATIS dari halaman publik Indo Premier (IPOT),
     atau dari API IndexAlpha jika secret INDEXALPHA_TOKEN diisi       -> data/broker.json

Dijalankan otomatis oleh GitHub Actions. Bisa juga manual: python scripts/update.py
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
WIB = timezone(timedelta(hours=7))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}

PRICE_DAYS = 260            # hari bursa yang disimpan (±1 tahun) untuk RSI, SMA 200, uji historis & grafik
FUND_MAX_AGE_DAYS = 6       # fundamental diambil ulang jika lebih tua dari ini
FUND_BUDGET_MIN = int(os.getenv("FUND_BUDGET_MIN", "20"))      # maks menit per run untuk fundamental
BROKER_BUDGET_MIN = int(os.getenv("BROKER_BUDGET_MIN", "30"))  # maks menit per run untuk broker summary
BROKER_KEEP_DAYS = 25       # hari bursa broker summary yang disimpan
BROKER_STORE_MIN = 5e8      # simpan baris broker jika beli atau net >= Rp 500 juta
BROKER_MIN_TURNOVER = float(os.getenv("BROKER_MIN_TURNOVER", "1e9"))  # hanya saham dgn nilai transaksi >= ini
BROKER_BACKFILL = int(os.getenv("BROKER_BACKFILL", "10"))           # hari mundur saat pertama kali jalan
INDEXALPHA = "https://api.indexalpha.id"


def log(*a):
    print(*a, flush=True)


def now_wib():
    return datetime.now(WIB)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")


def clean(x):
    try:
        x = float(x)
        return None if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------------------
# 1. DAFTAR SEMUA EMITEN
# --------------------------------------------------------------------------------------
def tickers_from_idx(session) -> dict:
    """Situs resmi BEI. Bisa diblokir Cloudflare -> kembalikan {} kalau gagal."""
    urls = [
        "https://www.idx.co.id/primary/StockData/GetSecuritiesStock?start=0&length=9999&code=&sector=&board=&language=id-id",
        "https://www.idx.co.id/primary/ListedCompany/GetCompanyProfiles?start=0&length=9999",
    ]
    for url in urls:
        try:
            r = session.get(url, timeout=30, headers={**UA, "Referer": "https://www.idx.co.id/"})
            if r.status_code != 200:
                continue
            rows = r.json().get("data") or []
            out = {}
            for row in rows:
                code = (row.get("Code") or row.get("KodeEmiten") or "").strip().upper()
                name = (row.get("Name") or row.get("NamaEmiten") or "").strip()
                if 3 <= len(code) <= 5 and code.isalpha():
                    out[code] = name
            if len(out) > 300:
                log(f"  Daftar emiten dari BEI: {len(out)}")
                return out
        except Exception as e:  # noqa: BLE001
            log(f"  BEI gagal: {e}")
    return {}


def tickers_from_yahoo() -> dict:
    try:
        import yfinance as yf
        from yfinance import EquityQuery
    except Exception:  # noqa: BLE001
        return {}
    out, offset = {}, 0
    try:
        q = EquityQuery("eq", ["exchange", "JKT"])
        while offset < 3000:
            res = yf.screen(q, offset=offset, size=250)
            quotes = res.get("quotes", []) if isinstance(res, dict) else []
            if not quotes:
                break
            for qt in quotes:
                sym = qt.get("symbol", "")
                if sym.endswith(".JK"):
                    out[sym[:-3]] = qt.get("longName") or qt.get("shortName") or ""
            offset += len(quotes)
            if len(quotes) < 250:
                break
    except Exception as e:  # noqa: BLE001
        log(f"  Yahoo screener gagal: {e}")
    if out:
        log(f"  Daftar emiten dari Yahoo: {len(out)}")
    return out


def tickers_from_file() -> dict:
    out = {}
    f = ROOT / "tickers.txt"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            t = line.split("#")[0].strip().upper()
            if t:
                out[t] = ""
    return out


def get_universe(session) -> dict:
    log("1) Daftar emiten…")
    uni = tickers_from_idx(session) or tickers_from_yahoo()
    prev = read_json(DATA / "universe.json", {}).get("tickers", {})
    if not uni and prev:
        log(f"  Pakai daftar tersimpan: {len(prev)}")
        uni = dict(prev)
    for k, v in tickers_from_file().items():   # tickers.txt selalu ikut
        uni.setdefault(k, v)
    write_json(DATA / "universe.json", {"updated": now_wib().strftime("%Y-%m-%d"), "tickers": dict(sorted(uni.items()))})
    log(f"  Total dipantau: {len(uni)} saham")
    return uni


# --------------------------------------------------------------------------------------
# 2. HARGA
# --------------------------------------------------------------------------------------
HL = {}   # kode -> {tanggal: (tertinggi, terendah)}, untuk Stochastic -> data/hl.json


def fetch_chart(session, code, rng="1y"):
    for attempt in range(2):
        host = "query1" if attempt % 2 == 0 else "query2"
        try:
            r = session.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{code}.JK",
                            params={"range": rng, "interval": "1d"}, timeout=20)
            if r.status_code == 429:
                time.sleep(3)
                continue
            if r.status_code != 200:
                return code, {}
            res = r.json()["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            out = {}
            hi_l, lo_l = q.get("high") or [], q.get("low") or []
            for n, (t, c, v) in enumerate(zip(res.get("timestamp") or [], q.get("close") or [], q.get("volume") or [])):
                c = clean(c)
                if c is None:
                    continue
                d = datetime.fromtimestamp(t, WIB).strftime("%Y-%m-%d")
                out[d] = (round(c, 2), int(clean(v) or 0))
                h = clean(hi_l[n]) if n < len(hi_l) else None
                l = clean(lo_l[n]) if n < len(lo_l) else None
                if h is not None and l is not None:
                    HL.setdefault(code, {})[d] = (round(h, 2), round(l, 2))
            return code, out
        except Exception:  # noqa: BLE001
            time.sleep(1)
    return code, {}


def prices_yfinance(codes):
    """Cara utama: yfinance mengambil per kelompok 100 saham (cepat, tahan pembatasan Yahoo)."""
    try:
        import yfinance as yf
    except ImportError:
        return {}
    series = {}
    for k in range(0, len(codes), 100):
        chunk = codes[k:k + 100]
        for attempt in range(3):
            try:
                df = yf.download([f"{c}.JK" for c in chunk], period="1y", interval="1d", group_by="column",
                                 auto_adjust=False, threads=True, progress=False)
                break
            except Exception as e:  # noqa: BLE001
                log(f"  yfinance gagal ({e}), ulangi…")
                df = None
                time.sleep(10)
        if df is None or df.empty:
            continue
        close, vol, high, low = df["Close"], df["Volume"], df["High"], df["Low"]
        if not hasattr(close, "columns"):          # hanya 1 saham -> Series
            close, vol = close.to_frame(f"{chunk[0]}.JK"), vol.to_frame(f"{chunk[0]}.JK")
            high, low = high.to_frame(f"{chunk[0]}.JK"), low.to_frame(f"{chunk[0]}.JK")
        for col in close.columns:
            code = str(col).replace(".JK", "")
            s = {}
            for idx, c in close[col].items():
                c = clean(c)
                if c is None:
                    continue
                v = clean(vol[col].get(idx)) or 0
                s[idx.strftime("%Y-%m-%d")] = (round(c, 2), int(v))
                h, l = clean(high[col].get(idx)), clean(low[col].get(idx))
                if h is not None and l is not None:
                    HL.setdefault(code, {})[idx.strftime("%Y-%m-%d")] = (round(h, 2), round(l, 2))
            if s:
                series[code] = s
        log(f"  {min(k + 100, len(codes))}/{len(codes)} (berhasil {len(series)})")
    return series


def save_hl(dates, close):
    """Harga tertinggi/terendah harian (untuk Stochastic). Hari lama dipertahankan dari file sebelumnya."""
    try:
        old = read_json(DATA / "hl.json", {})
        od = old.get("dates") or []
        oh, ol = old.get("high") or {}, old.get("low") or {}
        high, low = {}, {}
        for c in close:
            m = dict(HL.get(c, {}))
            for i, d in enumerate(od):
                if d not in m and i < len(oh.get(c, [])) and oh[c][i] is not None and ol.get(c, [None] * (i + 1))[i] is not None:
                    m[d] = (oh[c][i], ol[c][i])
            high[c] = [m[d][0] if d in m else None for d in dates]
            low[c] = [m[d][1] if d in m else None for d in dates]
        write_json(DATA / "hl.json", {"dates": dates, "high": high, "low": low})
        log(f"  hl.json: {sum(1 for c in high if any(x is not None for x in high[c]))} saham")
    except Exception as e:  # noqa: BLE001
        log(f"  hl.json dilewati: {e}")


def get_prices(session, codes):
    log(f"2) Harga {len(codes)} saham…")
    t0 = time.time()
    series = prices_yfinance(codes)
    missing = [c for c in codes if c not in series]
    if missing and len(missing) <= 150:           # cadangan: endpoint chart langsung, hanya untuk sisa sedikit
        log(f"  Cadangan endpoint chart untuk {len(missing)} saham…")
        with ThreadPoolExecutor(max_workers=4) as ex:
            for code, s in ex.map(lambda c: fetch_chart(session, c), missing):
                if s:
                    series[code] = s
    elif missing:
        log(f"  {len(missing)} saham tanpa data dari yfinance (dilewati agar cepat)")
    log(f"  Waktu: {int(time.time() - t0)} detik")
    failed = [c for c in codes if c not in series]
    log(f"  Berhasil {len(series)}, gagal {len(failed)}")
    if not series:
        return None
    # Gabungkan dengan data lama: hari yang sudah tersimpan tidak pernah dibuang
    # (Yahoo kadang melewatkan hari terakhir, misalnya saat diambil lewat tengah malam).
    old = read_json(DATA / "prices.json", {})
    od, oc, ov = old.get("dates") or [], old.get("close") or {}, old.get("vol") or {}
    newest = max((max(s) for s in series.values() if s), default="-")
    merged = 0
    for code, closes in oc.items():
        s = series.setdefault(code, {}) if code in codes else None
        if s is None:
            continue
        vols = ov.get(code) or [0] * len(closes)
        for i, d in enumerate(od):
            if d not in s and i < len(closes) and closes[i] is not None:
                s[d] = (closes[i], int(vols[i] or 0) if i < len(vols) else 0)
                merged += 1
    log(f"  Tanggal terbaru dari Yahoo: {newest}; {merged} nilai lama dipertahankan")
    # tanggal: hanya hari yang punya data di cukup banyak saham (hindari tanggal "nyasar")
    count = {}
    for s in series.values():
        for d in s:
            count[d] = count.get(d, 0) + 1
    min_n = max(1, len(series) // 10)
    dates = sorted(d for d, n in count.items() if n >= min_n or d in set(od))[-PRICE_DAYS:]
    close = {c: [s.get(d, (None, 0))[0] for d in dates] for c, s in sorted(series.items())}
    vol = {c: [s.get(d, (None, 0))[1] for d in dates] for c, s in sorted(series.items())}
    # nilai transaksi rata-rata 5 hari terakhir (Rp) = close * volume (Yahoo: volume dalam lembar)
    value = {}
    for c in close:
        vals = [(close[c][i] or 0) * (vol[c][i] or 0) for i in range(max(0, len(dates) - 5), len(dates))]
        value[c] = round(sum(vals) / max(1, len(vals)))
    last_val = {c: round((close[c][-1] or 0) * (vol[c][-1] or 0)) for c in close}
    payload = {"updated": now_wib().strftime("%d %b %Y %H:%M WIB"), "source": "Yahoo Finance",
               "failed": failed, "dates": dates, "close": close, "vol": vol, "value5d": value, "valueLast": last_val}
    write_json(DATA / "prices.json", payload)
    save_hl(dates, close)
    log(f"  Tersimpan: {len(close)} saham, {len(dates)} hari, terakhir {dates[-1]}")
    return payload


# --------------------------------------------------------------------------------------
# 2b. HARGA GLOBAL: saham Amerika, ETF, Crypto (untuk RSI & Stochastic lintas pasar)
# --------------------------------------------------------------------------------------
# Saham Amerika: S&P 500 + Nasdaq-100 (gabungan, tanpa duplikat). Bukan "semua" saham AS secara
# harfiah (NYSE+NASDAQ ada >6000 kode, sebagian besar tidak likuid/receh) -- ini mencakup
# praktis seluruh saham AS yang relevan dan punya volume transaksi berarti.
US_STOCKS = sorted(set("""
AAPL MSFT NVDA GOOGL GOOG AMZN META AVGO TSLA BRK-B LLY WMT JPM V MA UNH XOM ORCL COST PG
NFLX HD JNJ ABBV BAC KO CRM CVX AMD TMUS PM MRK ADBE PEP LIN ACN CSCO MCD WFC IBM NOW GE
AXP TXN PLTR ABT DIS VZ MS ISRG QCOM INTU CAT AMGN PFE NEE RTX DHR UBER BKNG T CMCSA UNP
LOW SPGI SCHW HON AMAT GS BLK ETN PGR TJX KKR BSX C SYK VRTX PANW ADP ANET BA MU GILD DE
LRCX MDT COP ADI SBUX FI MMC CB KLAC NKE SO ICE MO CI PLD WM DUK EQIX ELV CME APH SHW ZTS
PYPL CDNS TT CL AON MDLZ CTAS WELL MCK ITW CEG MCO ORLY APD EOG USB CMG PNC SNPS NXPI MAR
HCA TDG RSG FTNT MSI PSA EMR REGN AJG CSX NSC FDX ROP TGT WMB AFL CARR SLB AZO TFC PCAR
SPG MET JCI ECL DLR TRV GWW HLT GD BK PAYX AMP D URI VLO NEM O KMI PSX MPC OKE PRU KDP
HPQ IDXX CPRT ALL MNST A CTVA KHC DOW RCL VST CMI EXC KMB OTIS AME DHI YUM SRE FANG LHX
GEHC FAST BKR LEN PWR KR ODFL VRSK AEP DD EW CSGP DFS PEG HWM EA FICO ETR CBRE ROST IQV
BIIB HES ANSS VLTO MPWR EBAY TROW XEL WAB CAH ZBH MLM HPE GLW VMC CHTR TSCO EXR IR WTW ON
WEC ES MTD IT STZ RJF FITB DXCM SYY GPN ULTA HBAN TYL GRMN STE HUM CNC BALL K DOV MKC HIG
""".split()))

# ETF populer & utama (indeks, sektor, komoditas, obligasi, internasional, leveraged, dividen).
# Bukan "semua" ETF (yang terdaftar >3000, mayoritas sangat sepi transaksi) -- ini ETF yang
# paling banyak dipantau investor.
ETF_LIST = sorted(set("""
SPY VOO IVV QQQ QQQM DIA IWM VTI VT VEA VWO EFA EEM IEMG ACWI SCHX SCHD VIG VYM DGRO HDV
XLK XLF XLE XLV XLY XLP XLI XLB XLU XLC XLRE SMH SOXX IBB XBI KBE KRE ITB XHB
GLD SLV IAU GDX GDXJ USO UNG DBC DBA PDBC
TLT IEF SHY AGG BND LQD HYG JNK TIP MUB BIL SGOV
EWJ EWZ EWW EWG EWU FXI MCHI INDA EWT EWY EWA EWC RSX
ARKK ARKG ARKW ARKQ ARKF
UPRO SPXL TQQQ SQQQ SOXL SOXS SH SPXS
VNQ IYR SCHH
BITO ETHE GBTC
""".split()))


# Kata kunci nama yang hampir pasti bukan koin yang diperdagangkan di Yahoo Finance: stablecoin,
# aset dunia nyata (RWA) yang ditokenkan, poin/airdrop, dan produk terstruktur -- CoinGecko mencatat
# "kapitalisasi pasar"-nya tapi Yahoo tidak punya pasangan harganya.
CR_SKIP_NAME = re.compile(
    r"usd|dollar|treasury|bill\b|t-bill|tokeniz|points?\b|staked|wrapped|bridged|pegged|"
    r"stablecoin|liquid staking|restak|vault|fund\b|note\b", re.I)
CR_SKIP_SYM = re.compile(r"^PC\d+$")  # kode produk terstruktur CoinGecko, mis. PC0000015


def crypto_universe():
    """Top ~250 koin kripto berdasarkan kapitalisasi pasar dari CoinGecko (gratis, tanpa kunci API),
    diambil ulang setiap kali robot jalan. Ini mendekati "semua" koin yang relevan dan diperdagangkan;
    stablecoin, aset RWA yang ditokenkan, dan token poin disaring karena tidak ada di Yahoo Finance."""
    out = {}
    try:
        for page in (1, 2):
            r = requests.get("https://api.coingecko.com/api/v3/coins/markets",
                              params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": 125,
                                      "page": page, "price_change_percentage": "false"},
                              headers=UA, timeout=20)
            r.raise_for_status()
            for c in r.json():
                sym = str(c.get("symbol", "")).upper().strip()
                nama_c = str(c.get("name", ""))
                if not sym or not sym.isalnum() or CR_SKIP_SYM.match(sym) or CR_SKIP_NAME.search(nama_c):
                    continue
                out[f"{sym}-USD"] = nama_c or sym
            time.sleep(2)
    except Exception as e:  # noqa: BLE001
        log(f"  CoinGecko gagal ({e}), pakai daftar cadangan koin populer.")
    if len(out) < 20:
        fallback = ("BTC ETH BNB SOL XRP DOGE ADA TRX AVAX SHIB TON LINK DOT BCH "
                    "NEAR LTC ICP LEO KAS ETC XLM").split()
        out = {f"{s}-USD": s for s in fallback}
    return out


def prices_yfinance_generic(tickers, hl_store):
    """Sama seperti prices_yfinance() tapi tanpa akhiran .JK, untuk pasar global."""
    try:
        import yfinance as yf
    except ImportError:
        return {}
    series = {}
    for k in range(0, len(tickers), 100):
        chunk = tickers[k:k + 100]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(chunk, period="1y", interval="1d", group_by="column",
                                  auto_adjust=False, threads=True, progress=False)
                break
            except Exception as e:  # noqa: BLE001
                log(f"  yfinance global gagal ({e}), ulangi…")
                df = None
                time.sleep(10)
        if df is None or df.empty:
            continue
        close, vol, high, low = df["Close"], df["Volume"], df["High"], df["Low"]
        if not hasattr(close, "columns"):
            close, vol = close.to_frame(chunk[0]), vol.to_frame(chunk[0])
            high, low = high.to_frame(chunk[0]), low.to_frame(chunk[0])
        for col in close.columns:
            code = str(col)
            s = {}
            for idx, c in close[col].items():
                c = clean(c)
                if c is None:
                    continue
                v = clean(vol[col].get(idx)) or 0
                s[idx.strftime("%Y-%m-%d")] = (round(c, 6), int(v))
                h, l = clean(high[col].get(idx)), clean(low[col].get(idx))
                if h is not None and l is not None:
                    hl_store.setdefault(code, {})[idx.strftime("%Y-%m-%d")] = (round(h, 6), round(l, 6))
            if s:
                series[code] = s
        log(f"  global {min(k + 100, len(tickers))}/{len(tickers)} (berhasil {len(series)})")
    return series


def get_prices_global():
    """Harga saham Amerika + ETF + Crypto untuk opsi lintas pasar di RSI & Stochastic.
    File terpisah dari data saham Indonesia: data/prices_global.json."""
    log("2b) Harga global: saham Amerika, ETF, Crypto…")
    crypto = crypto_universe()
    mkt, nama = {}, {}
    for c in US_STOCKS:
        mkt[c] = "us"
    for c in ETF_LIST:
        mkt[c] = "etf"
    for c, n in crypto.items():
        mkt[c] = "cr"
        nama[c] = n
    tickers = sorted(mkt)
    hl_store = {}
    series = prices_yfinance_generic(tickers, hl_store)
    missing = [c for c in tickers if c not in series]
    if missing:
        log(f"  {len(missing)} kode belum berhasil, dicoba ulang satu per satu…")
        for k in range(0, len(missing), 20):
            chunk = missing[k:k + 20]
            s2 = prices_yfinance_generic(chunk, hl_store)
            series.update(s2)
            time.sleep(1)
        still = [c for c in missing if c not in series]
        log(f"  Setelah dicoba ulang: {len(missing) - len(still)} berhasil tambahan, {len(still)} benar-benar tidak ada di Yahoo Finance")
    if not series:
        log("  GAGAL mengambil data global, file lama tidak diubah.")
        return
    # Gabungkan dengan file lama: kode yang hari ini gagal total tapi dulu pernah berhasil tetap dipertahankan,
    # jadi satu kali gangguan jaringan Yahoo tidak langsung menghapus kode itu dari daftar.
    old_g = read_json(DATA / "prices_global.json", {})
    for c, closes in (old_g.get("close") or {}).items():
        if c not in mkt or c in series:
            continue
        od = old_g.get("dates") or []
        vols = (old_g.get("vol") or {}).get(c) or [0] * len(closes)
        highs = (old_g.get("high") or {}).get(c) or [None] * len(closes)
        lows = (old_g.get("low") or {}).get(c) or [None] * len(closes)
        s = {}
        for i, d in enumerate(od):
            if i < len(closes) and closes[i] is not None:
                s[d] = (closes[i], int(vols[i] or 0) if i < len(vols) else 0)
                if i < len(highs) and i < len(lows) and highs[i] is not None and lows[i] is not None:
                    hl_store.setdefault(c, {})[d] = (highs[i], lows[i])
        if s:
            series[c] = s
    count = {}
    for s in series.values():
        for d in s:
            count[d] = count.get(d, 0) + 1
    min_n = max(1, len(series) // 10)
    dates = sorted(d for d, n in count.items() if n >= min_n)[-PRICE_DAYS:]
    close = {c: [s.get(d, (None, 0))[0] for d in dates] for c, s in sorted(series.items())}
    vol = {c: [s.get(d, (None, 0))[1] for d in dates] for c, s in sorted(series.items())}
    high = {c: [hl_store.get(c, {}).get(d, (None, None))[0] for d in dates] for c in close}
    low = {c: [hl_store.get(c, {}).get(d, (None, None))[1] for d in dates] for c in close}
    value = {}
    for c in close:
        vals = [(close[c][i] or 0) * (vol[c][i] or 0) for i in range(max(0, len(dates) - 5), len(dates))]
        value[c] = round(sum(vals) / max(1, len(vals)))
    payload = {"updated": now_wib().strftime("%d %b %Y %H:%M WIB"), "source": "Yahoo Finance + CoinGecko",
               "dates": dates, "close": close, "vol": vol, "high": high, "low": low,
               "value5d": value, "mkt": mkt, "nama": nama,
               "failed": [c for c in tickers if c not in series]}
    write_json(DATA / "prices_global.json", payload)
    log(f"  Tersimpan global: {len(close)} dari {len(tickers)} kode "
        f"(AS {sum(1 for v in mkt.values() if v=='us')}, ETF {sum(1 for v in mkt.values() if v=='etf')}, "
        f"Crypto {sum(1 for v in mkt.values() if v=='cr')}), {len(dates)} hari")


# --------------------------------------------------------------------------------------
# 3. FUNDAMENTAL (mingguan)
# --------------------------------------------------------------------------------------
def get_fundamentals(codes, names):
    """Data per saham disimpan dengan tanggal ambil ('t'). Setiap run hanya mengambil saham yang
    datanya belum ada / lebih tua dari FUND_MAX_AGE_DAYS, maksimal FUND_BUDGET_MIN menit,
    dan menyimpan hasil secara bertahap. Sisanya dilanjutkan run berikutnya."""
    path = DATA / "fundamentals.json"
    old = read_json(path, {})
    data = {k: v for k, v in old.get("data", {}).items() if k in set(codes)}
    today = now_wib().date()

    def age(code):
        try:
            return (today - datetime.strptime(data[code].get("t", "2000-01-01"), "%Y-%m-%d").date()).days
        except (KeyError, ValueError):
            return 9999

    todo = sorted((c for c in codes if age(c) >= FUND_MAX_AGE_DAYS), key=age, reverse=True)
    if not todo:
        log("3) Fundamental semua saham masih baru, dilewati.")
        return
    try:
        import yfinance as yf
    except ImportError:
        log("3) yfinance tidak terpasang, fundamental dilewati.")
        return
    log(f"3) Fundamental: {len(todo)} saham perlu diperbarui (maks {FUND_BUDGET_MIN} menit)…")
    deadline = time.time() + FUND_BUDGET_MIN * 60

    def one(code):
        for attempt in range(2):
            try:
                info = yf.Ticker(f"{code}.JK").info or {}
                if not info:
                    return code, None
                dr = clean(info.get("dividendRate")) or clean(info.get("trailingAnnualDividendRate"))
                roe, der = clean(info.get("returnOnEquity")), clean(info.get("debtToEquity"))
                return code, {
                    "n": info.get("longName") or info.get("shortName") or names.get(code, ""),
                    "s": info.get("sector") or "Lainnya",
                    "eps": clean(info.get("trailingEps")),
                    "bv": clean(info.get("bookValue")),
                    "div": dr,
                    "roe": round(roe * 100, 2) if roe is not None else None,
                    "der": round(der / 100, 2) if der is not None else None,
                    "sh": clean(info.get("sharesOutstanding")),
                    "t": today.strftime("%Y-%m-%d"),
                }
            except Exception:  # noqa: BLE001
                time.sleep(2 + attempt * 3)
        return code, None

    ok, done = 0, 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for k in range(0, len(todo), 40):
            if time.time() > deadline:
                log(f"  Batas waktu tercapai, {len(todo) - done} saham dilanjutkan run berikutnya.")
                break
            for code, d in ex.map(one, todo[k:k + 40]):
                done += 1
                if d:
                    data[code] = d
                    ok += 1
            write_json(path, {"date": today.strftime("%Y-%m-%d"), "source": "Yahoo Finance", "data": data})
            log(f"  {done}/{len(todo)} (berhasil {ok})")
    log(f"  Fundamental diperbarui: {ok} saham, total tersimpan {len(data)}")


# --------------------------------------------------------------------------------------
# 4. BROKER SUMMARY
#    Sumber A (gratis, default): Indo Premier / IPOT, halaman broker summary publik.
#    Sumber B (berbayar, opsional): IndexAlpha API, dipakai jika secret INDEXALPHA_TOKEN diisi.
#
#    Setiap baris disimpan sebagai [broker, nilai_beli, nilai_jual, pasti]
#    pasti = 1 jika nilai_jual diketahui persis, 0 jika itu batas atas (lihat ipot_rows).
# --------------------------------------------------------------------------------------
IPOT_DIRECT = "https://www.indopremier.com/module/saham/include/data-brokersummary.php"
IPOT_PROXY = os.getenv("IPOT_PROXY", "").strip()      # alamat Cloudflare Worker (jembatan), jika ada
IPOT_URL = IPOT_PROXY or IPOT_DIRECT
IPOT_ROWS = 10
BS_KEEP_DAYS = 5          # hari bursa broker summary lengkap (tabel per broker) yang disimpan
BS_BOARDS = ["RG", "NG"]  # pasar tambahan selain "all": Reguler dan Nego


def ipot_number(text):
    """'1.6 M' -> 1_600_000 ; '841.2 B' -> 841.2e9 ; '687,067' -> 687067 ; '' -> None"""
    t = (text or "").replace(",", "").replace("\xa0", " ").strip()
    if not t:
        return None
    mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(t[-1].upper())
    if mult:
        t = t[:-1].strip()
    try:
        return round(float(t) * (mult or 1))
    except ValueError:
        return None


def ipot_parse(html):
    """dict {buyers, sellers: [(kode,nilai)], b, s: [[kode,lot,nilai,avg]], total, tlot, fnet} | 'INVALID' | None"""
    import re
    if "invalid stock code" in html.lower():
        return "INVALID"
    a, b = html.find("<tbody>"), html.find("</tbody>")
    if a < 0 or b < 0:
        return None
    strip = lambda x: re.sub(r"<[^>]+>", "", x).replace("&nbsp;", " ").strip()
    B, S = [], []
    for row in html[a:b].split("</tr>"):
        c = [strip(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(c) < 9:
            continue
        if c[0]:
            B.append([c[0].upper(), ipot_number(c[1]) or 0, ipot_number(c[2]) or 0, ipot_number(c[3])])
        if c[5]:
            S.append([c[5].upper(), ipot_number(c[6]) or 0, ipot_number(c[7]) or 0, ipot_number(c[8])])

    def foot(label):
        m = re.search(re.escape(label) + r"\s*([^<]*)<", html)
        return ipot_number(m.group(1)) if m else None
    return {"buyers": [(x[0], x[2]) for x in B], "sellers": [(x[0], x[2]) for x in S], "b": B, "s": S,
            "total": foot("T. Val :"), "tlot": foot("T.Lot :"), "fnet": foot("F. NVal :")}


def ipot_rows(page):
    """Ubah daftar gross IPOT (10 pembeli & 10 penjual teratas) jadi baris per broker.

    Net buy = beli - jual. Jual broker diketahui persis jika ia ada di daftar penjual,
    atau jika daftar penjual < 10 baris (artinya semua penjual sudah tercantum -> jualnya 0).
    Jika tidak, jualnya PALING BESAR sama dengan penjual ke-10, sehingga kita pakai angka itu:
    net yang dihitung = batas bawah (konservatif). Akumulasi yang lolos filter pasti benar.
    """
    buyers, sellers = page["buyers"], page["sellers"]
    sell_map = dict(sellers)
    sellers_complete = len(sellers) < IPOT_ROWS
    sell_cap = 0 if sellers_complete else min(v for _, v in sellers)
    out = []
    for code, buy in buyers:
        if code in sell_map:
            out.append([code, buy, sell_map[code], 1])
        else:
            out.append([code, buy, sell_cap, 1 if sellers_complete else 0])
    return out


IPOT_ERRORS = {}   # penyebab kegagalan, untuk dicatat di log


def _ipot_err(key):
    IPOT_ERRORS[key] = IPOT_ERRORS.get(key, 0) + 1


def ipot_page(session, code, day, board="all"):
    """Satu halaman broker summary. Return dict | 'INVALID' | 'UNPUBLISHED' | None (gagal)."""
    y, m, d = day.split("-")
    md = f"{m}/{d}/{y}"
    for attempt in range(4):
        try:
            r = session.get(IPOT_URL, params={"code": code, "start": md, "end": md, "fd": "all", "board": board},
                            timeout=20, headers={**UA, "Referer": "https://www.indopremier.com/"})
            if r.status_code == 404:          # server IPOT kadang 404 palsu sesaat -> ulangi
                _ipot_err("HTTP 404")
                time.sleep(0.5 * 2 ** attempt)
                continue
            if r.status_code != 200:
                _ipot_err(f"HTTP {r.status_code}")
                time.sleep(2)
                continue
            page = ipot_parse(r.text)
            if page == "INVALID":
                return "INVALID"
            if page is None:
                _ipot_err("halaman tanpa tabel: " + r.text[:120].replace("\n", " "))
                time.sleep(2)
                continue
            if not page["b"] and not page["s"] and (page["total"] or 0) > 0:
                return "UNPUBLISHED"        # ada transaksi tapi daftar broker belum terbit
            return page
        except Exception as e:  # noqa: BLE001
            _ipot_err(f"{type(e).__name__}: {str(e)[:100]}")
            time.sleep(2)
    return None


def _pack(p):
    return {"b": p["b"], "s": p["s"], "t": p["total"], "l": p["tlot"], "f": p["fnet"]}


def ipot_one(session, code, day, detail=False):
    """Return (rows | [] | 'UNPUBLISHED' | None, detail_dict | None)."""
    p = ipot_page(session, code, day, "all")
    if p == "INVALID":
        return [], None
    if not isinstance(p, dict):
        return p, None
    det = None
    if detail:
        det = {"all": _pack(p)}
        for bd in BS_BOARDS:
            q = ipot_page(session, code, day, bd)
            if isinstance(q, dict) and (q["b"] or q["s"]):
                det[bd] = _pack(q)
    return ipot_rows(p), det


def indexalpha_one(session, code, day, detail=False):
    for attempt in range(4):
        try:
            r = session.get(f"{INDEXALPHA}/stocks/broker-summary",
                            params={"ticker": code, "from": day, "to": day, "investor": "all"}, timeout=30)
            if r.status_code == 429:
                time.sleep(5 + attempt * 10)
                continue
            if r.status_code == 403:
                return "QUOTA", None
            if r.status_code != 200:
                return None, None
            rows = r.json().get("data") or []
            return [[row.get("code", ""), round(clean(row.get("buy_value")) or 0),
                     round(clean(row.get("sell_value")) or 0), 1] for row in rows], None
        except Exception:  # noqa: BLE001
            time.sleep(3)
    return None, None


def get_broker(prices):
    token = os.getenv("INDEXALPHA_TOKEN", "").strip()
    s = requests.Session()
    if token:
        source, one, workers = "IndexAlpha", indexalpha_one, 4
        s.headers.update({"Authorization": f"Bearer {token}", "accept": "application/json"})
    else:
        source, one, workers = "Indo Premier (IPOT)", ipot_one, 3
        s.headers.update(UA)
    via = " lewat jembatan Cloudflare" if (IPOT_PROXY and not token) else ""
    path = DATA / "broker.json"
    bsdir = DATA / "bs"
    store = read_json(path, {"days": {}})
    days = store.get("days", {}) if store.get("source") in (None, source) else {}   # ganti sumber -> mulai baru
    dates = prices["dates"]
    want = dates[-max(BROKER_BACKFILL, 1):]
    if days:
        want = sorted(set(want) | {d for d in dates[-BROKER_KEEP_DAYS:] if d > max(days)})
    todo_acc = {d for d in want if d not in days}
    det_window = dates[-BS_KEEP_DAYS:] if not token else []
    todo_det = {d for d in det_window if not (bsdir / f"{d}.json").exists()}
    todo = sorted(todo_acc | todo_det, reverse=True)   # terbaru dulu
    if not todo:
        log(f"4) Broker summary ({source}) sudah lengkap.")
        return
    # Hanya saham likuid: broker mustahil net buy Rp 1 M/hari di saham yang total transaksinya < Rp 1 M
    cands = sorted(c for c, v in prices["value5d"].items() if v >= BROKER_MIN_TURNOVER)
    log(f"4) Broker summary dari {source}{via}: {len(todo)} hari × {len(cands)} saham likuid")
    probe, _ = one(s, "BBCA", todo[-1])
    log(f"  Uji koneksi (BBCA {todo[-1]}): {'OK, ' + str(len(probe)) + ' broker' if isinstance(probe, list) else probe}")
    if probe is None:
        log(f"  Sumber tidak bisa diakses, broker summary dilewati run ini. Penyebab: {IPOT_ERRORS or 'tidak diketahui'}")
        return

    stop = False
    deadline = time.time() + BROKER_BUDGET_MIN * 60

    def save():
        keep = sorted(days)[-BROKER_KEEP_DAYS:]
        write_json(path, {"updated": now_wib().strftime("%d %b %Y %H:%M WIB"), "source": source,
                          "topN": None if token else IPOT_ROWS,
                          "minTurnover": BROKER_MIN_TURNOVER, "storeMin": BROKER_STORE_MIN,
                          "calendar": [d for d in dates if keep and d >= keep[0]],
                          "days": {d: days[d] for d in keep}})

    def save_index():
        bsdir.mkdir(parents=True, exist_ok=True)
        for f in bsdir.glob("????-??-??.json"):           # buang hari di luar jendela
            if f.stem not in det_window:
                f.unlink()
        have = sorted(f.stem for f in bsdir.glob("????-??-??.json"))
        write_json(bsdir / "index.json", {"updated": now_wib().strftime("%d %b %Y %H:%M WIB"),
                                          "source": source + via, "topN": IPOT_ROWS, "days": have})

    for day in todo:
        if time.time() > deadline:
            log("  Batas waktu tercapai, sisa hari dilanjutkan run berikutnya.")
            break
        need_det = day in todo_det
        res, det_map, failed, unpublished = {}, {}, 0, 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for code, (rows, det) in zip(cands, ex.map(lambda c: one(s, c, day, need_det), cands)):
                if rows == "QUOTA":
                    stop = True
                elif rows == "UNPUBLISHED":
                    unpublished += 1
                elif rows is None:
                    failed += 1
                else:
                    res[code] = [r for r in rows if r[1] >= BROKER_STORE_MIN or (r[1] - r[2]) >= BROKER_STORE_MIN]
                    if det:
                        det_map[code] = det
        if stop:
            log("  ⚠ Kuota API IndexAlpha habis.")
        if unpublished > len(cands) // 2 or not res:
            log(f"  {day}: data broker belum terbit / gagal ({failed} gagal), dicoba lagi pada jadwal berikutnya")
            if IPOT_ERRORS:
                log(f"    penyebab gagal: {IPOT_ERRORS}")
                IPOT_ERRORS.clear()
            continue   # jangan simpan hari yang belum lengkap
        if day in todo_acc:
            days[day] = res
            save()
        if need_det and det_map:
            write_json(bsdir / f"{day}.json", {"day": day, "source": source + via, "data": det_map})
            save_index()
        log(f"  {day}: {len(res)} saham{' + tabel lengkap Semua/Reguler/Nego' if need_det else ''}, {failed} gagal")
        if IPOT_ERRORS:
            log(f"    penyebab gagal: {IPOT_ERRORS}")
            IPOT_ERRORS.clear()
        if stop:
            break


def main():
    session = requests.Session()
    session.headers.update(UA)
    uni = get_universe(session)
    codes = sorted(uni)
    prices = get_prices(session, codes)
    if not prices:
        log("GAGAL: tidak ada data harga. File lama tidak diubah.")
        sys.exit(1)
    get_fundamentals(sorted(prices["close"]), uni)
    get_broker(prices)
    try:
        get_prices_global()
    except Exception as e:  # noqa: BLE001
        log(f"2b) Harga global gagal, dilewati: {e}")
    log("Selesai.")


if __name__ == "__main__":
    main()
