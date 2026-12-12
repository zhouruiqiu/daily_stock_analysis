"""Published earnings and company guidance, joined by issuer and reporting period."""

from datetime import date
from functools import lru_cache

import pandas as pd

from src.services.screening.snapshot import _eastmoney_get


@lru_cache(maxsize=12)
def _quarter(session: date, period: str, forecast: bool) -> pd.DataFrame:
    # The session is part of the cache key: new filings become eligible on the next run.
    key = "REPORT_DATE" if forecast else "REPORTDATE"
    columns = ("PREDICT_FINANCE_CODE,PREDICT_AMT_UPPER" if forecast
               else "UPDATE_DATE,PARENT_NETPROFIT,SJLTZ,YSTZ,PUBLISHNAME")
    params = {
        "reportName": "RPT_PUBLIC_OP_NEWPREDICT" if forecast else "RPT_LICO_FN_CPD",
        "columns": f"SECURITY_CODE,{key},NOTICE_DATE,{columns}",
        "filter": f"({key}='{period}')" + '(SECURITY_TYPE_CODE in ("058001001","058001008"))',
        "sortColumns": "SECURITY_CODE,PREDICT_FINANCE_CODE" if forecast else "SECURITY_CODE",
        "sortTypes": "1,1" if forecast else "1", "pageSize": 500,
    }
    records = []
    for page in range(1, 51):
        payload = _eastmoney_get(
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            params={**params, "pageNumber": page}, timeout=8,
        ).json()
        result = payload.get("result")
        if not result:
            if payload.get("code") == 9201 and page == 1:  # No filings yet.
                return pd.DataFrame()
            raise RuntimeError("Earnings data unavailable")
        records.extend(result["data"])
        if page >= int(result["pages"]):
            break
    if len(records) != int(result["count"]):
        raise RuntimeError("Incomplete earnings data")
    if not records:
        return pd.DataFrame()
    frame = pd.DataFrame(records).rename(columns={"SECURITY_CODE": "code", key: "period"})
    frame = frame[frame.code.str.fullmatch(r"[0-9]{6}", na=False)].copy()
    frame["period"] = pd.to_datetime(frame["period"]).dt.normalize()
    frame["NOTICE_DATE"] = pd.to_datetime(frame["NOTICE_DATE"], errors="coerce")
    if not frame.period.eq(pd.Timestamp(period)).all():
        raise RuntimeError("Unexpected earnings period")
    if forecast:
        # 004 is attributable net profit. EPS, recurring and total earnings use different units/bases.
        frame = frame[frame.PREDICT_FINANCE_CODE.eq("004")].copy()
        frame["PREDICT_AMT_UPPER"] = pd.to_numeric(frame.PREDICT_AMT_UPPER, errors="coerce")
    else:
        for column in ("PARENT_NETPROFIT", "SJLTZ", "YSTZ"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        updated = pd.to_datetime(frame.UPDATE_DATE, errors="coerce")
        frame = frame[updated.isna() | (updated <= pd.Timestamp(session))]
    return frame[frame.NOTICE_DATE <= pd.Timestamp(session)].copy()


def published_reports(session: date) -> pd.DataFrame:
    current = pd.Timestamp(session).to_period("Q")
    quarters = [current - 1, current - 2]
    # In April, Q1 and the previous annual report are both being disclosed.
    if current.quarter == 2:
        quarters.append(current - 3)
    frames = []
    for q in quarters:
        batch = _quarter(session, q.end_time.date().isoformat(), False)
        frames.append(batch)
    reports = pd.concat(frames, ignore_index=True)
    if reports.empty:
        raise RuntimeError("No published financial reports")
    reports = reports.sort_values(["period", "NOTICE_DATE"]).drop_duplicates("code", keep="last")
    return reports.rename(columns={"NOTICE_DATE": "reported", "PARENT_NETPROFIT": "profit",
                                   "SJLTZ": "growth", "YSTZ": "revenue_growth", "PUBLISHNAME": "sector"})


def earnings_candidates(frame: pd.DataFrame, session: date, rule: str) -> pd.DataFrame:
    reports = published_reports(session)
    data = frame.merge(reports, on="code", how="inner", validate="one_to_one")
    if data.empty:
        raise RuntimeError("No matching earnings records")
    data = data[data.profit.gt(0)].copy()
    if rule == "peg_growth":
        data = data[data.growth.between(15, 100) & data.revenue_growth.gt(0)].copy()
        peg = pd.to_numeric(data.pe_ratio, errors="coerce") / data.growth
        data["signal"] = -peg
        data["reason"] = [
            f"{r.period.date()} 归母净利润同比 {r.growth:+.1f}%，营收同比 {r.revenue_growth:+.1f}%，PEG {-r.signal:.2f}"
            for r in data.itertuples()
        ]
        return data[peg.gt(0) & peg.le(1)]

    recent = data[data.reported >= pd.Timestamp(session) - pd.Timedelta(days=90)]
    if recent.empty:
        return recent
    guides = pd.concat([_quarter(session, period.date().isoformat(), True) for period in recent.period.unique()],
                       ignore_index=True)
    if guides.empty:
        return recent.iloc[:0]
    pairs = recent.merge(guides, on=["code", "period"], how="inner")
    pairs = pairs[pairs.NOTICE_DATE < pairs.reported].sort_values("NOTICE_DATE").drop_duplicates("code", keep="last")
    pairs = pairs[pairs.PREDICT_AMT_UPPER.gt(0)].copy()
    pairs["signal"] = (pairs.profit / pairs.PREDICT_AMT_UPPER - 1) * 100
    pairs["reason"] = [
        f"{r.reported.date()} 披露，归母净利润超过同报告期公司预告上限 {r.signal:.1f}%"
        for r in pairs.itertuples()
    ]
    return pairs[pairs.signal >= 5]
