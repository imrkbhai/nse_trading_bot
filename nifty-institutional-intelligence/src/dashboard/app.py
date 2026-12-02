"""Nifty Institutional Intelligence dashboard."""
from __future__ import annotations
import plotly.graph_objects as go
import streamlit as st
from src.database import Repository

st.set_page_config(page_title="Nifty Institutional Intelligence",
                   page_icon="📊", layout="wide")


@st.cache_resource
def get_repo():
    return Repository()


def gauge(value, title):
    fig = go.Figure(go.Indicator(
        mode="gauge+number", value=value, title={"text": title},
        gauge={"axis": {"range": [0, 100]}, "bar": {"color": "#1f77b4"},
               "steps": [{"range": [0, 40], "color": "#f8d7da"},
                         {"range": [40, 60], "color": "#fff3cd"},
                         {"range": [60, 100], "color": "#d4edda"}]}))
    fig.update_layout(height=260, margin=dict(t=50, b=10))
    return fig


st.sidebar.title("📊 Institutional Intelligence")
symbol = st.sidebar.selectbox("Symbol", ["NIFTY", "BANKNIFTY", "FINNIFTY"])

repo = get_repo()
df = repo.latest_summary(symbol)

st.header(f"🏠 Market Dashboard — {symbol}")

if df.empty:
    st.info("No analytics yet. Run: python smoke_test.py")
else:
    r = df.iloc[0]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Market Bias", r["market_bias"])
    c2.metric("Smart Money", f"{r['smart_money_score']:.0f}", r["smart_money_label"])
    c3.metric("PCR", f"{r['total_pcr']:.2f}")
    c4.metric("India VIX", f"{r['vix']:.2f}")

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("Spot", f"{r['spot']:.0f}")
    c6.metric("Max Pain", f"{r['max_pain']:.0f}")
    c7.metric("Expected High", f"{r['expected_high']:.0f}")
    c8.metric("Expected Low", f"{r['expected_low']:.0f}")

    st.divider()
    g1, g2, g3 = st.columns(3)
    g1.plotly_chart(gauge(r["smart_money_score"], "Smart Money"), use_container_width=True)
    g2.plotly_chart(gauge(r["fii_score"], "FII Score"), use_container_width=True)
    g3.plotly_chart(gauge(r["dii_score"], "DII Score"), use_container_width=True)

    st.divider()
    st.subheader("Next-Session Probability")
    p1, p2, p3 = st.columns(3)
    p1.metric("Bullish", f"{r['prob_bullish']:.1f}%")
    p2.metric("Neutral", f"{r['prob_neutral']:.1f}%")
    p3.metric("Bearish", f"{r['prob_bearish']:.1f}%")
    st.caption(f"Confidence: {r['confidence']} — model estimate, not advice.")

    st.divider()
    st.subheader("Historical Summary")
    st.dataframe(repo.summary_trend(symbol, 30), use_container_width=True)
