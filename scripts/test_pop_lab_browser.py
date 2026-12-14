#!/usr/bin/env python3
"""Headless desktop and iPhone P.O.P Lab render with production theme CSS.

Runs the actual production renderer with a local Streamlit server. No broker
credentials, network market data, previews or order submissions are available.
"""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = '''
import ast
from pathlib import Path
from datetime import date, datetime, timedelta, time
import hashlib
from zoneinfo import ZoneInfo
import streamlit as st
from src import pop_lab_ui as ui
from src.pop_lab_data import OptionQuote, SpotQuote, LoadedSymbol
from src.pop_lab_math import analyze
from src.pop_lab_scan import Candidate, ScanResult

ET = ZoneInfo("America/New_York")

class NoBroker:
    is_offline = True
    def __getattr__(self, name):
        def blocked(*args, **kwargs):
            raise AssertionError("Synthetic mobile fixture attempted broker method: " + name)
        return blocked

st.set_page_config(page_title="P.O.P Lab mobile fixture", layout="wide")
# Load the exact shared stylesheet without executing the legacy terminal core
# (which would initialize broker and authentication flows in this fixture).
core_path = Path(ui.__file__).with_name("terminal_core.py")
core_ast = ast.parse(core_path.read_text(encoding="utf-8"))
shared_style = next(
    ast.literal_eval(node.args[0]) for node in ast.walk(core_ast)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    and node.func.attr == "markdown" and node.args
    and isinstance(node.args[0], ast.Constant)
    and isinstance(node.args[0].value, str)
    and "--bb-orange:" in node.args[0].value
)
st.markdown(shared_style, unsafe_allow_html=True)
from src.theme import install_typing_caret_theme
install_typing_caret_theme()
now = datetime.now(ET)
expiry = (now + timedelta(days=7)).date()
settlement = datetime.combine(expiry, time(16, 0), ET)
quotes = []
for action, kind, strike in (("BUY", "PUT", 660), ("SELL", "PUT", 665),
                             ("SELL", "CALL", 733), ("BUY", "CALL", 738)):
    bid, ask = (.15, .20) if action == "BUY" else (.45, .50)
    quotes.append(OptionQuote(
        symbol="XSP", root_symbol="XSP", kind=kind, strike=strike, expiration=expiry,
        bid=bid, ask=ask, bid_size=100, ask_size=100, quote_time=now, chain_time=now,
        iv=.224, delta=0.0, gamma=0.0, theta=0.0, vega=0.0, rho=0.0,
        volume=100, open_interest=500, multiplier=100, exercise_style="EUROPEAN",
        settlement="CASH", settlement_time=settlement,
        osi_key=f"XSP{expiry:%y%m%d}{kind[0]}{round(strike*1000):08d}",
        quote_type="REALTIME",
    ))
legs = tuple(q.to_leg(action) for q, action in zip(quotes, ("BUY", "SELL", "SELL", "BUY")))
analysis = analyze(legs, spot=706.62, atm_iv=.224,
                   valuation_time=now, settlement_time=settlement)
candidate = Candidate(
    "XSP", 706.62, "Iron condor", expiry, legs, analysis, 70.0, (), .224,
    analysis.expected_move, 95.0, tuple(quotes),
    {name: 0.0 for name in ("delta", "gamma", "theta", "vega", "rho")},
    is_index=True, reliability_score=60.0, execution_score=80.0,
)
state = ui._clean_state({
    "watchlists": {"Cash-Settled Indexes": ["XSP"]}, "selected": ["XSP"],
    "settings": {"mode": "High Probability Mode", "relax_rr": True},
})
def restored(vault):
    return ui._clean_state(st.session_state.get("_pop_state_" + ui._memory_key(vault), state)), True
ui._load = restored
ui._MEMORY = lambda **kwargs: None
ui._verified_gex = lambda *args: "UNVERIFIED"
if "_pop_batches" not in st.session_state:
    st.session_state["_pop_batches"] = [ScanResult((candidate,), 1, 4, (), symbol="XSP")]
    st.session_state["_pop_scope"] = hashlib.sha256(b"XSP:1:45").hexdigest()
    st.session_state["_pop_math_signature"] = ("Natural", "Automatic", .65, 0.0)
    spot = SpotQuote("XSP", 706.62, "LAST", now, "REALTIME", "INDEX", None)
    st.session_state["_pop_loaded"] = {"XSP": LoadedSymbol(
        "XSP", 706.62, tuple(quotes), (expiry,), (), now, spot, (), True)}
ui.render_pop_lab(NoBroker(), vault_key="pop-browser-fixture")
'''


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="terminal-pop-mobile-") as directory:
        path = Path(directory) / "fixture.py"
        path.write_text(FIXTURE, encoding="utf-8")
        port = _port()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        process = subprocess.Popen(
            [sys.executable, "-m", "streamlit", "run", str(path),
             "--server.headless=true", "--server.address=127.0.0.1",
             f"--server.port={port}", "--browser.gatherUsageStats=false"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        driver = None
        try:
            health = f"http://127.0.0.1:{port}/_stcore/health"
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    with urlopen(health, timeout=2) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.5)
            else:
                raise AssertionError("Synthetic P.O.P Lab Streamlit server did not become healthy")

            options = Options()
            options.add_argument("--headless=new")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--window-size=1440,900")
            if os.environ.get("POP_LAB_CHROME_BINARY"):
                options.binary_location = os.environ["POP_LAB_CHROME_BINARY"]
            driver = webdriver.Chrome(options=options)
            for width, height, dpr, mobile in ((1440, 900, 1, False), (440, 956, 3, True)):
                driver.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": dpr,
                    "mobile": mobile,
                })
                driver.get(f"http://127.0.0.1:{port}/")
                WebDriverWait(driver, 60).until(
                    lambda browser: "WINNER" in browser.find_element(By.TAG_NAME, "body").text
                )
                WebDriverWait(driver, 30).until(
                    lambda browser: len(browser.find_elements(By.CSS_SELECTOR, "[data-testid='stPlotlyChart']")) > 0
                )
                observed = driver.execute_script("""
                const viewport = document.documentElement.clientWidth;
                const cards = [...document.querySelectorAll('.st-key-pop_lab .pl-card')];
                const buttons = [...document.querySelectorAll('.st-key-pop_lab button')];
                const chart = document.querySelector('.st-key-pop_lab [data-testid="stPlotlyChart"]');
                const grid = document.querySelector('.st-key-pop_lab .pl-cards');
                const cell = grid && getComputedStyle(grid).gridTemplateColumns.split(' ').length;
                const root = document.querySelector('.st-key-pop_lab');
                const selector = '[data-testid="stTextInput"] input,' +
                    '[data-testid="stNumberInput"] input,' +
                    '[data-testid="stSelectbox"] [role="combobox"],' +
                    '[data-testid="stMultiSelect"] [role="combobox"]';
                function rgba(value) {
                    const parts = (value.match(/[\\d.]+/g) || []).map(Number);
                    return parts.length >= 3 ? parts : [0, 0, 0, 0];
                }
                function luminance([r, g, b]) {
                    const channels = [r,g,b].map(c => {
                        const s = c / 255;
                        return s <= .04045 ? s / 12.92 : Math.pow((s + .055) / 1.055, 2.4);
                    });
                    return .2126*channels[0] + .7152*channels[1] + .0722*channels[2];
                }
                function paintedBackground(node) {
                    for (let el=node; el; el=el.parentElement) {
                        const value=getComputedStyle(el).backgroundColor;
                        if (rgba(value)[3] === undefined || rgba(value)[3] > .99) return value;
                    }
                    return 'rgb(0,0,0)';
                }
                const inputs = [...root.querySelectorAll(selector)].filter(el => {
                    const rect=el.getBoundingClientRect();
                    return rect.width >= 15 && rect.height >= 15;
                }).map(el => {
                    const rect=el.getBoundingClientRect();
                    const style=getComputedStyle(el);
                    const color=style.webkitTextFillColor || style.color;
                    const background=paintedBackground(el);
                    const a=luminance(rgba(color)), b=luminance(rgba(background));
                    return {
                        type:el.closest('[data-testid]')?.getAttribute('data-testid'),
                        label:el.getAttribute('aria-label') || el.closest('[data-testid]')?.innerText?.slice(0,35),
                        color, background, ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05),
                        left:rect.left,right:rect.right,width:rect.width,
                    };
                });
                const alignmentGaps = [...root.querySelectorAll('[data-testid="stHorizontalBlock"]')]
                    .map(row => [...row.querySelectorAll(':scope > [data-testid="stColumn"]')]
                        .map(col => {
                            const field=col.querySelector(
                                '[data-testid="stNumberInput"] input,' +
                                '[data-testid="stSelectbox"] [role="combobox"],' +
                                '[data-testid="stTextInput"] input');
                            if (!field || field.getBoundingClientRect().width < 15) return null;
                            return {columnTop:col.getBoundingClientRect().top,
                                    fieldTop:field.getBoundingClientRect().top};
                        }).filter(Boolean))
                    .flatMap(fields => {
                        const sameLine = [];
                        for (const field of fields) {
                            const group = sameLine.find(g => Math.abs(g[0].columnTop-field.columnTop) <= 3);
                            if (group) group.push(field); else sameLine.push([field]);
                        }
                        return sameLine.filter(g => g.length >= 2)
                            .map(g => Math.max(...g.map(f => f.fieldTop))-
                                      Math.min(...g.map(f => f.fieldTop)));
                    });
                return {
                  viewport, documentWidth: document.documentElement.scrollWidth,
                  bodyWidth: document.body.scrollWidth, cardCount: cards.length,
                  cardsWithinViewport: cards.every(el => el.getBoundingClientRect().right <= viewport+3),
                  controlCount: buttons.length, chartWidth: chart && chart.getBoundingClientRect().width,
                  gridColumns: cell, inputs, alignmentGaps,
                };
                """)
                assert observed["viewport"] == width, observed
                assert observed["documentWidth"] <= width + 3, observed
                assert observed["bodyWidth"] <= width + 3, observed
                assert observed["cardsWithinViewport"] and observed["cardCount"] >= 9, observed
                assert observed["controlCount"] >= 8, observed
                assert observed["chartWidth"] and observed["chartWidth"] <= width, observed
                assert (observed["gridColumns"] == 2 if mobile
                        else observed["gridColumns"] >= 5), observed
                assert len(observed["inputs"]) >= 15, observed
                assert all(x["ratio"] >= 4.5 for x in observed["inputs"]), observed
                assert all(x["left"] >= -2 and x["right"] <= width + 3 for x in observed["inputs"]), observed
                if not mobile:
                    assert len(observed["alignmentGaps"]) >= 3, observed
                assert all(gap <= 6 for gap in observed["alignmentGaps"]), observed
                assert "E*TRADE PREVIEW ACCEPTED" not in driver.find_element(By.TAG_NAME, "body").text
                print(f"P.O.P Lab {width}px browser contrast/layout PASS:", observed)
            return 0
        finally:
            if driver:
                driver.quit()
            process.terminate()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=6)


if __name__ == "__main__":
    raise SystemExit(main())
