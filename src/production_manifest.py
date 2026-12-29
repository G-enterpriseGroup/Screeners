"""Single source of truth for Raj's Terminal production feature ownership.

READ THIS BEFORE EDITING FEATURE CODE.

This module is intentionally data-only. It does not import Streamlit or any
feature module, so the architecture validator can read it safely.

Rules:
- `entry` = file the terminal currently imports/calls for that feature.
- `owner` = primary file to edit for normal feature UI/behavior changes.
- `support` = files that may be edited only when the requested change belongs
  to that supporting responsibility.
- Historical version files not listed here should be treated as legacy unless
  a production owner explicitly imports them.
"""

from __future__ import annotations


FEATURE_ROUTES = {
    "strategies": {
        "entry": "src/strategies_ui.py",
        "owner": "src/strategies_ui.py",
        "support": ["src/watchlist_sources.py", "src/pop_lab_universe.py", "src/etrade_client.py", "src/components/strategy_ma_grid_v1/index.html"],
    },
    "bridge": {
        "entry": "src/bridge_ui.py",
        "owner": "src/bridge_ui.py",
        "support": ["src/bridge_tickets.py", "src/bridge_inbox.py", "src/bridge_inbox_ui.py", "src/bridge_execution.py", "src/option_book.py", "src/vertical_options.py", "src/etrade_client.py"],
    },
    "networth": {
        "entry": "src/networth_ui.py",
        "owner": "src/networth_ui.py",
        "support": ["src/networth.py", "src/networth_store.py", "src/networth_email.py", "scripts/sync_networth.py", "src/components/networth_buckets_v1/index.html"],
    },
    "risk_sizing": {
        "entry": "src/risk_sizing_ui_v7.py",
        "owner": "src/risk_sizing_ui_v10.py",
        "support": [
            "src/risk_sizing_ui_v9.py",
            "src/risk_sizing_ui_v2.py",
            "src/risk_sizing.py",
            "src/ticker_autocomplete.py",
        ],
    },
    "schwab_risk_sizing": {
        "entry": "src/schwab_risk_sizing_ui.py",
        "owner": "src/schwab_risk_sizing_ui.py",
        "support": ["src/risk_sizing.py"],
    },
    "heatmaps": {
        "entry": "src/heatmaps_ui.py",
        "owner": "src/heatmaps_ui.py",
        "support": ["src/components/risk_book_state_v1/index.html"],
    },
    "gex": {
        "entry": "src/gex_workspace_v2.py",
        "owner": "src/gex_ui_v3.py",
        "support": ["src/gex_ui.py"],
    },
    "etrade_connection": {
        "entry": "src/etrade_connection_ui_v2.py",
        "owner": "src/etrade_connection_ui_v2.py",
        "support": ["src/etrade_client.py", "src/session_persistence.py"],
    },
    "holdings": {
        "entry": "src/holdings_snapshot_mode.py",
        "owner": "src/holdings_snapshot_mode.py",
        "support": [
            "src/stockanalysis_portfolio_v5.py",
            "src/stockanalysis_cache.py",
        ],
    },
    "performance": {
        "entry": "src/performance_ui.py",
        "owner": "src/performance_ui.py",
        "support": ["src/etrade_client.py"],
    },
    "rebalance_portfolio": {
        "entry": "src/rebalance_portfolio_ui.py",
        "owner": "src/rebalance_portfolio_ui.py",
        "support": [
            "src/risk_sizing_ui.py",
            "src/risk_sizing_ui_v2.py",
            "src/risk_sizing.py",
        ],
    },
    "verti_phone": {
        "entry": "src/verti_phone_ui.py",
        "owner": "src/verti_phone_ui.py",
        "support": [
            "src/components/vp_spread_scroller_v1/index.html",
            "src/components/vp_pricing_preference_v1/index.html",
            "src/vertical_options.py",
            "src/vertical_options_store.py",
            "src/yfinance_options.py",
            "src/option_book.py",
            "src/etrade_client.py",
        ],
    },
    "reverse_iron_condor": {
        "entry": "src/reverse_iron_condor_ui.py",
        "owner": "src/reverse_iron_condor_ui.py",
        "support": [
            "src/reverse_iron_condor.py",
            "src/reverse_iron_condor_store.py",
            "src/components/ric_spread_scroller_v1/index.html",
            "src/components/ric_pricing_preference_v1/index.html",
            "src/components/vertical_quote_bridge_v1/index.html",
            "src/yfinance_options.py",
            "src/option_book.py",
            "src/etrade_client.py",
        ],
    },
    "earnings_calendars": {
        "entry": "src/earnings_calendar_ui.py",
        "owner": "src/earnings_calendar_ui.py",
        "support": ["src/earnings_calendar.py", "src/earnings_calendar_sources.py", "src/option_book.py", "src/yfinance_options.py", "src/etrade_client.py"],
    },
    "pop_lab": {
        "entry": "src/pop_lab_ui.py",
        "owner": "src/pop_lab_ui.py",
        "support": ["src/pop_lab_math.py", "src/pop_lab_data.py", "src/pop_lab_scan.py", "src/pop_lab_jobs.py", "src/pop_lab_universe.py", "src/watchlist_sources.py", "src/data/pop_lab_sp500.json", "src/vertical_options.py", "src/option_book.py", "src/etrade_client.py", "src/components/risk_book_state_v1/index.html"],
    },
    "option_book": {
        "entry": "src/option_book_ui.py",
        "owner": "src/option_book_ui.py",
        "support": [
            "src/option_book.py",
            "src/etrade_client.py",
            "src/ticker_autocomplete.py",
        ],
    },
    "navigation": {
        "entry": "src/tab_bar_v4.py",
        "owner": "src/tab_bar_v4.py",
        "support": ["src/components/terminal_tabs_v3/index.html"],
    },
    "fixed_income": {
        "entry": "src/fixed_income_ui.py",
        "owner": "src/fixed_income_ui.py",
        "support": ["src/fixed_income.py", "src/etrade_client.py", "src/acquisition_ui.py"],
    },
    "bull_debit_spread": {
        "entry": "src/bull_debit_ui.py",
        "owner": "src/bull_debit_ui.py",
        "support": ["src/bull_debit_spread.py"],
    },
    "shared_theme": {
        "entry": "src/theme.py",
        "owner": "src/theme.py",
        "support": ["src/layout_guardrails.py", "src/visual_safety.py"],
    },
}


# Files that are shared infrastructure. Do not use them as the first place to
# implement a feature-specific visual/UI request.
SHARED_INFRASTRUCTURE = {
    "streamlit_app.py",
    "src/terminal_core.py",
    "src/etrade_data_cache.py",
}


__all__ = ["FEATURE_ROUTES", "SHARED_INFRASTRUCTURE"]
