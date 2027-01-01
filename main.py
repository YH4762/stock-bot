import os
import re
import math
import time
from datetime import datetime, timedelta, timezone
import pandas as pd
import requests
import OpenDartReader

# -----------------------------------------------------------
# 1. 설정 및 초기화 (한국 시간 KST 고정 + API 호출 한도 관리)
# -----------------------------------------------------------
KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
print(f"🚀 시스템 가동 시작... ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST)")

DART_API_KEY = os.environ.get("DART_API_KEY")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL")
MUTE_SLACK = os.environ.get("MUTE_SLACK", "false").strip().lower() == "true"
FORCE_OVERWRITE = os.environ.get("FORCE_OVERWRITE", "false").strip().lower() == "true"
MAX_API_CALLS = int(os.environ.get("MAX_API_CALLS", "9000"))

api_call_count = 0
rate_limit_hit = False

FILE_NAME = "financial_db.csv"
CSV_COLUMNS = [
    "corp_code", "corp_name", "year", "quarter",
    "매출액", "영업이익", "순이익", "영업현금흐름", "수주잔고", "수주잔고_증감",
    "rcept_no",  # 마지막으로 처리·저장한 공시 접수번호 (dedupe key: corp_code+year+quarter+rcept_no)
]

REPRT_CODE_MAP = {
    "1Q": "11013", "2Q": "11012", "3Q": "11014", "4Q": "11011",
}

# -----------------------------------------------------------
# 1-1. 계정 매칭 규칙 (XBRL 표준 account_id 우선 → 계정명 보조)
#   - 반기/분기 보고서의 (포괄)손익계산서 thstrm_amount 는 '3개월' 금액,
#     thstrm_add_amount 는 연초부터 누적 금액이다.
#   - 현금흐름표(CF)는 분기/반기 보고서에서도 thstrm_amount 가 기간 누적(YTD)이다.
# -----------------------------------------------------------
REVENUE_SPEC = {
    "ids": ["ifrs-full_Revenue", "ifrs_Revenue", "dart_Revenue"],
    "names": ["매출액", "수익", "영업수익", "수익(매출액)", "매출", "영업매출액", "순영업수익", "보험수익", "보험료수익"],
    "contains": ["매출액", "영업수익", "수익(매출액)"],
    "exclude": ["원가", "비용", "차감", "에 대한", "기타수익", "금융수익", "법인세", "증감"],
}
OP_SPEC = {
    "ids": ["dart_OperatingIncomeLoss", "ifrs-full_OperatingIncomeLoss", "ifrs-full_ProfitLossFromOperatingActivities"],
    "names": ["영업이익", "영업이익(손실)", "영업손익", "영업손익(손실)"],
    "contains": ["영업이익"],
    "exclude": ["률", "증감", "대비"],
}
NET_SPEC = {
    "ids": ["ifrs-full_ProfitLoss"],
    "names": ["당기순이익(손실)", "당기순이익", "분기순이익(손실)", "분기순이익",
              "반기순이익(손실)", "반기순이익", "당기순손익", "분기순손익", "반기순손익"],
    "contains": ["당기순이익", "분기순이익", "반기순이익"],
    "exclude": ["지배", "비지배", "주당", "증감", "률"],
}
CF_SPEC = {
    "ids": ["ifrs-full_CashFlowsFromUsedInOperatingActivities", "ifrs_CashFlowsFromUsedInOperatingActivities"],
    "names": ["영업활동현금흐름", "영업활동으로인한현금흐름", "영업활동으로 인한 현금흐름", "영업활동에서의현금흐름",
              "영업활동으로부터의현금흐름", "영업활동에의한현금흐름", "영업활동순현금흐름", "영업활동으로 인한 순현금흐름"],
    "contains": ["영업활동"],
    "exclude": ["증감", "순증", "증가", "감소", "유출", "유입", "현금및현금성자산"],
}

# 적재 전 Validation 게이트 기준 (수정요청서 ④)
UNIT_ABS_LIMIT = 1e15          # 1,000조 원 이상은 단위 폭증 오류로 차단
JUMP_RATIO_LIMIT = 100         # 직전 4분기 중앙값 대비 100배 이상 급등 경고
JUMP_MEDIAN_FLOOR = 1e9        # (보강) 중앙값 10억 미만이면 급등 판정 보류
JUMP_VALUE_FLOOR = 1e11        # (보강) 신규 값 1,000억 미만이면 급등 판정 보류
ZERO_REV_RATIO_LIMIT = 0.10    # 단일 분기 매출액 0.0 비율 10% 초과 시 경고
FOURQ_SUSPECT_LIMIT = 0.05     # 4Q > 1Q+2Q+3Q 비율 5% 초과 시 경고

STATS_KEYS = [
    "saved", "skipped", "errors", "skipped_empty", "unmatched_all_zero",
    "4q_adjusted", "missing_prior_q", "4q_suspect", "cum_fallback",
    "unit_blocked", "jump_warn", "neg_rev", "guard_keeps", "amendment_silent", "rcept_dedupe_skipped",
]
stats = {k: 0 for k in STATS_KEYS}
warn_samples = []   # Slack 경고 요약에 넣을 표본 (최대 30개)


def add_warn(msg):
    if len(warn_samples) < 30:
        warn_samples.append(msg)


def send_slack(msg):
    if MUTE_SLACK:
        return
    if SLACK_WEBHOOK_URL:
        try:
            response = requests.post(SLACK_WEBHOOK_URL, json={"text": msg}, timeout=10)
            if response.status_code != 200:
                print(f"⚠️ 슬랙 전송 응답 이상: {response.status_code}, {response.text}")
        except Exception as e:
            print(f"❌ 슬랙 전송 에러: {e}")


if not DART_API_KEY:
    print("❌ [오류] DART_API_KEY 환경변수가 없습니다.")
    exit(1)

try:
    dart = OpenDartReader(DART_API_KEY.strip())
except Exception as e:
    print(f"❌ [오류] DART 연결 실패: {e}")
    exit(1)

# -----------------------------------------------------------
# 2. 유틸리티 함수
# -----------------------------------------------------------
def str_to_float(text):
    if text is None:
        return 0.0
    try:
        if pd.isna(text):
            return 0.0
    except (TypeError, ValueError):
        pass
    s = str(text).strip().replace(",", "")
    if s in ("", "-", "None", "nan"):
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return 0.0


def is_blank(v):
    return v is None or (isinstance(v, float) and math.isnan(v))


def is_zero_or_missing(v):
    return is_blank(v) or v == 0


def norm_rcept(v):
    """접수번호(rcept_no) 정규화: NaN → '', float 표기 '.0' 제거"""
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(v).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s


def format_diff(val):
    v = int(round(val))
    return f"(+{v:,})" if v > 0 else f"({v:,})" if v < 0 else "(-)"


def get_period_from_name(report_nm):
    if "1분기" in report_nm:
        return "1Q"
    elif "반기" in report_nm:
        return "2Q"
    elif "3분기" in report_nm:
        return "3Q"
    elif "사업보고서" in report_nm:
        return "4Q"
    # DART 표준 표기: "분기보고서 (2026.03)" -> 1Q, "분기보고서 (2026.09)" -> 3Q
    m = re.search(r"\((\d{4})\.(\d{2})\)", report_nm)
    if m and "분기보고서" in report_nm:
        return {"03": "1Q", "06": "2Q", "09": "3Q", "12": "4Q"}.get(m.group(2))
    return None


def fetch_dart_with_limit(func, *args, retries=2, delay=1.0, **kwargs):
    """DART API 호출 횟수 추적, 020(한도초과) 감지 및 자동 재시도 (공시 목록 조회용)"""
    global api_call_count, rate_limit_hit
    if api_call_count >= MAX_API_CALLS:
        rate_limit_hit = True
        raise RuntimeError(f"안전 호출 한도 도달 ({api_call_count}/{MAX_API_CALLS})")

    for attempt in range(retries + 1):
        api_call_count += 1
        try:
            return func(*args, **kwargs)
        except Exception as e:
            err_msg = str(e)
            if "020" in err_msg or "사용한도" in err_msg or "초과" in err_msg:
                rate_limit_hit = True
                raise RuntimeError(f"DART 일일 API 한도 초과 감지: {err_msg}")
            if attempt < retries:
                time.sleep(delay * (attempt + 1))
            else:
                raise e


# -----------------------------------------------------------
# 2-1. DART 재무제표 API 직접 호출 (상태코드 처리: 000 정상 / 013 없음 / 020 한도초과)
# -----------------------------------------------------------
DART_API_BASE = "https://opendart.fss.or.kr/api"


def dart_api_get(endpoint, params, retries=2):
    global api_call_count, rate_limit_hit
    if api_call_count >= MAX_API_CALLS:
        rate_limit_hit = True
        raise RuntimeError(f"안전 호출 한도 도달 ({api_call_count}/{MAX_API_CALLS})")
    p = dict(params)
    p["crtfc_key"] = DART_API_KEY.strip()
    url = f"{DART_API_BASE}/{endpoint}.json"
    for attempt in range(retries + 1):
        api_call_count += 1
        try:
            r = requests.get(url, params=p, timeout=30)
            jo = r.json()
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"DART {endpoint} 호출 실패: {e}")
        status = str(jo.get("status", ""))
        if status == "000":
            return jo.get("list", [])
        if status == "013":      # 조회된 데이터 없음 (해당 fs_div 재무제표 미제출 등)
            return []
        if status == "020":      # 요청 제한 초과
            rate_limit_hit = True
            raise RuntimeError("DART 일일 API 한도 초과(020)")
        msg = jo.get("message", "")
        print(f"   ⚠️ DART {endpoint} status={status} message={msg}")
        return []
    return []


def fetch_all_statements(corp_code, year, reprt_code, fs_div):
    """단일회사 전체 재무제표 (손익계산서·현금흐름표 포함)"""
    rows = dart_api_get("fnlttSinglAcntAll", {
        "corp_code": corp_code, "bsns_year": str(year),
        "reprt_code": reprt_code, "fs_div": fs_div,
    })
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def fetch_summary_statements(corp_code, year, reprt_code):
    """단일회사 주요계정 (전체 재무제표가 비어 있을 때만 보조로 사용)"""
    rows = dart_api_get("fnlttSinglAcnt", {
        "corp_code": corp_code, "bsns_year": str(year), "reprt_code": reprt_code,
    })
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def _norm_name(s):
    return re.sub(r"\s+", "", str(s if s is not None else ""))


def _iter_fs_groups(fs_df):
    """요약 API 응답처럼 CFS/OFS 가 한 표에 섞여 있으면 CFS → OFS 순으로 나눠 준다."""
    if "fs_div" in fs_df.columns and fs_df["fs_div"].notna().any():
        for div in ("CFS", "OFS"):
            sub = fs_df[fs_df["fs_div"].astype(str).str.strip() == div]
            if not sub.empty:
                yield div, sub
    else:
        yield "", fs_df


def _result_from_row(row, fs_div):
    return {
        "cur": str_to_float(row.get("thstrm_amount")),
        "add": str_to_float(row.get("thstrm_add_amount")) if "thstrm_add_amount" in row.index else 0.0,
        "prev": str_to_float(row.get("frmtrm_amount")),
        "account_id": str(row.get("account_id", "") or ""),
        "account_nm": str(row.get("account_nm", "") or ""),
        "fs_div": fs_div,
    }


def extract_metric(fs_df, spec, sj_divs=("IS", "CIS")):
    """account_id 우선 → 계정명 완전일치 → 계정명 부분일치(제외어 적용) 순으로 계정 금액을 찾는다.
    반환: {'cur','add','prev','account_id','account_nm','fs_div'} 또는 None"""
    if fs_df is None or fs_df.empty or "account_nm" not in fs_df.columns:
        return None
    ids = [i.strip().lower() for i in spec.get("ids", [])]
    exact = [_norm_name(n) for n in spec.get("names", [])]
    contains = [_norm_name(n) for n in spec.get("contains", [])]
    exclude = [_norm_name(n) for n in spec.get("exclude", [])]

    weak = None
    for fs_div, group in _iter_fs_groups(fs_df):
        if "sj_div" in group.columns:
            g = group[group["sj_div"].astype(str).str.strip().isin(sj_divs)]
        else:
            g = group
        if g.empty:
            continue
        # 1) XBRL 표준 계정 ID
        if ids and "account_id" in g.columns:
            aid = g["account_id"].astype(str).str.strip().str.lower()
            hit = g[aid.isin(ids)]
            if not hit.empty:
                res = _result_from_row(hit.iloc[0], fs_div)
                if res["cur"] != 0.0 or res["add"] != 0.0:
                    return res
                weak = weak or res
        nm = g["account_nm"].map(_norm_name)
        # 2) 계정명 완전 일치
        for cand in exact:
            hit = g[nm == cand]
            if not hit.empty:
                res = _result_from_row(hit.iloc[0], fs_div)
                if res["cur"] != 0.0 or res["add"] != 0.0:
                    return res
                weak = weak or res
        # 3) 계정명 부분 일치 (제외어 필터)
        for cand in contains:
            hit = g[nm.str.contains(re.escape(cand), na=False)]
            if exclude and not hit.empty:
                keep = ~hit["account_nm"].map(_norm_name).map(lambda s: any(x in s for x in exclude))
                hit = hit[keep]
            if not hit.empty:
                res = _result_from_row(hit.iloc[0], fs_div)
                if res["cur"] != 0.0 or res["add"] != 0.0:
                    return res
                weak = weak or res
    return weak


# -----------------------------------------------------------
# 2-2. 분기 값 확정 로직 (2Q/3Q 누적 폴백 · 4Q 단독 차감)
# -----------------------------------------------------------
PRIOR_Q_LABEL = {"1Q": (), "2Q": ("1Q",), "3Q": ("1Q", "2Q"), "4Q": ("1Q", "2Q", "3Q")}


def resolve_interim_value(res, code, year, quarter, metric_key, label, corp_name, values_by_key):
    """2Q/3Q: thstrm_amount(3개월) 가 0/누락이면 누적(thstrm_add_amount) - 선행 분기 합으로 보정."""
    cur = res["cur"] if res else 0.0
    add = res["add"] if res else 0.0
    if cur != 0.0 or add == 0.0:
        return cur
    priors = PRIOR_Q_LABEL.get(quarter, ())
    vals = []
    for q in priors:
        v = values_by_key.get((code, year, q), {}).get(metric_key)
        if is_zero_or_missing(v):
            print(f"   ⚠️ flag_cum_fallback_blocked: {corp_name} {year} {quarter} {label} "
                  f"누적({add:,.0f}) 보정 불가 - 선행 {q} 값 없음/0")
            return cur
        vals.append(v)
    new_val = add - sum(vals)
    print(f"   🔧 {corp_name} {year} {quarter} {label} 3개월값 0 → 누적 {add:,.0f} - 선행분기 {sum(vals):,.0f} = {new_val:,.0f} 로 보정")
    stats["cum_fallback"] += 1
    return new_val


def resolve_annual_to_4q(res, code, year, metric_key, label, corp_name, values_by_key):
    """4Q(사업보고서): 4Q_단독 = 연간 - (1Q + 2Q + 3Q). 하나라도 0/누락이면 차감하지 않고 연간값 보존."""
    annual = res["cur"] if res else 0.0
    if annual == 0.0:
        return 0.0
    priors = []
    for q in ("1Q", "2Q", "3Q"):
        v = values_by_key.get((code, year, q), {}).get(metric_key)
        if is_zero_or_missing(v):
            print(f"   ⚠️ flag_missing_prior_q: {corp_name} {year} 4Q {label} - {q} 값 없음/0 → 차감 금지, 연간값({annual:,.0f}) 보존")
            stats["missing_prior_q"] += 1
            return annual
        priors.append(v)
    prior_sum = sum(priors)
    adj = annual - prior_sum
    if adj > prior_sum:
        print(f"   ⚠️ WARNING: 4Q_CUMULATIVE_SUSPECT {corp_name} {year} 4Q {label} "
              f"4Q_단독 {adj:,.0f} > 1Q~3Q 합 {prior_sum:,.0f} (연간 {annual:,.0f})")
        stats["4q_suspect"] += 1
        add_warn(f"{corp_name} {year} 4Q {label}: 4Q_단독 {adj:,.0f} > 1Q~3Q 합 {prior_sum:,.0f}")
    print(f"   🔧 {corp_name} {year} 4Q {label} 연간 {annual:,.0f} - 1Q~3Q {prior_sum:,.0f} = {adj:,.0f}")
    stats["4q_adjusted"] += 1
    return adj


# -----------------------------------------------------------
# 2-3. 적재 전 Validation 게이트
# -----------------------------------------------------------
def prior_quarter_keys(year, quarter):
    """직전 4개 분기의 (year, quarter) 목록"""
    order = ["1Q", "2Q", "3Q", "4Q"]
    idx = order.index(quarter)
    out = []
    y = year
    i = idx - 1
    while len(out) < 4:
        if i < 0:
            y -= 1
            i = 3
        out.append((y, order[i]))
        i -= 1
    return out


def prior_median(code, year, quarter, metric_key, values_by_key):
    vals = []
    for (py, pq) in prior_quarter_keys(year, quarter):
        v = values_by_key.get((code, py, pq), {}).get(metric_key)
        if not is_blank(v) and v != 0:
            vals.append(abs(v))
    if len(vals) < 3:
        return None
    vals.sort()
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def validate_metric(val, metric_key, label, code, year, quarter, corp_name, values_by_key):
    """단위 폭증 차단(>=1e15) → NaN(적재 보류). 100배 급등·음수 매출은 경고 기록."""
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return val
    if abs(val) >= UNIT_ABS_LIMIT:
        print(f"   ⛔ 단위 폭증 차단: {corp_name}({code}) {year} {quarter} {label}={val:,.0f} "
              f"(>= {UNIT_ABS_LIMIT:,.0f}) → 적재 보류(NaN)")
        stats["unit_blocked"] += 1
        add_warn(f"{corp_name} {year} {quarter} {label} 단위 폭증 차단({val:,.0f})")
        return float("nan")
    med = prior_median(code, year, quarter, metric_key, values_by_key)
    if (med is not None and med >= JUMP_MEDIAN_FLOOR and val >= JUMP_VALUE_FLOOR
            and abs(val) > med * JUMP_RATIO_LIMIT):
        print(f"   ⚠️ WARNING: {metric_key.upper()}_JUMP_100X {corp_name}({code}) {year} {quarter} "
              f"{label}={val:,.0f} vs 직전 4분기 중앙값 {med:,.0f} ({abs(val)/med:,.0f}배)")
        stats["jump_warn"] += 1
        add_warn(f"{corp_name} {year} {quarter} {label} 급등 경고 {abs(val)/med:,.0f}배")
    if metric_key == "rev" and val < 0:
        print(f"   ⚠️ flag_neg_rev: {corp_name}({code}) {year} {quarter} 매출액 {val:,.0f}")
        stats["neg_rev"] += 1
        add_warn(f"{corp_name} {year} {quarter} 음수 매출 {val:,.0f}")
    return val


# -----------------------------------------------------------
# 2-4. 보고서 1건 분석 (DART 조회 → 계정 추출 → 분기 보정 → 검증)
# -----------------------------------------------------------
def analyze_report(corp_code, corp_name, year, quarter, values_by_key):
    """반환: dict(metrics, fs_src, matched) 또는 None(데이터 없음)"""
    reprt_code = REPRT_CODE_MAP[quarter]

    # 1) 전체 재무제표(CF 포함) CFS → OFS → (비어 있으면) 주요계정 요약 순으로 조회
    fs = None
    fs_src = ""
    for fs_div in ("CFS", "OFS"):
        df = fetch_all_statements(corp_code, year, reprt_code, fs_div)
        if df is not None and not df.empty:
            fs = df
            fs_src = f"finstate_all:{fs_div}"
            break
    if fs is None:
        df = fetch_summary_statements(corp_code, year, reprt_code)
        if df is not None and not df.empty:
            fs = df
            fs_src = "finstate:summary"
    if fs is None:
        return None

    rev_res = extract_metric(fs, REVENUE_SPEC, ("IS", "CIS"))
    op_res = extract_metric(fs, OP_SPEC, ("IS", "CIS"))
    net_res = extract_metric(fs, NET_SPEC, ("IS", "CIS"))
    cf_res = extract_metric(fs, CF_SPEC, ("CF",))

    metrics = {
        "rev": rev_res["cur"] if rev_res else 0.0,
        "op": op_res["cur"] if op_res else 0.0,
        "net": net_res["cur"] if net_res else 0.0,
        "cf": cf_res["cur"] if cf_res else 0.0,
    }

    if quarter in ("2Q", "3Q"):
        metrics["rev"] = resolve_interim_value(rev_res, corp_code, year, quarter, "rev", "매출액", corp_name, values_by_key)
        metrics["op"] = resolve_interim_value(op_res, corp_code, year, quarter, "op", "영업이익", corp_name, values_by_key)
        metrics["net"] = resolve_interim_value(net_res, corp_code, year, quarter, "net", "순이익", corp_name, values_by_key)
    elif quarter == "4Q":
        metrics["rev"] = resolve_annual_to_4q(rev_res, corp_code, year, "rev", "매출액", corp_name, values_by_key)
        metrics["op"] = resolve_annual_to_4q(op_res, corp_code, year, "op", "영업이익", corp_name, values_by_key)
        metrics["net"] = resolve_annual_to_4q(net_res, corp_code, year, "net", "순이익", corp_name, values_by_key)

    return {"metrics": metrics, "fs_src": fs_src, "matched": {
        "rev": rev_res, "op": op_res, "net": net_res, "cf": cf_res,
    }}


def build_row(corp_code, corp_name, year, quarter, metrics, old_vals):
    """검증 게이트 + Upsert 가드 후 저장 행(dict)을 만든다."""
    keys = (("rev", "매출액"), ("op", "영업이익"), ("net", "순이익"), ("cf", "영업현금흐름"))
    # 행 단위 단위 폭증 차단: 한 지표라도 1,000조 이상이면 그 보고서 행 전체가 단위 오류이므로 적재 보류(NaN)
    bad = []
    for key, label in keys:
        v = metrics.get(key, 0.0)
        if not is_blank(v) and abs(v) >= UNIT_ABS_LIMIT:
            bad.append(f"{label}={v:,.0f}")
    if bad:
        print(f"   ⛔ 단위 폭증 차단(행 전체 적재 보류): {corp_name}({corp_code}) {year} {quarter} "
              f"{' · '.join(bad)} → 4개 지표 NaN")
        stats["unit_blocked"] += 1
        add_warn(f"{corp_name} {year} {quarter} 단위 폭증 차단({' · '.join(bad)}) → NaN")
        return {"rev": float("nan"), "op": float("nan"), "net": float("nan"),
                "cf": float("nan"), "quarantined": True}

    out = {"quarantined": False}
    for key, label in keys:
        v = validate_metric(metrics.get(key, 0.0), key, label, corp_code, year, quarter, corp_name, values_by_key=_VALUES)
        # Upsert 가드: 기존 정상값(>0)을 0.0 으로 덮어쓰지 않는다 (기재정정 재수집 대비)
        old = old_vals.get(key) if old_vals else None
        if (v == 0.0) and (old is not None) and (not is_blank(old)) and old > 0:
            print(f"   🛡️ Upsert 가드: {corp_name} {year} {quarter} {label} 신규 0.0 vs 기존 {old:,.0f} → 기존값 유지")
            stats["guard_keeps"] += 1
            v = old
        out[key] = v
    return out


def save_to_csv(df_base, rows):
    if not rows:
        return df_base
    df_new = pd.DataFrame(rows, columns=CSV_COLUMNS)
    df_combined = pd.concat([df_base, df_new], ignore_index=True)
    df_combined["corp_code"] = df_combined["corp_code"].astype(str).str.strip().str.zfill(8)
    df_combined["year"] = pd.to_numeric(df_combined["year"], errors="coerce").fillna(0).astype(int)
    df_combined["quarter"] = df_combined["quarter"].astype(str).str.strip()
    if "rcept_no" in df_combined.columns:
        df_combined["rcept_no"] = df_combined["rcept_no"].fillna("").astype(str).str.strip()
    else:
        df_combined["rcept_no"] = ""
    # 기본키 고정: (corp_code, year, quarter) — 중복은 마지막(최신 수집) 행 우선
    df_combined = df_combined.drop_duplicates(subset=["corp_code", "year", "quarter"], keep="last")
    # 사명 통일: corp_code 별 가장 최신 분기 행의 사명을 모든 행에 적용
    q_order = {"1Q": 1, "2Q": 2, "3Q": 3, "4Q": 4}
    tmp = df_combined.assign(_q=df_combined["quarter"].map(lambda x: q_order.get(x, 9)), _y=df_combined["year"])
    tmp = tmp.sort_values(["corp_code", "_y", "_q"])
    latest_name = tmp.groupby("corp_code")["corp_name"].last().to_dict()
    df_combined["corp_name"] = df_combined["corp_code"].map(latest_name).fillna(df_combined["corp_name"])
    df_combined = df_combined.sort_values(["corp_code", "year", "quarter"]).reset_index(drop=True)
    df_combined.to_csv(FILE_NAME, index=False, encoding="utf-8-sig")
    return df_combined


# -----------------------------------------------------------
# 2-5. 진단(VERIFY) 모드
#   START_DATE="VERIFY:00642541-2026-11012;00100601-2026-11012" 형식이면
#   공시 수집 없이 해당 회사·연도·보고서를 새 파서로 분석한 결과만 출력하고 종료.
# -----------------------------------------------------------
def run_verify_mode(spec):
    print(f"🔬 VERIFY 모드: {spec}")
    # 선행 분기 보정을 위해 현재 DB가 있으면 값을 읽는다
    vbk = {}
    if os.path.exists(FILE_NAME):
        try:
            dv = pd.read_csv(FILE_NAME, dtype={"corp_code": str, "rcept_no": str})
        except UnicodeDecodeError:
            dv = pd.read_csv(FILE_NAME, encoding="cp949", dtype={"corp_code": str, "rcept_no": str})
        dv.columns = [c.strip().lstrip("\ufeff") for c in dv.columns]
        for _, r in dv.iterrows():
            vbk[(str(r["corp_code"]).strip().zfill(8), int(r["year"]), str(r["quarter"]).strip())] = {
                "rev": str_to_float(r.get("매출액")), "op": str_to_float(r.get("영업이익")),
                "net": str_to_float(r.get("순이익")), "cf": str_to_float(r.get("영업현금흐름")),
            }
        print(f"   DB({FILE_NAME}) 로드: {len(vbk):,}행")
    for item in [x.strip() for x in spec.split(";") if x.strip()]:
        parts = item.split("-")
        if len(parts) < 3:
            print(f"  ⚠️ 형식 오류: {item}")
            continue
        corp_code, year, reprt_code = parts[0].strip().zfill(8), int(parts[1]), parts[2].strip()
        quarter = {v: k for k, v in REPRT_CODE_MAP.items()}.get(reprt_code, "?")
        print(f"\n===== {corp_code} / {year} / {reprt_code} ({quarter}) =====")
        try:
            res = analyze_report(corp_code, corp_code, year, quarter, vbk)
        except Exception as e:
            print("   ⚠️ 분석 실패:", e)
            continue
        if res is None:
            print("   (DART 응답 없음)")
            continue
        m = res["metrics"]
        print(f"   [fs_src] {res['fs_src']}")
        for k, label in (("rev", "매출액"), ("op", "영업이익"), ("net", "순이익"), ("cf", "영업현금흐름")):
            mr = res["matched"].get(k)
            desc = f"{mr['account_id']} / {mr['account_nm']} / cur={mr['cur']:,.0f} add={mr['add']:,.0f}" if mr else "미매칭"
            print(f"   [raw] {label}: {desc}")
            print(f"   [parsed] {label} = {m.get(k, 0.0):,.0f}")
        # 검증 게이트 통과 결과까지 확인
        try:
            v = validate_metric(m["rev"], "rev", "매출액", corp_code, year, quarter, corp_code, vbk)
            print(f"   [validate] 매출액 최종 = {v:,.0f}")
        except Exception as e:
            print("   ⚠️ 검증 실패:", e)
    print(f"\n🔬 VERIFY 완료 (API 호출 {api_call_count}회)")


# -----------------------------------------------------------
# 2-6. 동시 실행 가드: 다른 Actions 실행이 진행 중이면 이번 실행은 건너뛴다
#   (워크플로의 git pull --rebase -X ours 가 동시 푸시 충들의 충돌을 origin 쪽으로 덮어써
#    백필 결과가 조용히 사라지는 사고를 막는다. GitHub 공개 API만 사용, 인증 불필요)
# -----------------------------------------------------------
def other_runs_active():
    run_id = str(os.environ.get("GITHUB_RUN_ID", "") or "")
    repo = os.environ.get("GITHUB_REPOSITORY", "YH4762/stock-bot")
    url = f"https://api.github.com/repos/{repo}/actions/runs"
    runs = None
    for _attempt in range(3):          # 비인증 공유 IP 레이트리밋(403/429)·일시 오류 대비 재시도
        try:
            r = requests.get(url, params={"per_page": 30}, timeout=15,
                             headers={"Accept": "application/vnd.github+json"})
        except Exception as e:
            print(f"⚠️ 실행 상태 확인 실패({e}) → 재시도")
            time.sleep(5)
            continue
        if r.status_code == 200:
            runs = r.json().get("workflow_runs", [])
            break
        print(f"⚠️ 실행 상태 확인 응답 {r.status_code} → 재시도")
        time.sleep(5)
    if runs is None:
        print("⚠️ 실행 상태 확인 3회 실패 → 가드 없이 계속")
        return []
    out = []
    for run in runs:
        if str(run.get("id")) == run_id:
            continue
        if run.get("status") in ("in_progress", "queued", "waiting", "requested", "pending"):
            out.append(f"{run.get('id')}({run.get('event')}:{run.get('status')},{run.get('head_branch')})")
    return out


# -----------------------------------------------------------
# 3. 공시 검색 기간 설정
# -----------------------------------------------------------
input_start_raw = os.environ.get("START_DATE", "").strip()
if input_start_raw.upper().startswith("VERIFY:"):
    run_verify_mode(input_start_raw.split(":", 1)[1])
    exit(0)

_active_others = other_runs_active()
if _active_others:
    print("⏸️ 다른 Actions 실행이 진행 중이라 이번 실행은 건너뜁니다(동시 CSV 푸시 충돌 방지): " + ", ".join(_active_others))
    exit(0)

input_end = os.environ.get("END_DATE", "").strip()

# 분할 백필용(선택): START_DATE를 "YYYYMMDD:offset:limit" 형식으로 주면 목록의 그 구간만 처리
_start_parts = input_start_raw.split(":")
input_start = _start_parts[0].strip()
if len(_start_parts) > 1 and _start_parts[1].strip():
    os.environ["REPORT_OFFSET"] = _start_parts[1].strip()
if len(_start_parts) > 2 and _start_parts[2].strip():
    os.environ["REPORT_LIMIT"] = _start_parts[2].strip()

end_str = input_end if input_end else now_kst.strftime("%Y%m%d")
start_str = input_start if input_start else (now_kst - timedelta(days=7)).strftime("%Y%m%d")
print(f"📅 검색 기간: {start_str} ~ {end_str} | 강제 덮어쓰기: {FORCE_OVERWRITE} | API 한도: {MAX_API_CALLS:,}회")

try:
    report_list = fetch_dart_with_limit(dart.list, start=start_str, end=end_str, kind="A")
    if report_list is None or report_list.empty:
        print(f"💤 {start_str}~{end_str} 기간 내 정기공시가 없습니다. 종료합니다.")
        exit(0)

    target_reports = report_list[
        (report_list["stock_code"].notnull())
        & (report_list["stock_code"].astype(str).str.strip() != "")
        & (report_list["report_nm"].str.contains("분기보고서|반기보고서|사업보고서", na=False))
    ].copy()

    if "rcept_dt" in target_reports.columns:
        sort_cols = ["rcept_dt"] + (["rcept_no"] if "rcept_no" in target_reports.columns else [])
        target_reports = target_reports.sort_values(sort_cols).reset_index(drop=True)

    # 분할 백필용(선택): REPORT_OFFSET 만큼 건너뛰고 REPORT_LIMIT 건만 처리 (기본값이면 전체)
    report_offset = int(os.environ.get("REPORT_OFFSET", "0") or 0)
    report_limit = int(os.environ.get("REPORT_LIMIT", "0") or 0)
    if report_offset > 0:
        target_reports = target_reports.iloc[report_offset:]
    if report_limit > 0:
        target_reports = target_reports.iloc[:report_limit]
    if report_offset or report_limit:
        print(f"✂️ 분할 처리: offset={report_offset}, limit={report_limit} → {len(target_reports)}건")

    count = len(target_reports)
    if count == 0:
        print("💤 분석할 정기 실적 보고서가 없습니다.")
        exit(0)
    print(f"🔎 총 {count}건의 정기공시 분석 시작")
except Exception as e:
    print(f"❌ 공시 조회 중 오류: {e}")
    exit(1)

# -----------------------------------------------------------
# 4. 기존 DB 로드 및 상세 분석 저장
# -----------------------------------------------------------
if os.path.exists(FILE_NAME):
    try:
        df_existing = pd.read_csv(FILE_NAME, dtype={"corp_code": str, "rcept_no": str})
    except UnicodeDecodeError:
        df_existing = pd.read_csv(FILE_NAME, encoding="cp949", dtype={"corp_code": str, "rcept_no": str})
    df_existing.columns = [c.strip().lstrip("\ufeff") for c in df_existing.columns]
    for col in CSV_COLUMNS:
        if col not in df_existing.columns:
            df_existing[col] = "" if col == "rcept_no" else 0.0
    df_existing = df_existing[CSV_COLUMNS]
    df_existing["corp_code"] = df_existing["corp_code"].astype(str).str.strip().str.zfill(8)
    df_existing["year"] = pd.to_numeric(df_existing["year"], errors="coerce").fillna(0).astype(int)
    df_existing["quarter"] = df_existing["quarter"].astype(str).str.strip()
    # 기본키 고정: 기존 DB에 중복 키가 있으면 마지막 행만 남긴다
    before_dedup = len(df_existing)
    df_existing = df_existing.drop_duplicates(subset=["corp_code", "year", "quarter"], keep="last").reset_index(drop=True)
    if len(df_existing) != before_dedup:
        print(f"🧹 기존 DB 중복 키 {before_dedup - len(df_existing)}건 제거")
else:
    df_existing = pd.DataFrame(columns=CSV_COLUMNS)

existing_keys = set()
existing_backlog = {}
existing_rcept = {}   # (corp_code, year, quarter) -> 마지막으로 처리한 공시 rcept_no
_VALUES = {}   # (corp_code, year, quarter) -> {'rev','op','net','cf'}  (4Q 차감·검증에 사용)
for _, r in df_existing.iterrows():
    k = (r["corp_code"], int(r["year"]), r["quarter"])
    existing_keys.add(k)
    existing_rcept[k] = norm_rcept(r.get("rcept_no"))
    existing_backlog[k] = (
        str_to_float(r.get("수주잔고", 0.0)),
        str_to_float(r.get("수주잔고_증감", 0.0)),
    )
    _VALUES[k] = {
        "rev": str_to_float(r.get("매출액", 0.0)),
        "op": str_to_float(r.get("영업이익", 0.0)),
        "net": str_to_float(r.get("순이익", 0.0)),
        "cf": str_to_float(r.get("영업현금흐름", 0.0)),
    }

# 최신 사명 맵 (같은 corp_code 의 사명 변경 이력이 있어도 항상 최신 사명으로 표시)
latest_name_map = {}
q_ord = {"1Q": 1, "2Q": 2, "3Q": 3, "4Q": 4}
for _, r in df_existing.iterrows():
    k = r["corp_code"]
    cur_key = (int(r["year"]), q_ord.get(r["quarter"], 9))
    if k not in latest_name_map or cur_key >= latest_name_map[k][0]:
        latest_name_map[k] = (cur_key, str(r["corp_name"]).strip())

success_count = 0
skip_count = 0
error_count = 0
saved_zero_rev = 0
new_rows = []
CHECKPOINT_INTERVAL = 20

# 같은 (corp_code, year, quarter) 보고서가 목록에 여러 번(원공시+정정) 있으면 마지막 것만 처리
target_reports["_quarter"] = target_reports["report_nm"].map(get_period_from_name)
target_reports["_year"] = target_reports["report_nm"].str.extract(r"\((\d{4})\.", expand=False)
target_reports = target_reports[target_reports["_quarter"].notna()].copy()

# 1) 처리 대상(job) 목록 구성 — 스킵 조건을 먼저 적용한다
jobs = []
for _, row in target_reports.iterrows():
    corp_name_raw = str(row["corp_name"]).strip()
    corp_code = str(row["corp_code"]).strip().zfill(8)
    report_nm = str(row["report_nm"]).strip()

    quarter = row["_quarter"]
    if not quarter:
        continue

    if pd.isna(row["_year"]):
        year = now_kst.year - 1 if (quarter == "4Q" and now_kst.month <= 4) else now_kst.year
    else:
        year = int(row["_year"])

    is_amendment = "기재정정" in report_nm
    key = (corp_code, year, quarter)
    rcept_no = norm_rcept(row.get("rcept_no"))
    # dedupe key: corp_code + year + quarter + rcept_no — 이미 처리한 동일 공시(정정 포함)는 다시 수집/알림하지 않는다
    same_filing = bool(rcept_no) and existing_rcept.get(key, "") == rcept_no

    if key in existing_keys and not FORCE_OVERWRITE:
        if (not is_amendment) or same_filing:
            if same_filing and is_amendment:
                stats["rcept_dedupe_skipped"] += 1
            skip_count += 1
            continue

    # 최신 사명 유지: 이 보고서가 기존 최신 분기보다 오래된 분기면 기존 최신 사명을 그대로 쓴다
    stored = latest_name_map.get(corp_code)
    if stored and (year, q_ord.get(quarter, 9)) < stored[0]:
        corp_name = stored[1]
    else:
        corp_name = corp_name_raw
        latest_name_map[corp_code] = ((year, q_ord.get(quarter, 9)), corp_name_raw)

    old_vals = _VALUES.get(key) if key in existing_keys else None
    jobs.append({
        "corp_code": corp_code, "corp_name": corp_name, "year": year, "quarter": quarter,
        "is_amendment": is_amendment, "key": key, "rcept_no": rcept_no,
        "same_filing": same_filing, "old_vals": old_vals,
    })

print(f"🧾 처리 대상 {len(jobs)}건 (사전 스킵 {skip_count}건)")

# 2) DART 조회 — 백필(FORCE_OVERWRITE)은 스레드 병렬로 받아 시간을 줄인다. 적용·검증·저장은 반드시 원래 순서대로!
BACKFILL_WORKERS = max(1, int(os.environ.get("PARALLEL_WORKERS", "4") or 4))
executor = None
_futures = None
if FORCE_OVERWRITE and BACKFILL_WORKERS > 1 and len(jobs) > 1:
    from concurrent.futures import ThreadPoolExecutor
    executor = ThreadPoolExecutor(max_workers=BACKFILL_WORKERS)
    _futures = [executor.submit(analyze_report, j["corp_code"], j["corp_name"], j["year"], j["quarter"], _VALUES)
                for j in jobs]
    print(f"⚡ 병렬 조회 시작 (workers={BACKFILL_WORKERS}, 대상 {len(jobs)}건)")


def _iter_results():
    if _futures is not None:
        for j, fut in zip(jobs, _futures):
            try:
                yield j, fut.result(), None
            except Exception as e:
                yield j, None, e
    else:
        for j in jobs:
            try:
                yield j, analyze_report(j["corp_code"], j["corp_name"], j["year"], j["quarter"], _VALUES), None
            except Exception as e:
                yield j, None, e


# 3) 적용·검증·저장 (원래 순서대로)
for job, analyzed, err in _iter_results():
    corp_code, corp_name = job["corp_code"], job["corp_name"]
    year, quarter, key = job["year"], job["quarter"], job["key"]
    is_amendment, rcept_no, same_filing = job["is_amendment"], job["rcept_no"], job["same_filing"]
    old_vals = job["old_vals"]

    if err is not None:
        print(f"   ⚠️ {corp_name} ({year} {quarter}) 에러: {err}")
        error_count += 1
        if rate_limit_hit:
            print("🛑 API 호출 한도 도달로 수집을 안전하게 중단하고 지금까지의 데이터를 저장합니다.")
            send_slack(f"⚠️ *DART API 한도 도달*: {api_call_count:,}회 호출 후 안전 중단 (금일 저장: {success_count}건)")
            break
        continue

    try:
        if analyzed is None:
            skip_count += 1
            continue
        metrics = analyzed["metrics"]
        metrics = build_row(corp_code, corp_name, year, quarter, metrics, old_vals)
        quarantined = metrics.pop("quarantined", False)

        rev, prof, net, cf = metrics["rev"], metrics["op"], metrics["net"], metrics["cf"]
        if (not quarantined) and is_zero_or_missing(rev) and is_zero_or_missing(prof) and is_zero_or_missing(net):
            stats["unmatched_all_zero"] += 1
            print(f"   ⏭️ {corp_name} ({year} {quarter}) 매출·영익·순익 모두 0/미매칭 → 저장 생략 [{analyzed['fs_src']}]")
            skip_count += 1
            continue

        # 수주잔고: 수집 소스가 없어 기존 값 승계. 값이 없거나 0이면 0.0 대신 NaN(미지원)으로 구분 저장
        if key in existing_backlog:
            prev_backlog, prev_backlog_diff = existing_backlog[key]
            if prev_backlog == 0.0:
                prev_backlog = float("nan")
            if prev_backlog_diff == 0.0:
                prev_backlog_diff = float("nan")
        else:
            prev_backlog, prev_backlog_diff = float("nan"), float("nan")

        save_row = {
            "corp_code": corp_code, "corp_name": corp_name, "year": year, "quarter": quarter,
            "매출액": rev, "영업이익": prof, "순이익": net, "영업현금흐름": cf,
            "수주잔고": prev_backlog, "수주잔고_증감": prev_backlog_diff, "rcept_no": rcept_no,
        }
        new_rows.append(save_row)

        # 새 값 기준으로 후속 보고서(4Q 차감·급등 검증·누적 폴백)가 쓰도록 즉시 갱신
        _VALUES[key] = {"rev": rev, "op": prof, "net": net, "cf": cf}
        existing_keys.add(key)
        existing_rcept[key] = rcept_no
        if not is_blank(rev) and rev == 0.0:
            saved_zero_rev += 1

        # Slack: 신규 행은 알림, 기존 행(정정 포함)은 ① 같은 rcept_no 재처리가 아니고 ② 값이 실제로 바뀐 경우에만 알림
        # (단위 폭증으로 적재 보류된 행은 알림 생략 — 요약 경고로만 보고)
        changed = (not quarantined) and (not same_filing)
        if old_vals is not None:
            def _same(a, b):
                if is_blank(a) and is_blank(b):
                    return True
                if is_blank(a) or is_blank(b):
                    return False
                return abs(a - b) < 1.0
            changed = changed and not all(_same(metrics[k], old_vals.get(k)) for k in ("rev", "op", "net", "cf"))
        if changed:
            tag = "[정정] " if is_amendment else ""

            def _fmt(k, v):
                if is_blank(v):
                    return "-"
                txt = f"{int(round(v)):,}원"
                pv = (old_vals or {}).get(k)
                if pv is None:
                    pv = _VALUES.get((corp_code, year - 1, quarter), {}).get(k)
                if pv is not None and not is_blank(pv) and pv != 0:
                    txt += f" {format_diff(v - pv)}"
                return txt

            msg_lines = [
                f"📢 *{tag}{corp_name} {year}년 {quarter} 실적*",
                f"- 매출액: {_fmt('rev', rev)}",
                f"- 영업이익: {_fmt('op', prof)}",
                f"- 순이익: {_fmt('net', net)}",
            ]
            send_slack("\n".join(msg_lines))
        else:
            stats["amendment_silent"] += 1
            print(f"   🔇 {corp_name} ({year} {quarter}) 기존 값과 동일 → Slack 알림 생략")

        print(f"   💾 {corp_name} ({year} {quarter}) 저장 준비 완료 [{analyzed['fs_src']}, API 누적: {api_call_count:,}]")
        success_count += 1

        if len(new_rows) >= CHECKPOINT_INTERVAL:
            df_existing = save_to_csv(df_existing, new_rows)
            new_rows = []
            print(f"   📌 중간 저장 완료 (현재 누적 {len(df_existing):,}행)")

        if _futures is None:
            time.sleep(0.1)

    except Exception as e:
        print(f"   ⚠️ {corp_name} ({year} {quarter}) 에러: {e}")
        error_count += 1
        if rate_limit_hit:
            print("🛑 API 호출 한도 도달로 수집을 안전하게 중단하고 지금까지의 데이터를 저장합니다.")
            send_slack(f"⚠️ *DART API 한도 도달*: {api_call_count:,}회 호출 후 안전 중단 (금일 저장: {success_count}건)")
            break

if executor is not None:
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass

stats["saved"] = success_count
stats["skipped"] = skip_count
stats["errors"] = error_count

# 남은 행 최종 저장
if new_rows:
    df_existing = save_to_csv(df_existing, new_rows)
    print(f"✅ {FILE_NAME} 최종 업데이트 완료 (총 {len(df_existing):,}행)")

# -----------------------------------------------------------
# 5. 파이프라인 품질 게이트 (요약 로그 + Slack 경고)
# -----------------------------------------------------------
total_new = success_count
zero_ratio = (saved_zero_rev / total_new) if total_new else 0.0
fq_total = stats["4q_adjusted"] + stats["missing_prior_q"]
suspect_ratio = (stats["4q_suspect"] / fq_total) if fq_total else 0.0

summary = [
    f"📊 *stock-bot 수집 요약* ({start_str}~{end_str})",
    f"- 대상 {count}건 · 저장 {success_count} · 스킵 {skip_count} · 에러 {error_count} · API {api_call_count:,}회",
    f"- 4Q 단독 차감 {stats['4q_adjusted']}건 / 선행분기 누락 보존 {stats['missing_prior_q']}건 / 4Q_CUMULATIVE_SUSPECT {stats['4q_suspect']}건"
    f" ({suspect_ratio:.1%})",
    f"- 2Q·3Q 누적 폴백 {stats['cum_fallback']}건 · 단위 폭증 차단 {stats['unit_blocked']}건 · 100배 급등 경고 {stats['jump_warn']}건 · 음수 매출 {stats['neg_rev']}건",
    f"- Upsert 가드 유지 {stats['guard_keeps']}건 · 변경없음 알림 생략 {stats['amendment_silent']}건 · 같은 rcept_no 중복 스킵 {stats['rcept_dedupe_skipped']}건 · 전부 0 미매칭 {stats['unmatched_all_zero']}건",
    f"- 단일 분기 매출액 0.0 비율 {zero_ratio:.1%} ({saved_zero_rev}/{total_new})",
]
pipeline_warn = False
if zero_ratio > ZERO_REV_RATIO_LIMIT:
    pipeline_warn = True
    summary.append(f"🚨 WARNING: ZERO_REV_RATIO_EXCEEDED 단일 분기 매출액 0.0 비율 {zero_ratio:.1%} > {ZERO_REV_RATIO_LIMIT:.0%}")
if fq_total and suspect_ratio > FOURQ_SUSPECT_LIMIT:
    summary.append(f"⚠️ WARNING: 4Q_CUMULATIVE_SUSPECT 비율 {suspect_ratio:.1%} > {FOURQ_SUSPECT_LIMIT:.0%}")
if stats["unit_blocked"]:
    summary.append(f"⛔ 단위 폭증 차단 {stats['unit_blocked']}건 (값은 NaN 으로 적재 보류)")
if warn_samples:
    summary.append("· 경고 표본: " + " / ".join(warn_samples[:15]))

summary_text = "\n".join(summary)
print("\n" + summary_text)

# Slack 요약은 대량 저장(백필) 또는 경고가 있을 때만 발송 (정기 실행 소음 방지)
if (success_count >= 20 or pipeline_warn or stats["unit_blocked"] or stats["jump_warn"]
        or stats["neg_rev"] or stats["4q_suspect"]):
    send_slack(summary_text)

print(f"🏁 작업 완료! (신규/덮어쓰기: {success_count}, 스킵: {skip_count}, 에러: {error_count}, 총 API 호출: {api_call_count:,}회)")
