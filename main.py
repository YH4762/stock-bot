import os
import re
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
    "매출액", "영업이익", "순이익", "영업현금흐름", "수주잔고", "수주잔고_증감"
]

REPRT_CODE_MAP = {
    "1Q": "11013", "2Q": "11012", "3Q": "11014", "4Q": "11011",
}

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
    if text is None or pd.isna(text):
        return 0.0
    s = str(text).strip().replace(",", "")
    if s in ("", "-", "None", "nan"):
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return 0.0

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

def has_3m_standalone_row(fs_df):
    if fs_df is None or fs_df.empty or "thstrm_nm" not in fs_df.columns:
        return False
    t_nm = fs_df["thstrm_nm"].astype(str)
    mask = t_nm.str.contains("3개월|분기", na=False) & ~t_nm.str.contains("누적|반기", na=False)
    return bool(mask.any())

def fetch_dart_with_limit(func, *args, retries=2, delay=1.0, **kwargs):
    """DART API 호출 횟수 추적, 020(한도초과) 감지 및 자동 재시도"""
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

def extract_account_amount(fs_df, candidate_names, sj_div_filter=None, prefer_3m=False):
    if fs_df is None or fs_df.empty:
        return 0.0, 0.0

    sub = fs_df.copy()
    if sj_div_filter and "sj_div" in sub.columns:
        sub = sub[sub["sj_div"].isin(sj_div_filter)]

    if sub.empty or "account_nm" not in sub.columns:
        return 0.0, 0.0

    sub["clean_nm"] = sub["account_nm"].astype(str).str.replace(r"\s+", "", regex=True)
    clean_candidates = [c.replace(" ", "") for c in candidate_names]

    if prefer_3m and "thstrm_nm" in sub.columns:
        t_nm = sub["thstrm_nm"].astype(str)
        sub["is_3m"] = t_nm.str.contains("3개월|분기", na=False) & ~t_nm.str.contains("누적|반기", na=False)
        sub = sub.sort_values(by="is_3m", ascending=False)

    for fs_div in ["CFS", "OFS"]:
        div_df = sub[sub["fs_div"] == fs_div] if "fs_div" in sub.columns else sub
        if div_df.empty:
            continue
        for cand in clean_candidates:
            matched = div_df[div_df["clean_nm"] == cand]
            if not matched.empty:
                row = matched.iloc[0]
                cur = str_to_float(row.get("thstrm_amount", 0))
                prev = str_to_float(row.get("frmtrm_amount", 0))
                if cur != 0.0 or prev != 0.0:
                    return cur, prev
        for cand in clean_candidates:
            matched = div_df[div_df["clean_nm"].str.contains(re.escape(cand), na=False)]
            if not matched.empty:
                row = matched.iloc[0]
                cur = str_to_float(row.get("thstrm_amount", 0))
                prev = str_to_float(row.get("frmtrm_amount", 0))
                if cur != 0.0 or prev != 0.0:
                    return cur, prev

    return 0.0, 0.0

def save_to_csv(df_base, rows):
    if not rows:
        return df_base
    df_new = pd.DataFrame(rows, columns=CSV_COLUMNS)
    df_combined = pd.concat([df_base, df_new], ignore_index=True)
    df_combined["corp_code"] = df_combined["corp_code"].astype(str).str.strip().str.zfill(8)
    df_combined["year"] = pd.to_numeric(df_combined["year"], errors="coerce").fillna(0).astype(int)
    df_combined["quarter"] = df_combined["quarter"].astype(str).str.strip()
    df_combined = df_combined.drop_duplicates(subset=["corp_code", "year", "quarter"], keep="last")
    df_combined = df_combined.sort_values(["corp_code", "year", "quarter"]).reset_index(drop=True)
    df_combined.to_csv(FILE_NAME, index=False, encoding="utf-8-sig")
    return df_combined

# -----------------------------------------------------------
# 2-1. 진단(VERIFY) 모드: DART 원문 계정을 그대로 찍어 확인한다
#   START_DATE="VERIFY:00642541-2026-11012;00100601-2026-11012" 형식이면
#   공시 수집 없이 해당 회사·연도·보고서의 재무제표 원문만 출력하고 종료한다.
# -----------------------------------------------------------
def run_verify_mode(spec):
    print(f"🔬 VERIFY 모드: {spec}")
    for item in [x.strip() for x in spec.split(";") if x.strip()]:
        parts = item.split("-")
        if len(parts) < 3:
            print(f"  ⚠️ 형식 오류: {item}")
            continue
        corp_code, year, reprt_code = parts[0].strip().zfill(8), parts[1].strip(), parts[2].strip()
        print(f"\n===== {corp_code} / {year} / {reprt_code} =====")
        try:
            fs_sum = fetch_dart_with_limit(dart.finstate, corp_code, year, reprt_code=reprt_code)
            print("  [finstate summary rows]")
            if fs_sum is not None and not fs_sum.empty:
                print("   cols:", list(fs_sum.columns))
                for _, r in fs_sum.iterrows():
                    if str(r.get("sj_div")) in ("IS", "CIS", "CF"):
                        print("   ", r.get("sj_div"), "|", r.get("account_id"), "|", r.get("account_nm"),
                              "|", r.get("thstrm_nm"), "|", r.get("thstrm_amount"), "|", r.get("frmtrm_amount"))
            else:
                print("    (empty)")
        except Exception as e:
            print("   ⚠️ finstate 실패:", e)
        for fs_div in ("CFS", "OFS"):
            try:
                fs = fetch_dart_with_limit(dart.finstate_all, corp_code, year, reprt_code=reprt_code, fs_div=fs_div)
            except Exception as e:
                print(f"  [finstate_all {fs_div}] ⚠️ 실패: {e}")
                continue
            print(f"  [finstate_all {fs_div}] rows={0 if fs is None else len(fs)}")
            if fs is None or fs.empty:
                continue
            print("   cols:", list(fs.columns))
            for _, r in fs.iterrows():
                sj = str(r.get("sj_div"))
                aid = str(r.get("account_id", ""))
                anm = str(r.get("account_nm", ""))
                if sj in ("IS", "CIS"):
                    pass
                elif sj == "CF" and ("영업활동" in anm or "CashFlowsFromUsedInOperating" in aid):
                    pass
                else:
                    continue
                print("   ", sj, "|", aid, "|", anm, "|", r.get("thstrm_nm"), "|", r.get("thstrm_amount"),
                      "|", r.get("thstrm_add_amount"), "|", r.get("frmtrm_amount"), "|", r.get("ord"))
        # 현재 파서(패치 전/후)가 뽑는 값
        try:
            fs_main = fetch_dart_with_limit(dart.finstate, corp_code, year, reprt_code=reprt_code)
            if fs_main is None or fs_main.empty:
                fs_main = fetch_dart_with_limit(dart.finstate_all, corp_code, year, reprt_code=reprt_code, fs_div="CFS")
            rev, _ = extract_account_amount(fs_main, ["매출액", "영업수익", "수익(매출액)"], ["IS", "CIS"], prefer_3m=False)
            print(f"  [현재 파서 기본값] 매출액={rev:,.0f}")
        except Exception as e:
            print("   ⚠️ 파서 확인 실패:", e)
    print(f"\n🔬 VERIFY 완료 (API 호출 {api_call_count}회)")


# -----------------------------------------------------------
# 3. 공시 검색 기간 설정
# -----------------------------------------------------------
input_start_raw = os.environ.get("START_DATE", "").strip()
if input_start_raw.upper().startswith("VERIFY:"):
    run_verify_mode(input_start_raw.split(":", 1)[1])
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
        df_existing = pd.read_csv(FILE_NAME, dtype={"corp_code": str})
    except UnicodeDecodeError:
        df_existing = pd.read_csv(FILE_NAME, encoding="cp949", dtype={"corp_code": str})
    df_existing.columns = [c.strip().lstrip("\ufeff") for c in df_existing.columns]
    for col in CSV_COLUMNS:
        if col not in df_existing.columns:
            df_existing[col] = 0.0
    df_existing = df_existing[CSV_COLUMNS]
    df_existing["corp_code"] = df_existing["corp_code"].astype(str).str.strip().str.zfill(8)
    df_existing["year"] = pd.to_numeric(df_existing["year"], errors="coerce").fillna(0).astype(int)
    df_existing["quarter"] = df_existing["quarter"].astype(str).str.strip()
else:
    df_existing = pd.DataFrame(columns=CSV_COLUMNS)

existing_keys = set()
existing_backlog = {}
for _, r in df_existing.iterrows():
    k = (r["corp_code"], int(r["year"]), r["quarter"])
    existing_keys.add(k)
    existing_backlog[k] = (
        str_to_float(r.get("수주잔고", 0.0)),
        str_to_float(r.get("수주잔고_증감", 0.0)),
    )

success_count = 0
skip_count = 0
error_count = 0
new_rows = []
CHECKPOINT_INTERVAL = 20

for _, row in target_reports.iterrows():
    corp_name = str(row["corp_name"]).strip()
    corp_code = str(row["corp_code"]).strip().zfill(8)
    report_nm = str(row["report_nm"]).strip()

    quarter = get_period_from_name(report_nm)
    if not quarter:
        continue

    year_match = re.search(r"\((\d{4})\.", report_nm)
    year = int(year_match.group(1)) if year_match else (now_kst.year - 1 if (quarter == "4Q" and now_kst.month <= 4) else now_kst.year)

    is_amendment = "기재정정" in report_nm
    key = (corp_code, year, quarter)

    if key in existing_keys and not is_amendment and not FORCE_OVERWRITE:
        skip_count += 1
        continue

    reprt_code = REPRT_CODE_MAP[quarter]
    prefer_3m = quarter in ("2Q", "3Q")

    try:
        fs = fetch_dart_with_limit(dart.finstate, corp_code, year, reprt_code=reprt_code)

        if fs is None or fs.empty or (prefer_3m and not has_3m_standalone_row(fs)):
            fs_all = fetch_dart_with_limit(dart.finstate_all, corp_code, year, reprt_code=reprt_code, fs_div="CFS")
            if fs_all is None or fs_all.empty:
                fs_all = fetch_dart_with_limit(dart.finstate_all, corp_code, year, reprt_code=reprt_code, fs_div="OFS")
            if fs_all is not None and not fs_all.empty:
                fs = fs_all

        if fs is None or fs.empty:
            continue

        rev, rev_prev = extract_account_amount(fs, ["매출액", "영업수익", "수익(매출액)"], ["IS", "CIS"], prefer_3m=prefer_3m)
        prof, prof_prev = extract_account_amount(fs, ["영업이익", "영업이익(손실)"], ["IS", "CIS"], prefer_3m=prefer_3m)
        net, net_prev = extract_account_amount(
            fs,
            ["당기순이익", "분기순이익", "반기순이익", "당기순이익(손실)", "분기순이익(손실)", "반기순이익(손실)", "지배기업소유주지분순이익"],
            ["IS", "CIS"],
            prefer_3m=prefer_3m,
        )
        cf, _ = extract_account_amount(fs, ["영업활동현금흐름", "영업활동으로인한현금흐름"], ["CF"], prefer_3m=False)

        if rev == 0.0 and prof == 0.0 and net == 0.0:
            continue

        prev_backlog, prev_backlog_diff = existing_backlog.get(key, (0.0, 0.0))

        save_row = {
            "corp_code": corp_code, "corp_name": corp_name, "year": year, "quarter": quarter,
            "매출액": rev, "영업이익": prof, "순이익": net, "영업현금흐름": cf,
            "수주잔고": prev_backlog, "수주잔고_증감": prev_backlog_diff,
        }
        new_rows.append(save_row)
        existing_keys.add(key)

        tag = "[정정] " if is_amendment else ""
        msg_lines = [
            f"📢 *{tag}{corp_name} {year}년 {quarter} 실적*",
            f"- 매출액: {int(round(rev)):,}원 {format_diff(rev - rev_prev)}",
            f"- 영업이익: {int(round(prof)):,}원 {format_diff(prof - prof_prev)}",
            f"- 순이익: {int(round(net)):,}원 {format_diff(net - net_prev)}",
        ]
        send_slack("\n".join(msg_lines))
        print(f"   💾 {corp_name} ({year} {quarter}) 저장 준비 완료 [API 누적: {api_call_count:,}]")
        success_count += 1

        if len(new_rows) >= CHECKPOINT_INTERVAL:
            df_existing = save_to_csv(df_existing, new_rows)
            new_rows = []
            print(f"   📌 중간 저장 완료 (현재 누적 {len(df_existing):,}행)")

        time.sleep(0.1)

    except Exception as e:
        print(f"   ⚠️ {corp_name} ({year} {quarter}) 에러: {e}")
        error_count += 1
        if rate_limit_hit:
            print("🛑 API 호출 한도 도달로 수집을 안전하게 중단하고 지금까지의 데이터를 저장합니다.")
            send_slack(f"⚠️ *DART API 한도 도달*: {api_call_count:,}회 호출 후 안전 중단 (금일 저장: {success_count}건)")
            break

# 남은 행 최종 저장
if new_rows:
    df_existing = save_to_csv(df_existing, new_rows)
    print(f"✅ {FILE_NAME} 최종 업데이트 완료 (총 {len(df_existing):,}행)")

print(f"🏁 작업 완료! (신규/덮어쓰기: {success_count}, 스킵: {skip_count}, 에러: {error_count}, 총 API 호출: {api_call_count:,}회)")
