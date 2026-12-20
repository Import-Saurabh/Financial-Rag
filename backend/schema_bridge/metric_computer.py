from typing import List, Dict, Any

def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def compute_metrics(pl_rows: List[Dict[str, Any]], bs_rows: List[Dict[str, Any]], cf_rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    """
    Computes derived financial metrics from base Schema Bridge / API data.

    Returns dict keyed by period_end with computed metrics (rounded to 2 dp):
    - EBITDA & EBIT (auto-detecting Screener pre-D&A operating_profit vs post-D&A EBIT)
    - ROE = Net Profit / Total Equity × 100 (falling back to equity_capital + reserves)
    - ROCE = EBIT / (Total Equity + Borrowings) × 100
    - Net Profit Margin = Net Profit / Revenue × 100
    - Operating Profit Margin = Operating Profit / Revenue × 100
    - Debt/Equity = Borrowings / Total Equity
    - FCF Margin = Free Cash Flow / Revenue × 100
    """
    metrics_by_period: Dict[str, Dict[str, float]] = {}

    # Organize data by period_end (skip None values so earlier statements aren't clobbered)
    data_by_period: Dict[str, Dict[str, Any]] = {}
    for rows in (pl_rows, bs_rows, cf_rows):
        for row in rows:
            period = row.get("period_end")
            if not period:
                continue
            bucket = data_by_period.setdefault(str(period), {})
            for k, v in row.items():
                if v is not None or k not in bucket:
                    bucket[k] = v

    for period, data in data_by_period.items():
        computed: Dict[str, float] = {}

        op_profit = _to_float(data.get("operating_profit"))
        depreciation = _to_float(data.get("depreciation"))
        interest = _to_float(data.get("interest"))
        other_income = _to_float(data.get("other_income"))
        pbt = _to_float(data.get("profit_before_tax"))
        net_profit = _to_float(data.get("net_profit"))
        sales = _to_float(data.get("sales"))
        fcf = _to_float(data.get("free_cash_flow"))

        total_equity = _to_float(data.get("total_equity"))
        if total_equity is None:
            eq_cap = _to_float(data.get("equity_capital"))
            reserves = _to_float(data.get("reserves"))
            if eq_cap is not None or reserves is not None:
                total_equity = (eq_cap or 0.0) + (reserves or 0.0)

        total_borrowings = _to_float(data.get("total_borrowings"))
        if total_borrowings is None:
            total_borrowings = _to_float(data.get("borrowings"))

        # EBITDA / EBIT: detect Screener convention (operating_profit - dep - int + oi ≈ pbt)
        ebit: float | None = None
        if op_profit is not None and depreciation is not None:
            oi_val = other_income or 0.0
            int_val = interest or 0.0
            if pbt is not None and abs((op_profit + oi_val - int_val - depreciation) - pbt) <= max(2.0, abs(pbt) * 0.02):
                computed["EBITDA"] = round(op_profit, 2)
                ebit = round(op_profit - depreciation, 2)
                computed["EBIT"] = ebit
            elif pbt is not None and abs((op_profit + oi_val - int_val) - pbt) <= max(2.0, abs(pbt) * 0.02):
                ebit = round(op_profit, 2)
                computed["EBIT"] = ebit
                computed["EBITDA"] = round(op_profit + depreciation, 2)
            else:
                computed["EBITDA"] = round(op_profit + depreciation, 2)
                ebit = op_profit
        elif op_profit is not None:
            ebit = op_profit

        # ROE = Net Profit / Total Equity × 100
        if net_profit is not None and total_equity:
            computed["ROE"] = round((net_profit / total_equity) * 100.0, 2)

        # ROCE = EBIT / Capital Employed (Equity + Borrowings) × 100
        if ebit is not None and total_equity is not None and total_borrowings is not None:
            cap_employed = total_equity + total_borrowings
            if cap_employed > 0:
                computed["ROCE"] = round((ebit / cap_employed) * 100.0, 2)

        # Net Profit Margin = Net Profit / Sales × 100
        if net_profit is not None and sales:
            computed["Net Profit Margin"] = round((net_profit / sales) * 100.0, 2)

        # Operating Profit Margin = Operating Profit / Sales × 100
        if op_profit is not None and sales:
            computed["Operating Profit Margin"] = round((op_profit / sales) * 100.0, 2)

        # Debt/Equity = Total Borrowings / Total Equity
        if total_borrowings is not None and total_equity:
            computed["Debt/Equity"] = round(total_borrowings / total_equity, 2)

        # FCF Margin = Free Cash Flow / Sales × 100
        if fcf is not None and sales:
            computed["FCF Margin"] = round((fcf / sales) * 100.0, 2)

        metrics_by_period[period] = computed

    return metrics_by_period
