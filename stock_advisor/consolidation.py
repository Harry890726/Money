"""盤整預估：判斷個股目前處於趨勢或盤整，並估計多久後可能進入（或脫離）盤整。

方法（純技術面估計，無法保證準確）：
1. 以 ADX(14) 判斷趨勢強度：ADX ≥ 25 視為趨勢、< 20 視為盤整，介於中間沿用前一狀態（避免來回跳動）。
2. 從過去一年切出每段「趨勢」與「盤整」的持續天數，取這檔股票自己的中位數作為典型長度。
3. 目前趨勢已走了幾天 → 典型長度扣掉已走天數 = 基本剩餘天數。
4. 出現趨勢衰竭訊號（RSI 過熱/超賣、ADX 從高點回落、MACD 柱狀體縮小、突破布林通道）時，每個訊號把剩餘天數再縮短 25%。
5. 以交易日換算成日期（只略過週末，不含國定假日）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .indicators import macd, rsi

TREND_ON, TREND_OFF = 25.0, 20.0
DEFAULT_TREND_DAYS, DEFAULT_RANGE_DAYS = 15, 12


def adx(df: pd.DataFrame, period: int = 14) -> tuple[pd.Series, pd.Series, pd.Series]:
    """回傳 (ADX, +DI, -DI)。沒有最高/最低價時，以收盤價近似。"""
    close = df["Close"].astype(float)
    high = df["High"].astype(float) if "High" in df else close
    low = df["Low"].astype(float) if "Low" in df else close
    prev_close = close.shift()
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    up, down = high.diff(), -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    a = 1 / period
    atr = tr.ewm(alpha=a, adjust=False).mean()
    plus_di = 100 * plus_dm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
    minus_di = 100 * minus_dm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.ewm(alpha=a, adjust=False).mean(), plus_di, minus_di


def regimes(adx_s: pd.Series) -> list[str]:
    """逐日標記 'trend' / 'range'（含遲滯）。"""
    out, state = [], "range"
    for v in adx_s:
        if not np.isnan(v):
            if v >= TREND_ON:
                state = "trend"
            elif v < TREND_OFF:
                state = "range"
        out.append(state)
    return out


def runs(labels: list[str]) -> list[tuple[str, int]]:
    res: list[tuple[str, int]] = []
    for lab in labels:
        if res and res[-1][0] == lab:
            res[-1] = (lab, res[-1][1] + 1)
        else:
            res.append((lab, 1))
    return res


def _add_trading_days(start: pd.Timestamp, n: int) -> str:
    d = np.busday_offset(np.datetime64(pd.Timestamp(start).date()), int(n), roll="forward")
    return pd.Timestamp(d).strftime("%m/%d")


def outlook(df: pd.DataFrame) -> dict | None:
    if len(df) < 60:
        return None
    close = df["Close"].astype(float)
    adx_s, pdi, mdi = adx(df)
    warm = 30  # 前 30 天 ADX 尚未穩定，不列入統計
    labels = regimes(adx_s.iloc[warm:])
    rs = runs(labels)
    cur_state, cur_age = rs[-1]
    done = rs[:-1]  # 已結束的區段才有完整長度
    trend_lens = [n for s, n in done if s == "trend"]
    range_lens = [n for s, n in done if s == "range"]
    typ_trend = int(np.median(trend_lens)) if len(trend_lens) >= 2 else DEFAULT_TREND_DAYS
    typ_range = int(np.median(range_lens)) if len(range_lens) >= 2 else DEFAULT_RANGE_DAYS
    history_ok = len(trend_lens) >= 2 and len(range_lens) >= 2

    a_now = float(adx_s.iloc[-1])
    last_date = df.index[-1]
    r = float(rsi(close).iloc[-1])
    _, _, hist = macd(close)
    sma20, std20 = close.rolling(20).mean(), close.rolling(20).std()
    upper, lower = sma20 + 2 * std20, sma20 - 2 * std20
    width = (upper - lower) / sma20
    w_now = float(width.iloc[-1])
    w_pct = float((width.iloc[-250:] < w_now).mean())  # 目前波動寬度在近一年的百分位

    base = {
        "adx": round(a_now, 1),
        "days_in_state": int(cur_age),
        "typical_trend_days": typ_trend,
        "typical_range_days": typ_range,
    }

    if cur_state == "trend":
        up = float(pdi.iloc[-1]) >= float(mdi.iloc[-1])
        signals = []
        if r >= 70:
            signals.append(f"RSI {r:.0f} 過熱")
        elif r <= 30:
            signals.append(f"RSI {r:.0f} 超賣")
        peak = float(adx_s.iloc[-10:].max())
        if peak - a_now >= 3 and adx_s.iloc[-1] < adx_s.iloc[-2] < adx_s.iloc[-3]:
            signals.append("ADX 從高點回落，趨勢動能減弱")
        h = hist.iloc[-3:].abs()
        if h.iloc[-1] < h.iloc[-2] < h.iloc[-3]:
            signals.append("MACD 柱狀體連續縮小")
        if close.iloc[-1] > upper.iloc[-1] or close.iloc[-1] < lower.iloc[-1]:
            signals.append("股價超出布林通道，乖離過大")

        remaining = max(1.0, typ_trend - cur_age) * (0.75 ** len(signals))
        overdue = cur_age >= typ_trend
        if overdue:
            lo, hi = 1, 5
        else:
            lo = max(1, int(round(remaining * 0.6)))
            hi = max(lo + 2, int(round(remaining * 1.4)))
        state = "上漲趨勢" if up else "下跌趨勢"
        if overdue:
            summary = (f"{state}已持續 {cur_age} 個交易日，超過這檔股票過去的典型長度（約 {typ_trend} 天），"
                       f"隨時可能進入盤整（約 {lo}～{hi} 個交易日內）")
        else:
            summary = f"{state}已持續 {cur_age} 個交易日，預估約 {lo}～{hi} 個交易日後進入盤整"
        conf = "中" if history_ok and (signals or overdue) else "低"
        return {**base, "state": state, "kind": "trend", "eta_days": [lo, hi],
                "eta_dates": [_add_trading_days(last_date, lo), _add_trading_days(last_date, hi)],
                "signals": signals, "summary": summary, "confidence": conf}

    # 目前盤整中：估計何時脫離盤整
    win = close.iloc[-max(cur_age, 10):]
    support, resistance = float(win.min()), float(win.max())
    signals = []
    if w_pct <= 0.2:
        signals.append("布林通道寬度處於一年低檔，波動收斂，常見於變盤前")
    if a_now >= TREND_OFF and adx_s.iloc[-1] > adx_s.iloc[-3]:
        signals.append(f"ADX 回升至 {a_now:.0f}，趨勢可能成形")
    remaining = max(1.0, typ_range - cur_age) * (0.75 ** len(signals))
    overdue = cur_age >= typ_range
    if overdue:
        lo, hi = 1, 5
        summary = (f"盤整已持續 {cur_age} 個交易日，超過這檔股票過去的典型長度（約 {typ_range} 天），"
                   f"區間約 {support:,.2f}～{resistance:,.2f}，隨時可能變盤，但無法確定時點")
    else:
        lo = max(1, int(round(remaining * 0.6)))
        hi = max(lo + 2, int(round(remaining * 1.4)))
        summary = (f"盤整中，已持續 {cur_age} 個交易日；區間約 {support:,.2f}～{resistance:,.2f}，"
                   f"預估約 {lo}～{hi} 個交易日後可能脫離盤整")
    return {**base, "state": "盤整中", "kind": "range", "eta_days": [lo, hi],
            "eta_dates": [_add_trading_days(last_date, lo), _add_trading_days(last_date, hi)],
            "support": round(support, 2), "resistance": round(resistance, 2),
            "signals": signals, "summary": summary, "confidence": "中" if history_ok and signals else "低"}
