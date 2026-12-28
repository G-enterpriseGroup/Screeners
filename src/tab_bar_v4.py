"""Clickable + draggable terminal tab bar for Raj's Terminal.

OWNERSHIP / EDITING NOTES
-------------------------
THIS FILE owns only the TOP TERMINAL NAVIGATION shell.

EDIT HERE for:
- top-level tab sizing / spacing / appearance;
- the Streamlit component frame that contains the top tab bar;
- tab order persistence and active-tab routing state.

DO NOT edit here for:
- Risk Sizing content;
- GEX content/subtabs/tables;
- E*TRADE OAuth layout;
- Holdings content;
- municipal or bull-debit feature content.

Standing layout rule: the navigation must reserve ONLY the pixels it actually
uses. Never leave a default Streamlit component-height spacer below the bar.

V4 is navigation-only: it never renders tab content itself. This prevents
cached helper modules from leaving an old feature scaffold on screen. The main
Streamlit entrypoint owns all tab rendering, including GEX.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

import streamlit as st
import streamlit.components.v1 as components

from src.layout_guardrails import install_layout_guardrails


# ==============================
# FEATURE OWNERSHIP
# ==============================

# Dormant routes stay implemented in streamlit_app.py and their feature modules.
# Remove a key from this set and add it back to DEFAULT_TAB_ORDER when re-enabled.
DISABLED_TAB_ROUTES = {"OPTION BOOK", "ORDERS", "MUNI SCREENERS", "BULL DEBIT SPREAD", "PERFORMANCE", "SCHWAB RISK SIZING", "REBALANCE PORTFOLIO", "PROTECTIVE PUTS"}

DEFAULT_TAB_ORDER = [
    "BRIDGE",
    "HOLDINGS",
    "NETWORTH",
    "ACQUISITION",
    "FIXED INCOME",
    "RISK SIZING",
    "VERTICAL OPTIONS",
    "VERTI PHONE",
    "R.I.C.",
    "P.O.P LAB",
    "EARNINGS CALENDARS",
    "STRATEGIES",
    "GEX",
    "HEATMAPS",
]

TAB_DISPLAY_LABELS = {
    # Keep the stable internal route key so existing saved tab state/order survives.
    "RISK SIZING": "E*TRADE RISK SIZING",
    "P.O.P LAB": "P.O.P Lab",
    "STRATEGIES": "Strategies",
}

NAV_FRAME_HEIGHT = 48

_COMPONENT_PATH = Path(__file__).parent / "components" / "terminal_tabs_v3"
_terminal_tabs = components.declare_component(
    "raj_terminal_tabs_v4",
    path=str(_COMPONENT_PATH),
)

install_layout_guardrails()


# ==============================
# TOP NAVIGATION CSS
# ==============================

# Emit on EVERY render: Python imports are cached across tabs and sessions.
# A keyed native container is the navigation boundary; never guess iframe titles
# or resize ancestors from inside the component. Charts retain their own height.
_NAVIGATION_CSS = """
<style>
.st-key-terminal_navigation {
    gap:0 !important;
    margin:0 !important;
    padding:0 !important;
    height:48px !important;
    min-height:48px !important;
    max-height:48px !important;
    overflow:hidden !important;
}
.st-key-terminal_navigation [data-testid="stElementContainer"],
.st-key-terminal_navigation [data-testid="stCustomComponentV1"],
.st-key-terminal_navigation iframe {
    display:block !important;
    height:48px !important;
    min-height:48px !important;
    max-height:48px !important;
    margin:0 !important;
    padding:0 !important;
    overflow:hidden !important;
}

    /* Table-header styling historically lived with the tab shell. Keep it
       unchanged here until it is intentionally moved to a shared table theme. */
    [data-testid="stDataFrame"] [role="columnheader"],
    [data-testid="stDataEditor"] [role="columnheader"] {
        background:#fb8b1e !important;
        color:#000 !important;
        -webkit-text-fill-color:#000 !important;
        border-color:#000 !important;
        font-family:"Courier New",monospace !important;
        font-weight:900 !important;
        text-transform:uppercase !important;
        min-width:0 !important;
    }

    [data-testid="stDataFrame"] [role="columnheader"] *,
    [data-testid="stDataEditor"] [role="columnheader"] * {
        color:#000 !important;
        -webkit-text-fill-color:#000 !important;
        font-weight:900 !important;
        min-width:0 !important;
    }

    [data-testid="stTable"] thead,
    [data-testid="stTable"] thead tr,
    [data-testid="stTable"] thead tr th {
        background:#fb8b1e !important;
        color:#000 !important;
        -webkit-text-fill-color:#000 !important;
        border-color:#000 !important;
        font-family:"Courier New",monospace !important;
        font-weight:900 !important;
        text-transform:uppercase !important;
        min-width:0 !important;
        overflow-wrap:anywhere !important;
    }

    [data-testid="stTable"] thead tr th * {
        color:#000 !important;
        -webkit-text-fill-color:#000 !important;
        font-weight:900 !important;
    }
</style>
"""


# ==============================
# TAB STATE STORAGE
# ==============================

@st.cache_resource
def _tab_state_vault() -> dict[str, dict[str, Any]]:
    return {}


def _clean_order(order: Iterable[str] | None) -> list[str]:
    candidate = [str(item) for item in (order or [])]
    out: list[str] = []
    for item in candidate:
        if item in DEFAULT_TAB_ORDER and item not in out:
            out.append(item)
    # Migrate older saved layouts: make the new Acquisition tab discoverable
    # beside Performance instead of appending it outside the visible tab strip.
    # An explicitly reordered Acquisition tab keeps the user's chosen position.
    if "ACQUISITION" not in out and "PERFORMANCE" in out:
        out.insert(out.index("PERFORMANCE") + 1, "ACQUISITION")
    elif "ACQUISITION" not in out and "PERFORMANCE" in candidate:
        before_performance = set(candidate[:candidate.index("PERFORMANCE")])
        out.insert(sum(item in before_performance for item in out), "ACQUISITION")
    if "NETWORTH" not in out and "HOLDINGS" in out:
        out.insert(out.index("HOLDINGS") + 1, "NETWORTH")
    if "FIXED INCOME" not in out and "ACQUISITION" in out:
        out.insert(out.index("ACQUISITION") + 1, "FIXED INCOME")
    if "VERTI PHONE" not in out and "VERTICAL OPTIONS" in out:
        out.insert(out.index("VERTICAL OPTIONS") + 1, "VERTI PHONE")
    if "R.I.C." not in out and "VERTICAL OPTIONS" in out:
        insert_at = out.index("VERTICAL OPTIONS") + 1
        if insert_at < len(out) and out[insert_at] == "VERTI PHONE":
            insert_at += 1
        out.insert(insert_at, "R.I.C.")
    if "P.O.P LAB" not in out and "R.I.C." in out:
        out.insert(out.index("R.I.C.") + 1, "P.O.P LAB")
    if "EARNINGS CALENDARS" not in out and "P.O.P LAB" in out:
        out.insert(out.index("P.O.P LAB") + 1, "EARNINGS CALENDARS")
    for item in DEFAULT_TAB_ORDER:
        if item not in out:
            out.append(item)
    # Bridge is the shared broker workspace and always leads saved layouts.
    out.remove("BRIDGE")
    out.insert(0, "BRIDGE")
    return out


def _clean_active(active: Any, order: list[str]) -> str:
    active = str(active or "")
    return active if active in order else order[0]


def _same_state(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        list(left.get("order") or []) == list(right.get("order") or [])
        and str(left.get("active") or "") == str(right.get("active") or "")
    )


def _load(vault_key: str) -> dict[str, Any]:
    session = st.session_state.get("terminal_tab_state")
    if isinstance(session, dict):
        order = _clean_order(session.get("order"))
        active = _clean_active(session.get("active"), order)
        return {"order": order, "active": active}

    saved = _tab_state_vault().get(str(vault_key), {})
    order = _clean_order(saved.get("order") or DEFAULT_TAB_ORDER)
    active = _clean_active(saved.get("active") or order[0], order)
    state = {"order": order, "active": active}
    st.session_state["terminal_tab_state"] = state
    return state


def _save(vault_key: str, order: Iterable[str], active: Any) -> dict[str, Any]:
    clean_order = _clean_order(order)
    clean_active = _clean_active(active, clean_order)
    state = {"order": clean_order, "active": clean_active}
    st.session_state["terminal_tab_state"] = state
    _tab_state_vault()[str(vault_key)] = dict(state)
    return state


# ==============================
# PUBLIC RENDER ENTRYPOINT
# ==============================

def render_terminal_tab_bar(vault_key: str) -> tuple[list[str], str]:
    """Render navigation only and return the active terminal tab."""
    state = _load(vault_key)
    requested = st.session_state.pop("_terminal_requested_tab", None)
    if requested in DEFAULT_TAB_ORDER:
        state = _save(vault_key, state["order"], requested)
        st.session_state["_terminal_navigation_revision"] = (
            int(st.session_state.get("_terminal_navigation_revision", 0)) + 1
        )
    route_revision = int(st.session_state.get("_terminal_navigation_revision", 0))
    storage_key = "raj-terminal-tabs-" + str(vault_key)[:16]

    st.html(_NAVIGATION_CSS)
    with st.container(key="terminal_navigation", gap=None):
        result = _terminal_tabs(
            tabs=state["order"],
            active=state["active"],
            display_labels=TAB_DISPLAY_LABELS,
            storage_key=storage_key,
            route_revision=route_revision,
            height=NAV_FRAME_HEIGHT,
            key="raj_terminal_draggable_tabs_v4_layout_20260923",
            default={
                "order": state["order"],
                "active": state["active"],
                "action": "init",
                "event_id": 0,
                "route_revision": route_revision,
            },
        )

    if isinstance(result, dict) and result.get("route_revision", 0) == route_revision:
        proposed_order = _clean_order(result.get("order", state["order"]))
        proposed_active = _clean_active(
            result.get("active", state["active"]),
            proposed_order,
        )
        proposed = {"order": proposed_order, "active": proposed_active}
        if not _same_state(proposed, state):
            _save(vault_key, proposed_order, proposed_active)
            # The component above was rendered with the previous props. Start
            # the selected route only after it receives the matching state.
            st.rerun()

    acknowledged = _load(vault_key)
    return acknowledged["order"], acknowledged["active"]
