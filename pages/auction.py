"""Show the public video-project auction gag without account or database access."""

from pathlib import Path

import streamlit as st


st.set_page_config(
    page_title="Auction | Beach Bums",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Keep the supplied website image edge to edge and remove application chrome.
st.html("""
<style>
[data-testid="stSidebar"],
[data-testid="stSidebarCollapsedControl"],
[data-testid="stHeader"],
[data-testid="stToolbar"],
footer { display: none !important; }
[data-testid="stAppViewContainer"],
[data-testid="stMain"] { background: white; }
[data-testid="stMainBlockContainer"] {
    padding: 0;
    max-width: none;
}
[data-testid="stImage"] button { display: none; }
</style>
""")

st.image(Path(__file__).parent / "assets" / "auction.jpg", width="stretch")
