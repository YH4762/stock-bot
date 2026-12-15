import os
import re
import time
from datetime import datetime, timedelta, timezone
import pandas as pd
import requests
import OpenDartReader

# -----------------------------------------------------------
# 1. 설정 및 초기화 (한국 시간 KST 고정)
# -----------------------------------------------------------
KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
print(f"🚀 시스템 가동 시작... ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST)")

DART_API_KEY = os.environ.get("DART_API_KEY")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL")
MUTE_SLACK = os.environ.get("MUTE_SLACK", "false").strip().lower() == "true"

FILE_NAME = "financial_db.csv"
CSV_COLUMNS = [
    "corp_code", "corp_name", "year", "quarter",
    "매출액", "영업이익", "순이익", "영업현금흐름", "수주잔고", "수주잔고_증감"
]

REPRT_CODE_MAP = {
    "1Q": "11013",  # 1분기보고서
    "2Q": "11012",  # 반기보고서
    "3Q": "11014",  # 3분기보고서
    "4Q": "11011",  # 사업보고서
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
    return None

def extract_account_amount(fs_df, candidate_names, sj_div_filter=None):
    """연결(CFS) 우선, 없으면 별도(OFS)에서 후보 계정과목 금액 추출"""
    if fs_df is None or fs_df.empty:
        return 0.0, 0.0

    sub = fs_df.copy()
    if sj_div_filter and "sj_div" in sub.columns:
        sub = sub[sub["sj_div"].isin(sj_div_filter)]

    if sub.empty or "account_nm" not in sub.columns:
        return 0.0, 0.0

    sub["clean_nm"] = sub["account_nm"].astype(str).str.replace(r"\s+", "", regex=True)
    clean_candidates = [c.replace(" ", "") for c in candidate_names]

    for fs_div in ["CFS", "OFS"]:
        div_df = sub[sub["fs_div"] == fs_div] if "fs_div" in sub.columns else sub
        if div_df.empty:
            continue

        # 1) 완전 일치 우선
        for cand in clean_candidates:
            matched = div_df[div_df["clean_nm"] == cand]
            if not matched.empty:
                cur = str_to_float(matched["thstrm_amount"].values[0])
                prev = str_to_float(matched["frmtrm_amount"].values[0]) if "frmtrm_amount" in matched.columns else 0.0
                if cur != 0.0 or prev != 0.0:
                    return cur, prev

        # 2) 부분 포함 매칭
        for cand in clean_candidates:
            matched = div_df[div_df["clean_nm"].str.contains(re.escape(cand), na=False)]
            if not matched.empty:
                cur = str_to_float(matched["thstrm_amount"].values[0])
                prev = str_to_float(matched["frmtrm_amount"].values[0]) if "frmtrm_amount" in matched.columns else 0.0
                if cur != 0.0 or prev != 0.0:
                    return cur, prev

    return 0.0, 0.0

# -----------------------------------------------------------
# 3. 공시 검색 기간 설정 (수동 입력 우선, 없으면 최근 7일)
# -----------------------------------------------------------
input_start = os.environ.get("START_DATE", "").strip()
input_end = os.environ.get("END_DATE", "").strip()

end_str = input_end if input_end else now_kst.strftime("%Y%m%d")
start_str = input_start if input_start else (now_kst - timedelta(days=7)).strftime("%Y%m%d")
print(f"📅 검색 기간: {start_str} ~ {end_str} (슬랙 음소거: {MUTE_SLACK})")

try:
    report_list = dart.list(start=start_str, end=end_str, kind="A")

    if report_list is None or report_list.empty:
        print(f"💤 {start_str}~{end_str} 기간 내 정기공시가 없습니다. 종료합니다.")
        exit(0)

    target_reports = report_list[
        (report_list["stock_code"].notnull())
        & (report_list["stock_code"].astype(str).str.strip() != "")
        & (report_list["report_nm"].str.contains("분기보고서|반기보고서|사업보고서", na=False))
    ].copy()

    if "rcept_dt" in target_reports.columns:
        target_reports = target_reports.sort_values("rcept_dt")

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
else:
    df_existing = pd.DataFrame(columns=CSV_COLUMNS)

existing_keys = set(
    zip(
        df_existing["corp_code"].astype(str).str.zfill(8),
        df_existing["year"].astype(int),
        df_existing["quarter"].astype(str).str.strip(),
    )
)

success_count = 0
skip_count = 0
error_count = 0
new_rows = []

for _, row in target_reports.iterrows():
    corp_name = str(row["corp_name"]).strip()
    corp_code = str(row["corp_code"]).strip().zfill(8)
    report_nm = str(row["report_nm"]).strip()

    quarter = get_period_from_name(report_nm)
    if not quarter:
        continue

    year_match = re.search(r"\((\d{4})\.", report_nm)
    if year_match:
        year = int(year_match.group(1))
    else:
        year = now_kst.year - 1 if (quarter == "4Q" and now_kst.month <= 4) else now_kst.year

    is_amendment = "기재정정" in report_nm
    key = (corp_code, year, quarter)

    if key in existing_keys and not is_amendment:
        skip_count += 1
        continue

    reprt_code = REPRT_CODE_MAP[quarter]

    try:
        fs = dart.finstate(corp_code, year, reprt_code=reprt_code)

        if fs is None or fs.empty:
            fs = dart.finstate_all(corp_code, year, reprt_code=reprt_code, fs_div="CFS")
            if fs is None or fs.empty:
                fs = dart.finstate_all(corp_code, year, reprt_code=reprt_code, fs_div="OFS")

        if fs is None or fs.empty:
            continue

        rev, rev_prev = extract_account_amount(fs, ["매출액", "영업수익", "수익(매출액)"], ["IS", "CIS"])
        prof, prof_prev = extract_account_amount(fs, ["영업이익", "영업이익(손실)"], ["IS", "CIS"])
        net, net_prev = extract_account_amount(
            fs,
            ["당기순이익", "분기순이익", "반기순이익", "당기순이익(손실)", "분기순이익(손실)", "반기순이익(손실)", "지배기업소유주지분순이익"],
            ["IS", "CIS"],
        )
        cf, _ = extract_account_amount(fs, ["영업활동현금흐름", "영업활동으로인한현금흐름"], ["CF"])

        if rev == 0.0 and prof == 0.0 and net == 0.0:
            continue

        save_row = {
            "corp_code": corp_code,
            "corp_name": corp_name,
            "year": year,
            "quarter": quarter,
            "매출액": rev,
            "영업이익": prof,
            "순이익": net,
            "영업현금흐름": cf,
            "수주잔고": 0.0,
            "수주잔고_증감": 0.0,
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
        print(f"   💾 {corp_name} ({year} {quarter}) 수집 완료")
        success_count += 1
        time.sleep(0.15)

    except Exception as e:
        print(f"   ⚠️ {corp_name} ({year} {quarter}) 에러: {e}")
        error_count += 1

# -----------------------------------------------------------
# 5. 중복 제거 후 정렬하여 CSV 일괄 저장
# -----------------------------------------------------------
if new_rows:
    df_new = pd.DataFrame(new_rows, columns=CSV_COLUMNS)
    df_combined = pd.concat([df_existing, df_new], ignore_index=True)
    df_combined["corp_code"] = df_combined["corp_code"].astype(str).str.zfill(8)
    df_combined["year"] = df_combined["year"].astype(int)
    df_combined["quarter"] = df_combined["quarter"].astype(str).str.strip()

    df_combined = df_combined.drop_duplicates(subset=["corp_code", "year", "quarter"], keep="last")
    df_combined = df_combined.sort_values(["corp_code", "year", "quarter"]).reset_index(drop=True)
    df_combined.to_csv(FILE_NAME, index=False, encoding="utf-8-sig")
    print(f"✅ {FILE_NAME} 업데이트 완료 (총 {len(df_combined):,}행)")

print(f"🏁 작업 완료! (신규/정정 저장: {success_count}, 기존 스킵: {skip_count}, 에러: {error_count})")
