import time
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# -----------------------------------------------------------------------------
# 1. 페이지 설정
# -----------------------------------------------------------------------------
st.set_page_config(page_title="Yeouido Pro Dashboard", layout="wide", page_icon="📈")

BASE_CSV_URL = "https://raw.githubusercontent.com/YH4762/stock-bot/main/financial_db.csv"

def format_big_number(value):
    if pd.isna(value) or value == 0:
        return "-"
    val = float(value)
    if abs(val) >= 1_000_000:
        return f"{val / 1_000_000:,.1f}조"
    elif abs(val) >= 100:
        return f"{val / 100:,.1f}억"
    else:
        return f"{val:,.0f}백만원"

def normalize_quarter(q_val):
    s = str(q_val).strip().upper()
    mapping = {
        "1Q": "1Q", "Q1": "1Q", "1분기": "1Q", "1": "1Q", "11013": "1Q",
        "2Q": "2Q", "Q2": "2Q", "2분기": "2Q", "2": "2Q", "11012": "2Q",
        "3Q": "3Q", "Q3": "3Q", "3분기": "3Q", "3": "3Q", "11014": "3Q",
        "4Q": "4Q", "Q4": "4Q", "4분기": "4Q", "4": "4Q", "11011": "4Q",
    }
    return mapping.get(s, s)

def parse_numeric_series(series):
    s = (
        series.astype(str)
        .str.strip()
        .str.replace(",", "", regex=False)
        .str.replace(r"^\((.*)\)$", r"-\1", regex=True)
        .replace({"-": np.nan, "": np.nan, "None": np.nan, "nan": np.nan})
    )
    return pd.to_numeric(s, errors="coerce").fillna(0.0)

# -----------------------------------------------------------------------------
# 2. 데이터 로드 (원본 CSV 캐싱 + CDN 우회 지원)
# -----------------------------------------------------------------------------
@st.cache_data(ttl=1800)
def fetch_raw_csv(cache_buster: int = 0):
    url = f"{BASE_CSV_URL}?v={cache_buster}" if cache_buster else BASE_CSV_URL
    try:
        try:
            df = pd.read_csv(url, dtype={"corp_code": str})
        except UnicodeDecodeError:
            df = pd.read_csv(url, encoding="cp949", dtype={"corp_code": str})
    except Exception:
        return pd.DataFrame()

    df.columns = [c.strip().lstrip("\ufeff") for c in df.columns]

    rename_map = {
        "기업명": "corp_name",
        "종목명": "corp_name",
        "연도": "year",
        "사업연도": "year",
        "분기": "quarter",
        "보고서": "quarter",
        "매출액": "revenue",
        "영업수익": "revenue",
        "영업이익": "profit",
        "영업현금흐름": "cash_flow",
        "당기순이익": "net_income",
        "순이익": "net_income",
        "분기순이익": "net_income",
        "반기순이익": "net_income",
        "연결당기순이익": "net_income",
        "수주잔고": "backlog",
        "수주잔고_증감": "backlog_diff",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})

    # 원 단위 -> 백만원 단위 변환
    target_cols = ["revenue", "profit", "net_income", "cash_flow", "backlog", "backlog_diff"]
    for col in target_cols:
        if col in df.columns:
            df[col] = parse_numeric_series(df[col]) / 1_000_000

    if "corp_code" in df.columns:
        df["corp_code"] = df["corp_code"].astype(str).str.strip().str.zfill(8)
    if "corp_name" in df.columns:
        df["corp_name"] = df["corp_name"].astype(str).str.strip()
    if "year" in df.columns:
        df["year"] = pd.to_numeric(df["year"], errors="coerce").fillna(0).astype(int)
    if "quarter" in df.columns:
        df["quarter"] = df["quarter"].apply(normalize_quarter)

    key_col = "corp_code" if "corp_code" in df.columns else "corp_name"
    if {key_col, "year", "quarter"}.issubset(df.columns):
        df = df.drop_duplicates(subset=[key_col, "year", "quarter"], keep="last")
        df = df.sort_values(["corp_name", "year", "quarter"]).reset_index(drop=True)

    return df

# -----------------------------------------------------------------------------
# 3. 데이터 가공 (4Q 손익·누적 현금흐름 단독 보정 -> 지표/QoQ/YoY 계산)
# -----------------------------------------------------------------------------
@st.cache_data(ttl=1800)
def process_financial_data(raw_df: pd.DataFrame, use_iso_4q: bool) -> pd.DataFrame:
    if raw_df.empty:
        return raw_df

    df = raw_df.copy()
    key_col = "corp_code" if "corp_code" in df.columns else "corp_name"

    if use_iso_4q:
        # 1) 손익 항목: 4Q(연간 누적) - (1Q + 2Q + 3Q)
        q123 = df[df["quarter"].isin(["1Q", "2Q", "3Q"])]
        is_cols = [c for c in ["revenue", "profit", "net_income"] if c in df.columns]
        if is_cols:
            pivot = (
                q123.groupby([key_col, "year"], as_index=False)[is_cols]
                .sum()
                .rename(columns={c: f"{c}_q123" for c in is_cols})
            )
            df = pd.merge(df, pivot, on=[key_col, "year"], how="left")
            mask_4q = df["quarter"] == "4Q"
            for c in is_cols:
                df.loc[mask_4q, c] = df.loc[mask_4q, c] - df.loc[mask_4q, f"{c}_q123"].fillna(0.0)
                df.drop(columns=[f"{c}_q123"], inplace=True)

        # 2) 영업현금흐름: DART 누적 기준 -> 당기 누적 - 직전 분기 누적
        if "cash_flow" in df.columns:
            prev_cf_map = {"2Q": "1Q", "3Q": "2Q", "4Q": "3Q"}
            df["cf_prev_q"] = df["quarter"].map(prev_cf_map)
            cf_ref = df[[key_col, "year", "quarter", "cash_flow"]].rename(
                columns={"quarter": "cf_prev_q", "cash_flow": "cf_prev_cum"}
            )
            df = pd.merge(df, cf_ref, on=[key_col, "year", "cf_prev_q"], how="left")
            mask_cf = df["cf_prev_q"].notna() & df["cf_prev_cum"].notna()
            df.loc[mask_cf, "cash_flow"] = df.loc[mask_cf, "cash_flow"] - df.loc[mask_cf, "cf_prev_cum"]
            df.drop(columns=["cf_prev_q", "cf_prev_cum"], inplace=True)

    df = df.sort_values(["corp_name", "year", "quarter"]).reset_index(drop=True)
    df["period"] = df["year"].astype(str) + "-" + df["quarter"]

    if "revenue" in df.columns and "profit" in df.columns:
        df["opm"] = np.where(df["revenue"] != 0, (df["profit"] / df["revenue"]) * 100, np.nan)

    # 직전 분기 매칭 기반 정확한 QoQ 계산
    prev_q_map = {"2Q": ("1Q", 0), "3Q": ("2Q", 0), "4Q": ("3Q", 0), "1Q": ("4Q", -1)}
    df["target_prev_q"] = df["quarter"].map(lambda q: prev_q_map.get(q, (None, 0))[0])
    df["target_prev_y"] = df["year"] + df["quarter"].map(lambda q: prev_q_map.get(q, (None, 0))[1])

    qoq_ref = df[[key_col, "year", "quarter", "revenue", "profit"]].rename(
        columns={
            "year": "target_prev_y",
            "quarter": "target_prev_q",
            "revenue": "rev_prev_q",
            "profit": "prof_prev_q",
        }
    )
    df = pd.merge(df, qoq_ref, on=[key_col, "target_prev_y", "target_prev_q"], how="left")

    df["rev_qoq"] = np.where(
        (df["rev_prev_q"].notna()) & (df["rev_prev_q"] != 0),
        (df["revenue"] - df["rev_prev_q"]) / df["rev_prev_q"].abs() * 100,
        np.nan,
    )
    df["prof_qoq"] = np.where(
        (df["prof_prev_q"].notna()) & (df["prof_prev_q"] != 0),
        (df["profit"] - df["prof_prev_q"]) / df["prof_prev_q"].abs() * 100,
        np.nan,
    )

    # 전년 동기(YoY) 계산
    df["prev_year"] = df["year"] - 1
    yoy_ref = df[[key_col, "year", "quarter", "revenue", "profit"]].rename(
        columns={"year": "prev_year", "revenue": "rev_prev_y", "profit": "prof_prev_y"}
    )
    df = pd.merge(df, yoy_ref, on=[key_col, "prev_year", "quarter"], how="left")

    df["rev_yoy"] = np.where(
        (df["rev_prev_y"].notna()) & (df["rev_prev_y"] != 0),
        (df["revenue"] - df["rev_prev_y"]) / df["rev_prev_y"].abs() * 100,
        np.nan,
    )
    df["prof_yoy"] = np.where(
        (df["prof_prev_y"].notna()) & (df["prof_prev_y"] != 0),
        (df["profit"] - df["prof_prev_y"]) / df["prof_prev_y"].abs() * 100,
        np.nan,
    )

    drop_tmp = ["target_prev_q", "target_prev_y", "rev_prev_q", "prof_prev_q", "prev_year", "rev_prev_y", "prof_prev_y"]
    df.drop(columns=[c for c in drop_tmp if c in df.columns], inplace=True)
    df.replace([np.inf, -np.inf], np.nan, inplace=True)
    return df

if "cache_buster" not in st.session_state:
    st.session_state["cache_buster"] = 0

raw_csv = fetch_raw_csv(st.session_state["cache_buster"])

# -----------------------------------------------------------------------------
# 4. 사이드바 (필터링 & 새로고침)
# -----------------------------------------------------------------------------
with st.sidebar:
    st.header("🏢 Analysis Console")

    if st.button("🔄 최신 데이터 강제 새로고침", use_container_width=True):
        st.session_state["cache_buster"] = int(time.time())
        st.cache_data.clear()
        st.rerun()

    if not raw_csv.empty:
        temp_periods = raw_csv["year"].astype(str) + "-" + raw_csv["quarter"]
        latest_period = temp_periods.max()
        st.info(f"📌 DB 최신 수록 분기: **{latest_period}**")

        st.subheader("⚙️ 데이터 옵션")
        use_iso_4q = st.checkbox(
            "4Q 손익·누적 현금흐름 단독 분기 변환",
            value=True,
            help="financial_db.csv 기준: 손익 4Q는 연간 누적, 영업현금흐름 1~4Q는 누적값이므로 켜두면 모든 분기가 3개월 단독 기준으로 맞춰져요.",
        )

        st.divider()

        all_corps = sorted(raw_csv["corp_name"].unique())
        selected_corps = st.multiselect("기업 선택", all_corps, placeholder="전체 보기 (비워두면 전체)")

        all_years = sorted(raw_csv["year"].unique(), reverse=True)
        sel_year = st.multiselect("연도", all_years, default=all_years[:1])
        all_q = sorted(raw_csv["quarter"].unique())
        sel_q = st.multiselect("분기", all_q, default=all_q)

        st.divider()
        st.caption("모든 금액 단위: 백만원 (Million KRW)")
    else:
        selected_corps, sel_year, sel_q = [], [], []
        use_iso_4q = True

if raw_csv.empty:
    st.error("데이터 로딩 실패: GitHub의 financial_db.csv 경로를 확인해 주세요.")
    st.stop()

df = process_financial_data(raw_csv, use_iso_4q)

filtered_df = df.copy()
if selected_corps:
    filtered_df = filtered_df[filtered_df["corp_name"].isin(selected_corps)]
if sel_year:
    filtered_df = filtered_df[filtered_df["year"].isin(sel_year)]
if sel_q:
    filtered_df = filtered_df[filtered_df["quarter"].isin(sel_q)]

csv_data = filtered_df.to_csv(index=False).encode("utf-8-sig")

# -----------------------------------------------------------------------------
# 5. 메인 대시보드
# -----------------------------------------------------------------------------
st.title("📈 Yeouido Pro Dashboard")
latest_db_period = df["period"].max()
st.markdown(
    f"**Selected Data:** {len(filtered_df):,} rows | **Latest DB Period:** `{latest_db_period}` | **단위:** 백만원"
)

if not filtered_df.empty:
    total_rev = filtered_df["revenue"].sum()
    total_prof = filtered_df["profit"].sum()
    weighted_opm = (total_prof / total_rev * 100) if total_rev != 0 else np.nan

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("총 매출액", format_big_number(total_rev))
    k2.metric("총 영업이익", format_big_number(total_prof))
    k3.metric("가중 평균 이익률", f"{weighted_opm:.1f}%" if pd.notna(weighted_opm) else "-")
    k4.metric("분석 대상", f"{filtered_df['corp_name'].nunique()}개사")

st.divider()

tab1, tab2, tab3, tab4, tab5 = st.tabs([
    "📊 종합 현황",
    "🔥 급상승 Top 20",
    "⚔️ 경쟁사 비교",
    "📅 분기 분석",
    "📈 추세",
])

def apply_comma_style(dataframe, cols_to_format):
    format_dict = {}
    for col in cols_to_format:
        if col in dataframe.columns:
            if col == "opm":
                format_dict[col] = "{:.1f}%"
            elif any(k in col for k in ["qoq", "yoy"]):
                format_dict[col] = "{:+.1f}%"
            else:
                format_dict[col] = "{:,.0f}"
    return dataframe.style.format(format_dict, na_rep="-")

# --- Tab 1: 종합 현황 ---
with tab1:
    st.subheader("🏆 상세 실적 리스트 (단위: 백만원)")
    if not filtered_df.empty:
        cols = [
            "corp_name", "year", "quarter",
            "revenue", "rev_qoq", "rev_yoy",
            "profit", "prof_qoq", "prof_yoy", "opm",
            "net_income", "cash_flow", "backlog", "backlog_diff"
        ]
        table_df = filtered_df[[c for c in cols if c in filtered_df.columns]].sort_values(["revenue"], ascending=False)

        styled_df = apply_comma_style(
            table_df,
            ["revenue", "profit", "net_income", "cash_flow", "backlog", "backlog_diff", "rev_qoq", "rev_yoy", "prof_qoq", "prof_yoy", "opm"],
        )
        st.dataframe(
            styled_df,
            column_config={
                "corp_name": "기업명",
                "year": "연도",
                "quarter": "분기",
                "revenue": "매출액 (백만원)",
                "rev_qoq": "매출QoQ",
                "rev_yoy": "매출YoY",
                "profit": "영업이익 (백만원)",
                "prof_qoq": "이익QoQ",
                "prof_yoy": "이익YoY",
                "opm": "이익률",
                "net_income": "순이익 (백만원)",
                "cash_flow": "영업현금흐름 (백만원)",
                "backlog": "수주잔고 (백만원)",
                "backlog_diff": "수주잔고 증감 (백만원)",
            },
            use_container_width=True,
            height=600,
            hide_index=True,
        )

# --- Tab 2: 급상승 Top 20 ---
with tab2:
    st.subheader("🔥 선택된 기간 내 급상승 Top 20 (단위: 백만원)")
    metric_mode = st.radio("순위 기준", ["QoQ (직전 분기 대비)", "YoY (전년 동기 대비)"], horizontal=True)
    is_qoq = "QoQ" in metric_mode
    rev_col = "rev_qoq" if is_qoq else "rev_yoy"
    prof_col = "prof_qoq" if is_qoq else "prof_yoy"
    mode_label = "QoQ" if is_qoq else "YoY"

    st.markdown(f"사이드바에서 선택한 **연도/분기** 데이터 중 매출 100억(10,000백만원) 이상 기업의 **{metric_mode}** 성장률 순위입니다.")

    if not filtered_df.empty:
        growth_df = filtered_df[filtered_df["revenue"] > 10000].copy()
        if growth_df.empty:
            st.warning("조건에 맞는 데이터가 없습니다. (매출 10,000백만원 미만이거나 데이터 부족)")
        else:
            c1, c2 = st.columns(2)
            with c1:
                st.markdown(f"#### 🚀 매출 급상승 ({mode_label})")
                top_rev = (
                    growth_df.dropna(subset=[rev_col])
                    .nlargest(20, rev_col)[["corp_name", "year", "quarter", "revenue", rev_col]]
                )
                if top_rev.empty:
                    st.info("비교 대상(직전 분기 또는 전년 동기) 데이터가 없어 순위를 계산할 수 없습니다.")
                else:
                    st.dataframe(
                        apply_comma_style(top_rev, ["revenue", rev_col]),
                        column_config={
                            "corp_name": "기업명",
                            "year": "연도",
                            "quarter": "분기",
                            "revenue": "매출액 (백만원)",
                            rev_col: "성장률",
                        },
                        hide_index=True,
                        use_container_width=True,
                    )
            with c2:
                st.markdown(f"#### 💰 이익 급상승 ({mode_label})")
                top_prof = (
                    growth_df.dropna(subset=[prof_col])
                    .nlargest(20, prof_col)[["corp_name", "year", "quarter", "profit", prof_col]]
                )
                if top_prof.empty:
                    st.info("비교 대상(직전 분기 또는 전년 동기) 데이터가 없어 순위를 계산할 수 없습니다.")
                else:
                    st.dataframe(
                        apply_comma_style(top_prof, ["profit", prof_col]),
                        column_config={
                            "corp_name": "기업명",
                            "year": "연도",
                            "quarter": "분기",
                            "profit": "영업이익 (백만원)",
                            prof_col: "성장률",
                        },
                        hide_index=True,
                        use_container_width=True,
                    )

# --- Tab 3: 경쟁사 비교 ---
with tab3:
    st.subheader("⚔️ Peer Group 비교 (단위: 백만원)")
    opts = sorted(df["corp_name"].unique())
    if len(opts) > 0:
        c1, c2 = st.columns(2)
        with c1:
            comp_a = st.selectbox("기업 A", opts, index=0)
        with c2:
            comp_b = st.selectbox("기업 B", opts, index=1 if len(opts) > 1 else 0)

        df_comp = filtered_df[filtered_df["corp_name"].isin([comp_a, comp_b])].copy()
        if not df_comp.empty:
            cc1, cc2 = st.columns(2)
            with cc1:
                fig = px.bar(
                    df_comp.sort_values("period"),
                    x="period",
                    y="revenue",
                    color="corp_name",
                    barmode="group",
                    title="매출액 비교 (백만원)",
                    labels={"revenue": "매출액 (백만원)", "period": "기간", "corp_name": "기업명"},
                )
                fig.update_traces(texttemplate="%{y:,.0f}", textposition="outside")
                st.plotly_chart(fig, use_container_width=True)
            with cc2:
                fig2 = px.bar(
                    df_comp.sort_values("period"),
                    x="period",
                    y="profit",
                    color="corp_name",
                    barmode="group",
                    title="영업이익 비교 (백만원)",
                    labels={"profit": "영업이익 (백만원)", "period": "기간", "corp_name": "기업명"},
                )
                fig2.update_traces(texttemplate="%{y:,.0f}", textposition="outside")
                st.plotly_chart(fig2, use_container_width=True)
        else:
            st.info("선택된 기간에 해당 기업의 데이터가 없습니다.")

# --- Tab 4: 분기 분석 ---
with tab4:
    st.subheader("📅 분기별 계절성 - 전체 연도 비교 (단위: 백만원)")
    if len(selected_corps) == 1:
        target = selected_corps[0]
        target_df = df[df["corp_name"] == target].copy()
        target_df["year_str"] = target_df["year"].astype(str)

        if not target_df.empty:
            cc1, cc2 = st.columns(2)
            with cc1:
                fig = px.bar(
                    target_df.sort_values(["year", "quarter"]),
                    x="quarter",
                    y="revenue",
                    color="year_str",
                    barmode="group",
                    title=f"{target} 연도별 분기 매출액 (백만원)",
                    labels={"revenue": "매출액 (백만원)", "quarter": "분기", "year_str": "연도"},
                )
                fig.update_traces(texttemplate="%{y:,.0f}", textposition="outside")
                st.plotly_chart(fig, use_container_width=True)
            with cc2:
                fig2 = px.bar(
                    target_df.sort_values(["year", "quarter"]),
                    x="quarter",
                    y="profit",
                    color="year_str",
                    barmode="group",
                    title=f"{target} 연도별 분기 영업이익 (백만원)",
                    labels={"profit": "영업이익 (백만원)", "quarter": "분기", "year_str": "연도"},
                )
                fig2.update_traces(texttemplate="%{y:,.0f}", textposition="outside")
                st.plotly_chart(fig2, use_container_width=True)
        else:
            st.warning("해당 기업의 데이터가 없습니다.")
    else:
        st.info("사이드바 '기업 선택'에서 기업을 1개만 선택하면 연도별 분기 계절성 차트가 표시됩니다.")

# --- Tab 5: 추세 ---
with tab5:
    st.subheader("📈 전체 추세 (단위: 백만원)")
    if not filtered_df.empty:
        d_sum = filtered_df.groupby("period")[["revenue", "profit"]].sum().reset_index().sort_values("period")
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        fig.add_trace(
            go.Bar(
                x=d_sum["period"],
                y=d_sum["revenue"],
                name="매출 (백만원)",
                text=d_sum["revenue"],
                texttemplate="%{text:,.0f}",
                textposition="auto",
            ),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                x=d_sum["period"],
                y=d_sum["profit"],
                name="이익 (백만원)",
                line=dict(color="orange", width=3),
                mode="lines+markers+text",
                text=d_sum["profit"],
                texttemplate="%{text:,.0f}",
                textposition="top center",
            ),
            secondary_y=True,
        )
        fig.update_xaxes(title_text="기간")
        fig.update_yaxes(title_text="매출액 (백만원)", secondary_y=False)
        fig.update_yaxes(title_text="영업이익 (백만원)", secondary_y=True)
        st.plotly_chart(fig, use_container_width=True)

with st.sidebar:
    st.download_button("💾 엑셀 다운로드", csv_data, "dart_analysis.csv", "text/csv", use_container_width=True)
