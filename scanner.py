import io
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import FinanceDataReader as fdr
import pandas as pd
import requests
import yfinance as yf

KST = ZoneInfo("Asia/Seoul")
US_ET = ZoneInfo("America/New_York")
HISTORY_PATH = "alert_history.json"


def load_json(path: str, default: dict) -> dict:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else default
    except Exception:
        return default


def save_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)


# ---------------------------------------------------------
# 1. 개장일 체크 (휴장일 자동 스킵)
# ---------------------------------------------------------
def extract_yf_df(data: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    if data is None or data.empty:
        return None
    if isinstance(data.columns, pd.MultiIndex):
        if ticker in data.columns.get_level_values(0):
            df = data[ticker].copy()
        elif ticker in data.columns.get_level_values(1):
            df = data.xs(ticker, axis=1, level=1).copy()
        else:
            return None
    else:
        df = data.copy()

    if not {"High", "Low", "Close", "Volume"}.issubset(df.columns):
        return None
    df = df.dropna(subset=["High", "Low", "Close"])
    return df if not df.empty else None


def check_market_open(market: str) -> tuple[bool, str]:
    if market == "kr":
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        start_str = (datetime.now(KST) - timedelta(days=15)).strftime("%Y-%m-%d")
        df = fdr.DataReader("005930", start_str)
        if df is None or df.empty:
            return False, today_str
        latest = pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d")
        return latest == today_str, latest
    else:
        today_str = datetime.now(US_ET).strftime("%Y-%m-%d")
        raw = yf.download("SPY", period="10d", interval="1d", progress=False)
        df = extract_yf_df(raw, "SPY")
        if df is None or df.empty:
            return False, today_str
        latest = pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d")
        return latest == today_str, latest


# ---------------------------------------------------------
# 2. 공통 엔벨로프 전략 분석 로직
# ---------------------------------------------------------
def analyze_df(code: str, name: str, df: pd.DataFrame, cfg: dict) -> tuple[dict | None, dict | None]:
    if df is None or len(df) < 45:
        return None, None

    last_vol = float(df["Volume"].iloc[-1])
    last_close = float(df["Close"].iloc[-1])
    if last_vol <= 0 or last_close <= 0:
        return None, None

    hit1, hit2 = None, None

    # 전략 1: 엔벨로프 (20, 20) 하단 주변
    s1 = cfg["strategy1_env20"]
    if s1["enabled"] and len(df) >= s1["period"] + 2:
        ma1 = df["Close"].rolling(s1["period"]).mean()
        lower1 = ma1 * (1.0 - s1["percent"] / 100.0)
        dist1 = (df["Close"] - lower1) / lower1 * 100.0

        curr_d = dist1.iloc[-1]
        prev_d = dist1.iloc[-2]
        tol = s1["lower_tol_pct"]

        if pd.notna(curr_d) and (-tol <= curr_d <= tol):
            is_new = pd.notna(prev_d) and (prev_d > tol)
            if (not s1.get("only_new_entry", False)) or is_new:
                hit1 = {
                    "code": code,
                    "name": name,
                    "close": last_close,
                    "lower": float(lower1.iloc[-1]),
                    "dist_pct": round(float(curr_d), 2),
                    "is_new": bool(is_new),
                }

    # 전략 2: K봉 이내 엔벨로프 (10, 10) 상단 도달 후 하단 도달
    s2 = cfg["strategy2_env10_swing"]
    lookback = int(s2["lookback_bars"])
    if s2["enabled"] and len(df) >= s2["period"] + lookback + 2:
        ma2 = df["Close"].rolling(s2["period"]).mean()
        upper2 = ma2 * (1.0 + s2["percent"] / 100.0)
        lower2 = ma2 * (1.0 - s2["percent"] / 100.0)

        curr_lower = lower2.iloc[-1]
        low_tol = s2["lower_tol_pct"]
        up_tol = s2["upper_tol_pct"]

        if pd.notna(curr_lower) and curr_lower > 0:
            curr_low_dist = (last_close - curr_lower) / curr_lower * 100.0

            if -low_tol <= curr_low_dist <= low_tol:
                win_high = df["High"].iloc[-1 - lookback : -1]
                win_low = df["Low"].iloc[-1 - lookback : -1]
                win_upper = upper2.iloc[-1 - lookback : -1]
                win_lower = lower2.iloc[-1 - lookback : -1]

                upper_dists = (win_high - win_upper) / win_upper * 100.0
                hit_indices = [
                    idx for idx, val in enumerate(upper_dists)
                    if pd.notna(val) and val >= -up_tol
                ]

                if hit_indices:
                    last_hit_idx = hit_indices[-1]
                    bars_ago = len(win_high) - last_hit_idx

                    passed = True
                    if s2.get("first_touch_only", True):
                        after_low = win_low.iloc[last_hit_idx + 1 :]
                        after_lower = win_lower.iloc[last_hit_idx + 1 :]
                        if len(after_low) > 0:
                            after_dists = (after_low - after_lower) / after_lower * 100.0
                            if (after_dists <= low_tol).any():
                                passed = False

                    if passed:
                        hit2 = {
                            "code": code,
                            "name": name,
                            "close": last_close,
                            "lower": float(curr_lower),
                            "dist_pct": round(float(curr_low_dist), 2),
                            "bars_ago": int(bars_ago),
                        }

    return hit1, hit2


# ---------------------------------------------------------
# 3. 한국장 / 미국장 스캔 실행기
# ---------------------------------------------------------
def scan_kr(cfg: dict, start_str: str) -> tuple[list[dict], list[dict]]:
    kr_cfg = cfg["kr"]
    listing = fdr.StockListing("KRX")
    if "Market" in listing.columns:
        listing = listing[listing["Market"].isin(kr_cfg["markets"])]
    if kr_cfg.get("exclude_spac", True) and "Name" in listing.columns:
        listing = listing[~listing["Name"].str.contains("스팩", na=False)]

    top_n = kr_cfg.get("top_n_by_amount", 500)
    if "Amount" in listing.columns:
        listing = listing.sort_values("Amount", ascending=False).head(top_n)
    elif "Marcap" in listing.columns:
        listing = listing.sort_values("Marcap", ascending=False).head(top_n)
    else:
        listing = listing.head(top_n)

    stocks = listing[["Code", "Name"]].to_dict("records")

    def worker(st: dict):
        code = str(st["Code"]).zfill(6)
        name = str(st["Name"])
        try:
            df = fdr.DataReader(code, start_str)
        except Exception:
            return None, None
        return analyze_df(code, name, df, cfg)

    hits1, hits2 = [], []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for h1, h2 in (f.result() for f in as_completed([ex.submit(worker, s) for s in stocks])):
            if h1:
                hits1.append(h1)
            if h2:
                hits2.append(h2)
    return hits1, hits2


def fetch_wiki_table(url: str, ticker_cols: list[str], name_cols: list[str]) -> dict[str, str]:
    result = {}
    try:
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        resp.raise_for_status()
        tables = pd.read_html(io.StringIO(resp.text))
        for tbl in tables:
            t_col = next((c for c in ticker_cols if c in tbl.columns), None)
            if t_col:
                n_col = next((c for c in name_cols if c in tbl.columns), None)
                for _, row in tbl.iterrows():
                    sym = str(row[t_col]).strip().replace(".", "-")
                    nm = str(row[n_col]).strip() if n_col else sym
                    if sym and sym != "nan":
                        result[sym] = nm
                break
    except Exception as e:
        print(f"위키 목록 조회 실패 ({url}): {e}")
    return result


def _parse_market_cap(val) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").replace("$", "").strip()
    if not s or s.upper() in ("N/A", "NAN", "NONE"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _normalize_us_symbol(raw_sym) -> str | None:
    sym = str(raw_sym).strip().upper()
    if not sym or sym == "NAN" or "^" in sym or " " in sym:
        return None
    # BRK/B 같은 클래스 주식은 BRK-B로 변환, 워런트(ABC/WS 등)는 제외
    if "/" in sym:
        parts = sym.split("/")
        if len(parts) == 2 and len(parts[1]) == 1 and parts[1].isalpha():
            sym = f"{parts[0]}-{parts[1]}"
        else:
            return None
    return sym.replace(".", "-")


def _extract_top_by_marcap(rows: list[dict], top_n: int) -> dict[str, str]:
    dedup: dict[str, tuple[str, float]] = {}
    for row in rows:
        sym = _normalize_us_symbol(row.get("symbol"))
        mcap = _parse_market_cap(row.get("marketCap"))
        if not sym or mcap <= 0:
            continue
        name = str(row.get("name") or sym).strip()
        if sym not in dedup or mcap > dedup[sym][1]:
            dedup[sym] = (name, mcap)

    sorted_items = sorted(dedup.items(), key=lambda x: x[1][1], reverse=True)[:top_n]
    return {sym: info[0] for sym, info in sorted_items}


def _fetch_nasdaq_screener() -> list[dict]:
    url = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&offset=0&download=true"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        rows = resp.json().get("data", {}).get("rows", [])
        return rows if isinstance(rows, list) else []
    except Exception as e:
        print(f"나스닥 스크리너 조회 실패 (백업 소스로 전환): {e}")
        return []


def _fetch_github_us_mirror() -> list[dict]:
    base = "https://raw.githubusercontent.com/rreichel3/US-Stock-Symbols/main"
    try:
        resp = requests.get(f"{base}/all/all_full_tickers.json", timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass

    rows: list[dict] = []
    for exch in ("nyse", "nasdaq", "amex"):
        try:
            resp = requests.get(f"{base}/{exch}/{exch}_full_tickers.json", timeout=20)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                rows.extend(data)
        except Exception as e:
            print(f"미러 조회 실패 ({exch}): {e}")
    return rows


def get_us_universe(us_cfg: dict) -> dict[str, str]:
    top_n = int(us_cfg.get("top_n_by_marcap", 2000))
    universe: dict[str, str] = {}

    # 1순위: 나스닥 공식 스크리너 API (NYSE + NASDAQ + AMEX 전체 시총순)
    rows = _fetch_nasdaq_screener()
    if rows:
        universe = _extract_top_by_marcap(rows, top_n)
        print(f"나스닥 스크리너에서 시총 상위 {len(universe)}종목 로드 완료")

    # 2순위: GitHub 미러 JSON 백업
    if len(universe) < min(100, top_n):
        mirror_rows = _fetch_github_us_mirror()
        if mirror_rows:
            universe = _extract_top_by_marcap(mirror_rows, top_n)
            print(f"GitHub 미러에서 시총 상위 {len(universe)}종목 로드 완료")

    # 3순위: 둘 다 실패 시 기존 S&P500 + 나스닥100 안전망
    if not universe:
        print("시총 순위 조회 실패 → S&P500 + 나스닥100으로 대체 실행")
        universe.update(
            fetch_wiki_table(
                "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                ["Symbol", "Ticker"],
                ["Security", "Company"],
            )
        )
        universe.update(
            fetch_wiki_table(
                "https://en.wikipedia.org/wiki/Nasdaq-100",
                ["Ticker", "Symbol"],
                ["Company", "Security"],
            )
        )

    for extra in us_cfg.get("extra_tickers", []):
        sym = _normalize_us_symbol(extra)
        if sym and sym not in universe:
            universe[sym] = sym

    return universe


def scan_us(cfg: dict, start_str: str) -> tuple[list[dict], list[dict]]:
    universe = get_us_universe(cfg["us"])
    tickers = list(universe.keys())
    print(f"미국장 스캔 대상: {len(tickers)}종목")

    hits1, hits2 = [], []
    chunk_size = 100
    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i : i + chunk_size]
        try:
            raw = yf.download(
                chunk,
                start=start_str,
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
            )
        except Exception as e:
            print(f"yfinance 청크 다운로드 실패: {e}")
            continue

        for sym in chunk:
            df = extract_yf_df(raw, sym)
            h1, h2 = analyze_df(sym, universe[sym], df, cfg)
            if h1:
                hits1.append(h1)
            if h2:
                hits2.append(h2)
        time.sleep(1.0)

    return hits1, hits2


# ---------------------------------------------------------
# 4. 3일 쿨타임 필터 & 이력 정리
# ---------------------------------------------------------
def filter_cooldown(
    items: list[dict],
    history: dict,
    market: str,
    strat_key: str,
    ref_date_str: str,
    cooldown_days: int,
    ignore_cooldown: bool,
) -> list[dict]:
    if ignore_cooldown or cooldown_days <= 0:
        return items

    ref_dt = date.fromisoformat(ref_date_str)
    passed = []
    for item in items:
        hkey = f"{market}:{strat_key}:{item['code']}"
        last_str = history.get(hkey)
        if last_str:
            try:
                if (ref_dt - date.fromisoformat(last_str)).days < cooldown_days:
                    continue
            except ValueError:
                pass
        passed.append(item)
    return passed


def prune_history(history: dict, ref_date_str: str, keep_days: int = 30) -> dict:
    ref_dt = date.fromisoformat(ref_date_str)
    cleaned = {}
    for k, v in history.items():
        try:
            if (ref_dt - date.fromisoformat(v)).days <= keep_days:
                cleaned[k] = v
        except ValueError:
            continue
    return cleaned


# ---------------------------------------------------------
# 5. ntfy 알림 발송
# ---------------------------------------------------------
def chunk_by_bytes(header: str, lines: list[str], max_bytes: int = 3200) -> list[str]:
    if not lines:
        return [f"{header}\n• 포착된 종목 없음 (쿨타임 제외 후)"]

    chunks = []
    current = header
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate.encode("utf-8")) > max_bytes:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_ntfy(
    server: str,
    topic: str,
    title: str,
    message: str,
    tags: list[str],
    priority: int = 3,
    actions: list[dict] | None = None,
    token: str | None = None,
) -> None:
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "tags": tags,
        "priority": priority,
    }
    if actions:
        payload["actions"] = actions[:3]

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = requests.post(server.rstrip("/"), json=payload, headers=headers, timeout=15)
    resp.raise_for_status()


def build_actions(items: list[dict], market: str) -> list[dict]:
    actions = []
    for item in items[:3]:
        if market == "kr":
            url = f"https://m.stock.naver.com/domestic/stock/{item['code']}/total"
            label = f"{item['name'][:8]} 차트"
        else:
            url = f"https://finance.yahoo.com/quote/{item['code']}"
            label = f"{item['code']} 차트"
        actions.append({"action": "view", "label": label, "url": url})
    return actions


def format_price(value: float, market: str) -> str:
    return f"{int(round(value)):,}원" if market == "kr" else f"${value:,.2f}"


def main():
    market = os.environ.get("MARKET", "kr").strip().lower()
    if market not in ("kr", "us"):
        print(f"지원하지 않는 MARKET 값: {market} (kr 또는 us 사용)")
        sys.exit(1)

    force_run = os.environ.get("FORCE_RUN", "false").strip().lower() == "true"
    ignore_cooldown = os.environ.get("IGNORE_COOLDOWN", "false").strip().lower() == "true"

    # 시장별 토픽 분리도 지원 (NTFY_TOPIC_US가 없으면 공용 NTFY_TOPIC 사용)
    topic = os.environ.get(f"NTFY_TOPIC_{market.upper()}") or os.environ.get("NTFY_TOPIC")
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
    token = os.environ.get("NTFY_TOKEN")

    if not topic:
        print("Error: NTFY_TOPIC 환경변수가 설정되지 않았습니다.")
        sys.exit(1)

    is_open, latest_date = check_market_open(market)
    if not force_run and not is_open:
        print(f"[{market.upper()}] 휴장일입니다. 최근 거래일: {latest_date}. 스캔 종료.")
        return

    cfg = load_json("config.json", {})
    cooldown_days = int(cfg.get("cooldown_days", 3))
    lookback_days = max(90, int(cfg["strategy2_env10_swing"]["lookback_bars"]) * 3 + 45)
    tz = KST if market == "kr" else US_ET
    start_str = (datetime.now(tz) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    raw_h1, raw_h2 = scan_kr(cfg, start_str) if market == "kr" else scan_us(cfg, start_str)

    history = load_json(HISTORY_PATH, {})
    hits1 = filter_cooldown(raw_h1, history, market, "s1", latest_date, cooldown_days, ignore_cooldown)
    hits2 = filter_cooldown(raw_h2, history, market, "s2", latest_date, cooldown_days, ignore_cooldown)

    hits1.sort(key=lambda x: abs(x["dist_pct"]))
    hits2.sort(key=lambda x: (x["bars_ago"], abs(x["dist_pct"])))

    if not force_run and not hits1 and not hits2:
        print(
            f"[{market.upper()}] 신규 포착 종목 없음 "
            f"(전체: 전략1={len(raw_h1)}, 전략2={len(raw_h2)} / 쿨타임 필터 후 0건)"
        )
        return

    market_badge = "🇰🇷 한국장" if market == "kr" else "🇺🇸 미국장"
    now_kst = datetime.now(KST).strftime("%m/%d %H:%M KST")
    history_updated = False

    # 전략 1 발송
    if cfg["strategy1_env20"]["enabled"] and (hits1 or force_run):
        s1 = cfg["strategy1_env20"]
        title1 = f"[{market_badge} 엔벨 {s1['period']},{int(s1['percent'])} 하단] {len(hits1)}종목"
        header1 = f"기준일: {latest_date} ({now_kst}) | 쿨타임 {cooldown_days}일"
        lines1 = [
            f"{'🆕' if it['is_new'] else '📌'} {it['name']}({it['code']}) | "
            f"{format_price(it['close'], market)} (하단 {it['dist_pct']:+.2f}%)"
            for it in hits1
        ]
        chunks1 = chunk_by_bytes(header1, lines1)
        actions1 = build_actions(hits1, market)

        for idx, body in enumerate(chunks1):
            send_ntfy(
                server=server,
                topic=topic,
                title=title1 if len(chunks1) == 1 else f"{title1} ({idx + 1}/{len(chunks1)})",
                message=body,
                tags=["chart_with_downwards_trend"],
                priority=4 if hits1 else 3,
                actions=actions1 if idx == 0 else None,
                token=token,
            )
            time.sleep(0.5)

        if not ignore_cooldown:
            for it in hits1:
                history[f"{market}:s1:{it['code']}"] = latest_date
                history_updated = True

    # 전략 2 발송
    if cfg["strategy2_env10_swing"]["enabled"] and (hits2 or force_run):
        s2 = cfg["strategy2_env10_swing"]
        title2 = f"[{market_badge} 엔벨 {s2['period']},{int(s2['percent'])} 상단→하단] {len(hits2)}종목"
        header2 = f"기준일: {latest_date} ({s2['lookback_bars']}봉 이내, {now_kst}) | 쿨타임 {cooldown_days}일"
        lines2 = [
            f"⚡ {it['name']}({it['code']}) | {format_price(it['close'], market)} "
            f"(하단 {it['dist_pct']:+.2f}%, {it['bars_ago']}봉 전 상단)"
            for it in hits2
        ]
        chunks2 = chunk_by_bytes(header2, lines2)
        actions2 = build_actions(hits2, market)

        for idx, body in enumerate(chunks2):
            send_ntfy(
                server=server,
                topic=topic,
                title=title2 if len(chunks2) == 1 else f"{title2} ({idx + 1}/{len(chunks2)})",
                message=body,
                tags=["zap"],
                priority=4 if hits2 else 3,
                actions=actions2 if idx == 0 else None,
                token=token,
            )
            time.sleep(0.5)

        if not ignore_cooldown:
            for it in hits2:
                history[f"{market}:s2:{it['code']}"] = latest_date
                history_updated = True

    if history_updated:
        history = prune_history(history, latest_date, keep_days=30)
        save_json(HISTORY_PATH, history)

    print(f"[{market.upper()}] 발송 완료: 전략1={len(hits1)}건, 전략2={len(hits2)}건")


if __name__ == "__main__":
    main()
