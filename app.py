"""WindGrid v0.5 · 해상풍력 계통연계 · 공급망 영향 분석 (Streamlit 단일 파일판)

계산은 코드, 해석은 LLM(Gemini).
필요한 Streamlit Secrets: GEMINI_API_KEY (GEMINI_MODEL은 선택)
"""
from __future__ import annotations

import html
import json
import math
import re
import urllib.error
import urllib.request
from datetime import date

import altair as alt
import pandas as pd
import streamlit as st

st.set_page_config(page_title="WindGrid | 계통·공급망 분석", page_icon="🌬️", layout="wide")

# ---------------------------------------------------------------- 상수
PRESETS = {
    "기본 · 85 km": dict(mw=420.0, km=85.0, kv=154, n=2, c=0.20, r=0.030, ssc=3000.0),
    "근거리 · 30 km": dict(mw=420.0, km=30.0, kv=154, n=2, c=0.20, r=0.030, ssc=3000.0),
    "장거리 · 120 km": dict(mw=420.0, km=120.0, kv=154, n=2, c=0.20, r=0.030, ssc=3000.0),
    "약계통 · SCR<2": dict(mw=420.0, km=85.0, kv=154, n=2, c=0.20, r=0.030, ssc=750.0),
    "345 kV · 90 km": dict(mw=1000.0, km=90.0, kv=345, n=2, c=0.18, r=0.020, ssc=12000.0),
}
DOCS = [
    ("PLAN-2", "관심영역 보고서 §2 문제 제기",
     "장거리 해저케이블은 정전용량이 커서 경부하 시 충전전류로 과전압이 생기며, 션트 리액터·가변 리액터로 보상한다. "
     "무효전력·역률 요건은 터빈 인버터 용량 여유나 STATCOM으로 대응하고, 약계통(낮은 SCR)은 STATCOM·Grid-Forming 인버터를 검토한다. "
     "장거리 송전은 HVDC(VSC/MMC) 변환소를 검토하며 공급사가 소수이고 리드타임이 가장 길다. 케이블 개폐 서지는 GIS·차단기 사양에 영향을 준다. "
     "송전망 보강 지연은 연계 가능 시점과 기자재 납기 불일치를 만든다. 초고압 변압기·GIS·해저케이블 납기는 수년 단위로 길어진 상황이다."),
    ("PLAN-4", "관심영역 보고서 §4 프로젝트 계획",
     "계산은 코드, 해석은 LLM. 공학 지표와 규칙을 먼저 확정한 뒤 LLM에 전달한다. 출력은 계통 리스크 등급표, "
     "필수 보상설비·기자재 목록, 공급망·리드타임 영향 요약, 조달 권고 조치."),
    ("PLAN-5", "관심영역 보고서 §5 한계",
     "정상상태 간이 모델이며 동적 해석은 제외한다. 리드타임·단가는 공개 자료만 사용하며 내부 견적·계약 정보는 쓰지 않는다. "
     "모든 판단에 근거 문서를 인용한다."),
]
LT = {"ok": "양호", "mid": "주의", "hi": "검토 우선"}
ICON = {"ok": "🟢", "mid": "🟡", "hi": "🔴"}
# gemini-2.5-flash는 신규 키에서 404. 404일 때만 아래 순서로 자동 대체.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash")

st.markdown("""<style>
.block-container{padding-top:2rem;max-width:1240px}
.wg-band{background:#4fb3e8;color:#0b2238;border-radius:12px;padding:22px 24px;margin-bottom:18px}
.wg-band h1{font-size:clamp(28px,4vw,42px);margin:0 0 8px;letter-spacing:-.02em;color:#0b2238}
.wg-band p{font-size:18px;margin:0}
.lv{display:inline-block;font-size:13px;font-weight:700;padding:2px 8px;border-radius:99px}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------- 계산
def calc(x: dict, km: float | None = None) -> dict:
    km = x["km"] if km is None else km
    w = 2 * math.pi * x["f"]
    per_km = x["kv"] ** 2 * w * x["c"] * 1e-6          # Mvar/km, 회선당
    qc_per = per_km * km
    qc = qc_per * x["n"]
    loss = x["mw"] ** 2 * x["r"] * km / (x["kv"] ** 2 * x["n"])   # MW, 역률 1
    return dict(km=km, per_km=per_km, qc_per=qc_per, qc=qc, ratio=qc / x["mw"],
                loss=loss, loss_pct=loss / x["mw"] * 100, scr=x["ssc"] / x["mw"])


def lv_q(v): return "hi" if v >= .4 else "mid" if v >= .2 else "ok"
def lv_l(v): return "hi" if v >= 3 else "mid" if v >= 1 else "ok"
def lv_s(v): return "hi" if v < 2 else "mid" if v < 3 else "ok"


def equipment(q, l, s, x):
    return [
        ("션트 리액터", q, "보상량·OSS/육상변전소 배치 조기 확정, 장납기 품목으로 사전 문의" if q == "hi"
         else "보상량 추정, 공급사 RFI" if q == "mid" else "표준 사양 범위 확인"),
        ("STATCOM / WTG 컨버터", "hi" if s == "hi" else "ok" if (s == "ok" and q != "hi") else "mid",
         "약계통: STATCOM·Grid-Forming 요건을 TSA 협상 전에 확인, 동적 해석 의뢰" if s == "hi"
         else "WTG 무효전력 능력 확인 후 STATCOM 필요성 판단"),
        ("해저케이블 / 변압기", l, "회선 수·단면적 재검토, 제조사 허용전류·열정격 데이터 요청" if l == "hi"
         else "허용전류·열정격 데이터시트 확인"),
        ("HVDC 변환소", "mid" if (x["km"] >= 100 and q == "hi") else "ok",
         "장거리: HVAC 대비 HVDC 대안 비교 검토 (공급사 소수, 최장 리드타임)" if x["km"] >= 100
         else "현 거리에서는 HVAC 기준으로 검토"),
        ("GIS / 차단기", "mid", "개폐 서지·보호협조는 모델 밖, 사양 확정 후 발주"),
    ]


def fmt(v, d=1):
    return f"{v:,.{d}f}"


# ---------------------------------------------------------------- 입력
if "preset" not in st.session_state:
    st.session_state.update(name="가상 서남해 단지 A", f=60.0, **PRESETS["기본 · 85 km"])


def apply_preset():
    st.session_state.update(PRESETS[st.session_state.preset_pick])
    st.session_state.pop("ai", None)


with st.sidebar:
    st.header("① 계통연계 조건")
    st.selectbox("시나리오 불러오기", list(PRESETS), key="preset_pick", on_change=apply_preset)
    st.session_state.setdefault("preset", True)
    st.text_input("단지명 (가상)", key="name")
    c1, c2 = st.columns(2)
    c1.number_input("정격용량 (MW)", min_value=1.0, step=10.0, key="mw")
    c2.number_input("케이블 길이 (km)", min_value=1.0, step=5.0, key="km")
    c1.selectbox("연계전압 (kV)", [154, 345], key="kv")
    c2.number_input("회선 수", min_value=1, max_value=6, step=1, key="n")
    c1.number_input("C (μF/km)", min_value=0.01, step=0.01, format="%.2f", key="c")
    c2.number_input("R (Ω/km)", min_value=0.001, step=0.005, format="%.3f", key="r")
    c1.number_input("단락용량 (MVA)", min_value=1.0, step=100.0, key="ssc")
    c2.number_input("주파수 (Hz)", min_value=50.0, max_value=60.0, step=10.0, key="f")
    st.caption("C·R·단락용량은 수업용 가정값입니다. 실제 값은 제조사 데이터시트와 한전 계통 검토로 확인합니다.")

x = {k: st.session_state[k] for k in ("name", "mw", "km", "kv", "n", "c", "r", "ssc", "f")}
x["n"] = int(x["n"])
r = calc(x)
q, l, s = lv_q(r["ratio"]), lv_l(r["loss_pct"]), lv_s(r["scr"])
worst = "hi" if "hi" in (q, l, s) else "mid" if "mid" in (q, l, s) else "ok"
if q == "hi":
    lead = f"보상 전 충전 무효전력이 정격의 {r['ratio']*100:.0f}%라 션트 리액터가 먼저 확정할 장납기 품목입니다."
elif s == "hi":
    lead = f"단락비가 {r['scr']:.2f}로 낮아 STATCOM·Grid-Forming 요건이 조달 범위를 좌우합니다."
else:
    lead = "세 지표 모두 수업용 경계 안쪽이라 표준 사양 확인이 우선입니다."

# ---------------------------------------------------------------- 상단 결론
st.markdown(
    f"<div class='wg-band'><h1>해상풍력 계통연계 · 공급망 영향 분석</h1>"
    f"<p>{html.escape(x['name'])} · {x['mw']:,.0f} MW, {x['km']:,.0f} km, {x['kv']} kV {x['n']}회선. {html.escape(lead)}</p></div>",
    unsafe_allow_html=True)
k = st.columns(5)
k[0].metric("충전 무효전력 합계", f"{fmt(r['qc'])} Mvar", f"회선당 {fmt(r['qc_per'])}", delta_color="off")
k[1].metric("Qc ÷ 정격", fmt(r["ratio"], 3), f"{ICON[q]} {LT[q]}", delta_color="off")
k[2].metric("저항손실", f"{fmt(r['loss_pct'], 2)}%", f"{ICON[l]} {fmt(r['loss'], 2)} MW", delta_color="off")
k[3].metric("단락비 SCR", fmt(r["scr"], 2), f"{ICON[s]} {LT[s]}", delta_color="off")
k[4].metric("종합 검토 수준", f"{ICON[worst]} {LT[worst]}")

tabs = st.tabs(["그래프", "② 리스크 판정", "③ 기자재 · 공급망", "④ 시나리오 비교", "⑤ AI 해석", "계산식 · 한계"])

# ---------------------------------------------------------------- 그래프
with tabs[0]:
    st.subheader("케이블이 길수록 보상해야 할 무효전력이 커진다")
    max_k = max(150, math.ceil(x["km"] / 50) * 50 + 30)
    per = calc(x, 1)["ratio"]
    max_y = max(0.6, math.ceil(per * max_k * 10) / 10)
    line = pd.DataFrame({"길이 (km)": [0, max_k], "Qc/정격": [0, per * max_k]})
    bands = pd.DataFrame({"y0": [0, .2, .4], "y1": [.2, .4, max_y], "구간": ["양호", "주의", "검토 우선"]})
    scale_y = alt.Scale(domain=[0, max_y], clamp=True)
    band_ch = alt.Chart(bands).mark_rect(opacity=.15).encode(
        y=alt.Y("y0:Q", scale=scale_y, title="충전 무효전력 ÷ 정격용량"), y2="y1:Q",
        color=alt.Color("구간:N", scale=alt.Scale(domain=["양호", "주의", "검토 우선"],
                                                 range=["#1f8a5b", "#c98a00", "#ff7a1a"]), legend=alt.Legend(orient="top")))
    line_ch = alt.Chart(line).mark_line(strokeWidth=4, color="#1170b8", clip=True).encode(
        x=alt.X("길이 (km):Q", scale=alt.Scale(domain=[0, max_k])), y=alt.Y("Qc/정격:Q", scale=scale_y))
    pt = pd.DataFrame({"길이 (km)": [x["km"]], "Qc/정격": [r["ratio"]], "label": [f"현재 {x['km']:.0f} km · {r['ratio']:.3f}"]})
    pt_ch = alt.Chart(pt).mark_point(size=220, filled=True, color="#ff7a1a").encode(x="길이 (km):Q", y=alt.Y("Qc/정격:Q", scale=scale_y))
    lab_ch = alt.Chart(pt).mark_text(dx=10, dy=-14, align="left", fontWeight="bold").encode(x="길이 (km):Q", y=alt.Y("Qc/정격:Q", scale=scale_y), text="label")
    st.altair_chart((band_ch + line_ch + pt_ch + lab_ch).properties(height=380), width="stretch")
    st.caption(f"현재 {x['km']:.0f} km에서 {r['ratio']:.3f}. km당 {r['per_km']*x['n']:.2f} Mvar씩 늘어납니다 ({x['n']}회선 합계). 색 띠는 수업용 검토 구간입니다.")

# ---------------------------------------------------------------- 판정
screen = [("케이블 충전 무효전력", f"{r['ratio']:.3f} (Qc/MW)", "0.20 / 0.40", q),
          ("부하전류 저항손실", f"{r['loss_pct']:.2f}%", "1% / 3%", l),
          ("계통 강도 SCR", f"{r['scr']:.2f}", "3 / 2", s)]
with tabs[1]:
    st.subheader("② 계통 리스크 판정")
    st.caption("코드가 계산하고 규칙으로 등급을 매깁니다. LLM은 관여하지 않습니다.")
    st.dataframe(pd.DataFrame([{"지표": a, "계산값": b, "수업용 경계": c, "등급": f"{ICON[d]} {LT[d]}"} for a, b, c, d in screen]),
                 hide_index=True, width="stretch")

eq = equipment(q, l, s, x)
with tabs[2]:
    st.subheader("③ 기자재 · 공급망 영향")
    st.caption("등급에 따라 먼저 확인할 기자재와 조달 조치입니다. 납기·가격은 산출하지 않습니다.")
    st.dataframe(pd.DataFrame([{"기자재": a, "우선순위": f"{ICON[b]} {LT[b]}", "조달·설계 조치": c} for a, b, c in eq]),
                 hide_index=True, width="stretch")

with tabs[3]:
    st.subheader("④ 케이블 길이 시나리오 비교")
    st.caption("다른 조건은 그대로 두고 길이만 바꿨을 때입니다.")
    rows = []
    for kk in sorted({30, 60, 90, 120, round(x["km"])}):
        c_ = calc(x, kk)
        rows.append({"길이": f"{kk} km" + (" (현재)" if kk == round(x["km"]) else ""), "충전 무효전력 (Mvar)": round(c_["qc"], 1),
                     "Qc/정격": round(c_["ratio"], 3), "저항손실 (%)": round(c_["loss_pct"], 2),
                     "무효전력 등급": f"{ICON[lv_q(c_['ratio'])]} {LT[lv_q(c_['ratio'])]}"})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


# ---------------------------------------------------------------- LLM
def build_prompt() -> str:
    docs = "\n".join(f"[{i}] {t}: {body}" for i, t, body in DOCS)
    return f"""당신은 해상풍력 계통연계와 전력기자재 조달을 함께 아는 검토자입니다. 아래 "계산 결과"는 코드가 계산한 확정값이니 숫자를 바꾸거나 새로 계산하지 마세요.

[계산 결과]
단지: {x['name']} (공개 자료 기반 가상 단지)
정격 {x['mw']:.0f} MW, 해저케이블 {x['km']:.0f} km, {x['kv']} kV, {x['n']}회선, C {x['c']} μF/km, R {x['r']} Ω/km, 연계점 단락용량 {x['ssc']:.0f} MVA
충전 무효전력 합계 {r['qc']:.1f} Mvar (회선당 {r['qc_per']:.1f} Mvar), Qc/정격 {r['ratio']:.3f} → {LT[q]}
부하전류 저항손실 {r['loss']:.2f} MW ({r['loss_pct']:.2f}%, 역률 1 가정, 총 손실 아님) → {LT[l]}
SCR {r['scr']:.2f} → {LT[s]}
등급 경계는 수업용 가정이며 공인 기준이 아님.

[근거 문서 발췌]
{docs}

[작성 지시]
한국어로, 아래 다섯 제목을 "## 제목" 형식으로 쓰고 각 항목은 "- " 글머리표로 짧게 쓰세요. 전체 350단어 이내.
## 핵심 판단
## 계통 리스크 해석
## 기자재·공급망 영향
## 조달 권고 조치 (우선순위 순 3~5개)
## 한계와 추가 확인 사항
규칙: 각 문장 끝에 근거를 [계산] 또는 [PLAN-2] 같은 문서 ID로 표시. 위에 없는 납기(개월)·가격·공급사명·COD 지연 기간은 만들지 말고 "확인 필요"로 쓰세요. 숫자는 위 계산값만 인용하세요."""


def _secret(name: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception:
        return default


def _gemini_once(key: str, model: str, prompt: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", model):
        raise RuntimeError("모델 ID 형식 오류")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps({"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                         "generationConfig": {"maxOutputTokens": 2048}}, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("연결 실패 (네트워크)") from None
    parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts", [])
    text = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
    if not text:
        raise RuntimeError("빈 응답")
    return text


def call_gemini(key: str, prompt: str) -> tuple[str, str]:
    """설정 모델 → 404면 대체 모델 순서로 시도. 429·5xx는 그대로 표시."""
    tried = []
    for m in (_secret("GEMINI_MODEL", DEFAULT_MODEL), *FALLBACK_MODELS):
        if not m or m in tried:
            continue
        tried.append(m)
        try:
            return _gemini_once(key, m, prompt), m
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
    raise RuntimeError(f"사용 가능한 모델을 찾지 못함 (시도: {', '.join(tried)})")


def check_ai(text: str) -> list[str]:
    issues = []
    ok_q = [r["qc"], r["qc_per"], r["per_km"], r["per_km"] * x["n"]]
    for m in re.finditer(r"([\d,]+(?:\.\d+)?)\s*Mvar", text, re.I):
        v = float(m.group(1).replace(",", ""))
        if not any(abs(v - a) <= .15 for a in ok_q):
            issues.append(f"{m.group(0)} 은(는) 계산값과 다릅니다")
    for m in re.finditer(r"SCR[^\d]{0,6}([\d.]+)", text, re.I):
        try:
            v = float(m.group(1).rstrip("."))
        except ValueError:
            continue
        if not any(abs(v - a) <= .02 for a in (r["scr"], 2, 3)):
            issues.append(f"SCR {m.group(1)} 은(는) 계산값 {r['scr']:.2f}와 다릅니다")
    known = {"계산", *(d[0] for d in DOCS)}
    bad = sorted({c for c in re.findall(r"\[([A-Za-z]+-?\d*|계산)\]", text) if c not in known})
    if bad:
        issues.append("등록되지 않은 인용: " + ", ".join(bad))
    return issues


fingerprint = json.dumps(x, sort_keys=True, ensure_ascii=False)
with tabs[4]:
    st.subheader("⑤ AI 해석 · Gemini")
    key = _secret("GEMINI_API_KEY")
    if key:
        st.success("Gemini API 키 확인됨 (Streamlit Secrets)")
    else:
        st.warning("Streamlit Secrets에 GEMINI_API_KEY가 없습니다. 아래 규칙 기반 요약만 표시합니다.")
    st.caption("위 계산 결과와 근거 문서 발췌를 Gemini에 보내 기자재·공급망·일정 영향을 해석합니다. 모델이 404이면 자동으로 다른 모델로 바꿔 호출합니다.")
    with st.expander("Gemini에 보내는 내용 보기"):
        st.text(build_prompt())
    agree = st.checkbox("가상 단지 조건과 공개 문서 발췌만 전송됨을 확인합니다.")
    if st.button("AI 해석 생성", type="primary", disabled=not (key and agree)):
        with st.spinner("Gemini 응답 대기 중…"):
            try:
                text, used = call_gemini(key, build_prompt())
                st.session_state.ai = dict(text=text, model=used, fp=fingerprint, issues=check_ai(text))
            except RuntimeError as e:
                msg = str(e)
                hint = (" · 할당량 초과입니다. 잠시 후 다시 누르세요." if "429" in msg else
                        " · 서버 일시 오류입니다. 다시 누르세요." if re.search(r"HTTP 5\d\d", msg) else
                        " · API 키를 확인하세요." if re.search(r"HTTP 40[03]", msg) else "")
                st.error(f"호출 실패: {msg}{hint}")
    ai = st.session_state.get("ai")
    if ai and ai["fp"] == fingerprint:
        st.markdown(f"**실제 LLM 응답 · 모델 `{ai['model']}` · 전문가 검토 전 초안**")
        st.markdown(ai["text"])
        if ai["issues"]:
            st.error("자동 검증 확인 필요: " + " / ".join(ai["issues"]))
        else:
            st.success("자동 검증 통과: Mvar·SCR 수치가 계산값과 일치, 인용은 등록 문서 또는 [계산]. 원문 타당성은 직접 확인하세요.")
    else:
        if ai:
            st.info("조건이 바뀌었습니다. AI 해석을 다시 생성하세요.")
        st.markdown("**규칙 기반 요약 (LLM 미호출)**")
        st.write(f"{lead} 저항손실은 {r['loss_pct']:.2f}%({LT[l]}), SCR은 {r['scr']:.2f}({LT[s]})입니다. "
                 "기자재 사양이 확정되기 전에는 발주 수량·가격·납기·COD 영향을 확정하지 않습니다.")

    def report_html() -> str:
        e = html.escape
        ai_ok = ai and ai["fp"] == fingerprint
        body = e(ai["text"]) if ai_ok else e(lead)
        sc = "".join(f"<tr><td>{e(a)}</td><td>{e(b)}</td><td>{e(c)}</td><td>{LT[d]}</td></tr>" for a, b, c, d in screen)
        eqh = "".join(f"<tr><td>{e(a)}</td><td>{LT[b]}</td><td>{e(c)}</td></tr>" for a, b, c in eq)
        return f"""<!doctype html><meta charset="utf-8"><title>WindGrid 보고서</title>
<style>body{{font:15px/1.6 sans-serif;max-width:780px;margin:32px auto;padding:0 16px;color:#10223a}}table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #d9e3ee;padding:6px;text-align:left}}pre{{white-space:pre-wrap;background:#f4f8fc;padding:12px}}</style>
<h1>해상풍력 계통연계 · 공급망 영향 분석</h1><p>{e(x['name'])} · {x['mw']:.0f} MW · {x['km']:.0f} km · {x['kv']} kV · {x['n']}회선 · {date.today():%Y-%m-%d}</p>
<h2>계산 결과</h2><ul><li>충전 무효전력 {r['qc']:.1f} Mvar (회선당 {r['qc_per']:.1f})</li><li>Qc/정격 {r['ratio']:.3f}</li><li>저항손실 {r['loss']:.2f} MW ({r['loss_pct']:.2f}%)</li><li>SCR {r['scr']:.2f}</li></ul>
<h2>리스크 판정</h2><table><tr><th>지표</th><th>값</th><th>경계</th><th>등급</th></tr>{sc}</table>
<h2>기자재 · 공급망</h2><table><tr><th>기자재</th><th>우선순위</th><th>조치</th></tr>{eqh}</table>
<h2>{'AI 해석 (' + e(ai['model']) + ', 전문가 검토 전)' if ai_ok else '규칙 기반 요약'}</h2><pre>{body}</pre>
<p style="color:#4a5d75;font-size:13px">수업용 가정값 기반 간이 모델. 등급 경계는 공인 기준이 아니며 납기·가격·COD 영향은 산출하지 않음.</p>"""

    st.download_button("보고서 저장 (HTML)", report_html(), "windgrid_report.html", "text/html")

with tabs[5]:
    st.markdown(f"""
- 충전 무효전력(회선당) `Qc = V² · 2πf · C · ℓ` → 현재 조건에서 회선당 {r['per_km']:.2f} Mvar/km
- 부하전류 저항손실 `P_loss = P² · R · ℓ / (V² · n)` — 역률 1 가정, 충전전류·유전손실·변압기 손실 제외 (전체 송전손실 아님)
- 단락비 `SCR = 연계점 단락용량 / 정격용량`
- 등급 경계(Qc/정격 0.2·0.4, 손실 1%·3%, SCR 3·2)는 수업용 가정이며 공인 기술기준이 아님
- 동적 해석(과도 안정도, 고조파, 개폐 서지)은 범위 밖
""")

st.caption("스마트그리드 개인 프로젝트 · 곽나빈 · 공개 자료 기반 가상 단지 · 계산은 코드, 해석은 LLM · v0.5")
