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
from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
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
# Six calendar days keeps this render fixture above 85% POP even at midnight.
expiry = (now + timedelta(days=6)).date()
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
    "settings": {"mode": "High Probability Mode", "relax_rr": True, "max_risk":800},
})
def restored(vault):
    return ui._clean_state(st.session_state.get("_pop_state_" + ui._memory_key(vault), state)), True
ui._load = restored
ui._MEMORY = lambda **kwargs: None
ui._verified_gex = lambda *args: "UNVERIFIED"
if "_pop_batches" not in st.session_state:
    st.session_state["_pop_batches"] = [ScanResult((candidate,), 1, 4, (), symbol="XSP")]
    st.session_state["_pop_scope"] = ui._scope_key(["XSP"], state["settings"])
    st.session_state["_pop_math_signature"] = ("Natural", "Automatic", .65, 0.0, True)
    spot = SpotQuote("XSP", 706.62, "LAST", now, "REALTIME", "INDEX", None)
    st.session_state["_pop_loaded"] = {"XSP": LoadedSymbol(
        "XSP", 706.62, tuple(quotes), (expiry,), (), now, spot, (), True)}
ui.render_pop_lab(NoBroker(), vault_key="pop-browser-fixture")
# Outside the P.O.P container: this must be readable through the shared theme,
# without the feature-local chip overrides masking an account-picker failure.
st.multiselect("E*TRADE ACCOUNTS", ["Preview account • 5474", "Preview account • 1111"],
               default=["Preview account • 5474"], key="shared_account_chip")
ui._scan_activity(True, "SCANNING FIXTURE")
if st.button("RUNNING TOOLBAR TEST", key="fixture_running_toolbar"):
    import time as _time
    _time.sleep(8)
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
                for title in ("SCANNER SETTINGS", "MANAGE WATCHLIST"):
                    def open_panel(browser):
                        try:
                            summary = browser.find_element(By.XPATH, "//summary[contains(.,'" + title + "')]")
                            if summary.find_element(By.XPATH, "..").get_attribute("open"):
                                return True
                            browser.execute_script("arguments[0].scrollIntoView({block:'center'});", summary)
                            summary.click()
                            return bool(summary.find_element(By.XPATH, "..").get_attribute("open"))
                        except (ElementClickInterceptedException, StaleElementReferenceException):
                            return False
                    WebDriverWait(driver, 20).until(open_panel)
                assert driver.find_element(By.CSS_SELECTOR, 'input[aria-label="CUSTOM POP %"]').get_attribute('value') == '80'
                assert float(driver.find_element(By.CSS_SELECTOR, 'input[aria-label="MAX RISK $"]').get_attribute('value')) == 800
                deep = driver.find_element(By.XPATH, "//label[.//input[@type='radio']][contains(.,'Deep')]//input")
                assert deep.is_selected()
                ranked = driver.find_element(By.XPATH, "//label[.//input[@type='radio']][contains(.,'Ranked')]//input")
                assert not ranked.is_selected()
                assert "DEEP // All eligible dates" in driver.find_element(By.TAG_NAME, "body").text
                ring = driver.find_element(By.CSS_SELECTOR, '.pop-scan-activity .pop-scan-ring')
                activity = driver.execute_script("""
                    const style=getComputedStyle(arguments[0]),box=arguments[0].getBoundingClientRect();
                    return {name:style.animationName,state:style.animationPlayState,
                        radius:style.borderRadius,width:box.width,height:box.height,
                        reduced:matchMedia('(prefers-reduced-motion: reduce)').matches};
                """, ring)
                assert activity['width'] > 0 and activity['height'] > 0 and activity['radius'] == '50%', activity
                assert activity['name'] == ('none' if activity['reduced'] else 'pop-scan-rotate'), activity
                if not activity['reduced']:
                    assert activity['state'] == 'running', activity
                for removed in ('MIN DTE','MAX DTE','MIN OPEN INTEREST','MAX SPREAD $','MAX |NET DELTA|',
                                'MIN MOVE PROTECTION %','CREDIT PROFIT TARGET %','DEBIT PROFIT TARGET %'):
                    assert not driver.find_elements(By.CSS_SELECTOR, 'input[aria-label="'+removed+'"]'), removed
                volume = driver.find_element(By.CSS_SELECTOR, 'input[aria-label="MIN VOLUME"]')
                assert volume.get_property('disabled') and float(volume.get_attribute('value')) == 1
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
                function contrast(first, second) {
                    const a=luminance(rgba(first)), b=luminance(rgba(second));
                    return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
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
                const switches = [...root.querySelectorAll('input[role="switch"]')]
                    .map(input => {
                        const label=input.closest('label');
                        const track=label?.querySelector(':scope > div:first-of-type');
                        if (!track) return {missingParts: true, label:label?.textContent};
                        const thumb=getComputedStyle(track,'::after');
                        const surface=paintedBackground(track.parentElement);
                        const style=getComputedStyle(track);
                        const edge=Math.max(
                            parseFloat(style.outlineWidth)>0 && style.outlineStyle!=='none'
                                ? contrast(style.outlineColor,surface) : 0,
                            parseFloat(style.borderTopWidth)>0 && style.borderTopStyle!=='none'
                                ? contrast(style.borderTopColor,surface) : 0);
                        const rect=track.getBoundingClientRect();
                        return {
                            label:label.textContent.trim(), checked:input.checked,
                            disabled:input.disabled || input.getAttribute('aria-disabled')==='true',
                            edgeRatio:edge,
                            thumbRatio:contrast(thumb.backgroundColor,paintedBackground(track)),
                            width:rect.width,height:rect.height,
                            left:rect.left,right:rect.right,
                            opacity:getComputedStyle(track).opacity,
                        };
                    });
                const tags=[...root.querySelectorAll('[data-testid="stMultiSelect"] [data-tag]')]
                    .map(tag => {
                        const title=tag.querySelector('[title]');
                        const remove=tag.querySelector('button[aria-label^="Remove"]');
                        const backdrop=paintedBackground(tag);
                        const rect=tag.getBoundingClientRect();
                        const icon=remove?.querySelector('path');
                        return {
                            label:title?.textContent?.trim(),
                            textRatio:title ? contrast(getComputedStyle(title).color,backdrop) : 0,
                            removeRatio:icon ? contrast(getComputedStyle(icon).stroke,backdrop) : 0,
                            hasRemove:!!remove, left:rect.left,right:rect.right,
                        };
                    });
                const uploaderHints=[...root.querySelectorAll(
                    '[data-testid="stFileUploaderDropzoneInstructions"] span')]
                    .map(el=>({text:el.textContent.trim(),ratio:contrast(
                        getComputedStyle(el).webkitTextFillColor || getComputedStyle(el).color,
                        paintedBackground(el))}));
                const sharedAccounts=[...document.querySelectorAll('.st-key-shared_account_chip [data-tag]')]
                    .map(tag=>{
                        const label=tag.querySelector('[title]'), icon=tag.querySelector('button path');
                        const backdrop=paintedBackground(tag), box=tag.getBoundingClientRect();
                        return {label:label?.textContent?.trim(),
                            textRatio:label?contrast(getComputedStyle(label).color,backdrop):0,
                            removeRatio:icon?contrast(getComputedStyle(icon).stroke,backdrop):0,
                            left:box.left,right:box.right};
                    });
                return {
                  viewport, documentWidth: document.documentElement.scrollWidth,
                  bodyWidth: document.body.scrollWidth, cardCount: cards.length,
                  cardsWithinViewport: cards.every(el => el.getBoundingClientRect().right <= viewport+3),
                  controlCount: buttons.length, chartWidth: chart && chart.getBoundingClientRect().width,
                  gridColumns: cell, inputs, alignmentGaps, switches, tags, uploaderHints, sharedAccounts,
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
                assert len(observed["switches"]) >= 4, observed
                assert {item["checked"] for item in observed["switches"]} == {True, False}, observed
                assert all(item.get("edgeRatio", 0) >= 3 and
                           item.get("thumbRatio", 0) >= 3 and
                           item.get("width", 0) >= 32 and item.get("height", 0) >= 16 and
                           item.get("left", -3) >= -2 and item.get("right", width+4) <= width+3
                           for item in observed["switches"]), observed
                assert observed["tags"] and all(item["label"] and item["hasRemove"] and
                    item["textRatio"] >= 4.5 and item["removeRatio"] >= 3 and
                    item["left"] >= -2 and item["right"] <= width+3
                    for item in observed["tags"]), observed
                assert len(observed["sharedAccounts"]) == 1 and all(item["label"] and
                    item["textRatio"] >= 4.5 and item["removeRatio"] >= 3 and
                    item["left"] >= -2 and item["right"] <= width+3
                    for item in observed["sharedAccounts"]), observed
                assert observed["uploaderHints"] and all(item["text"] and
                    item["ratio"] >= 4.5 for item in observed["uploaderHints"]), observed
                assert "E*TRADE PREVIEW ACCEPTED" not in driver.find_element(By.TAG_NAME, "body").text
                menu_selector = '[data-testid="stDataFrameColumnVisibilityMenu"]'
                last_menu_click = 0.0
                def open_column_menu(browser):
                    nonlocal last_menu_click
                    try:
                        menus = browser.find_elements(By.CSS_SELECTOR, menu_selector)
                        if menus:
                            return menus[0] if menus[0].is_displayed() else False
                        if time.monotonic() - last_menu_click < 1:
                            return False
                        button = browser.find_element(By.CSS_SELECTOR,
                            '.st-key-pop_lab [data-testid="stDataFrame"] button[aria-label="Show/hide columns"]')
                        browser.execute_script("arguments[0].scrollIntoView({block:'center'});", button)
                        last_menu_click = time.monotonic()
                        button.click()
                        return False
                    except (ElementClickInterceptedException, StaleElementReferenceException):
                        return False
                menu = WebDriverWait(driver, 20).until(open_column_menu,
                    "Native column menu did not open after centered toolbar clicks")
                strategy_label = menu.find_element(By.XPATH, './/label[normalize-space(.)="Strategy"]')
                ActionChains(driver).move_to_element(strategy_label).perform()
                menu_observed = driver.execute_script("""
                    const menu=arguments[0];
                    const channels=value=>(value.match(/[\\d.]+/g)||[]).map(Number);
                    const luminance=value=>{
                        const rgb=channels(value).slice(0,3).map(v=>{
                            v/=255;return v<=.04045?v/12.92:Math.pow((v+.055)/1.055,2.4);
                        });
                        return .2126*rgb[0]+.7152*rgb[1]+.0722*rgb[2];
                    };
                    const backdrop=el=>{
                        for(let node=el;node;node=node.parentElement){
                            const bg=getComputedStyle(node).backgroundColor, c=channels(bg);
                            if(c.length===3 || c[3]>0) return bg;
                        }
                        return 'rgb(0,0,0)';
                    };
                    const rows=[...menu.querySelectorAll('label')].map(label=>{
                        const foreground=getComputedStyle(label.lastElementChild).color;
                        const a=luminance(foreground),b=luminance(backdrop(label));
                        return {text:label.textContent.trim(),color:foreground,
                            ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
                    });
                    const bounds=menu.getBoundingClientRect();
                    return {rows,left:bounds.left,right:bounds.right};
                """, menu)
                assert menu_observed["rows"] and all(row["text"] and row["ratio"] >= 4.5
                    for row in menu_observed["rows"]), menu_observed
                assert menu_observed["left"] >= -2 and menu_observed["right"] <= width+3, menu_observed
                strategy_checkbox = strategy_label.find_element(By.CSS_SELECTOR, 'input[type="checkbox"]')
                selected = strategy_checkbox.is_selected()
                strategy_label.click()
                WebDriverWait(driver, 10).until(lambda _: strategy_checkbox.is_selected() != selected)
                strategy_label.click()
                WebDriverWait(driver, 10).until(lambda _: strategy_checkbox.is_selected() == selected)
                ActionChains(driver).send_keys(Keys.ESCAPE).perform()
                WebDriverWait(driver, 10).until(lambda browser: not browser.find_elements(
                    By.CSS_SELECTOR, '[data-testid="stDataFrameColumnVisibilityMenu"]'))
                switch_xpath = ("//div[contains(@class,'st-key-pop_lab')]"
                                "//label[.//input[@role='switch']]"
                                "[contains(.,'CASH-SETTLED ONLY')]")
                def cash_switch():
                    return driver.find_element(By.XPATH, switch_xpath).find_element(
                        By.CSS_SELECTOR, "input[role='switch']")
                cash_label = driver.find_element(By.XPATH, switch_xpath)
                initial = cash_switch().is_selected()
                track = cash_label.find_element(By.CSS_SELECTOR, ":scope > div:first-of-type")
                idle = track.value_of_css_property("outline-color")
                ActionChains(driver).move_to_element(cash_label).perform()
                hover = track.value_of_css_property("outline-color")
                assert hover != idle, {"idleOutline": idle, "hoverOutline": hover, "width": width}
                cash_label.click()
                WebDriverWait(driver, 20).until(lambda _: cash_switch().is_selected() != initial)
                cash_input = cash_switch()
                # Keyboard focus and Space must still work after the scoped CSS.
                ActionChains(driver).send_keys(Keys.TAB).perform()
                driver.execute_script("arguments[0].focus()", cash_input)
                focus = driver.execute_script("""
                    const input=arguments[0], track=input.closest('label').querySelector(':scope > div');
                    return {active:document.activeElement===input,
                            focusVisible:input.matches(':focus-visible'),
                            outline:getComputedStyle(track).outlineColor};
                """, cash_input)
                assert (focus["active"] and focus["focusVisible"] and
                        focus["outline"] == "rgb(0, 104, 255)"), focus
                ActionChains(driver).send_keys(Keys.SPACE).perform()
                WebDriverWait(driver, 20).until(lambda _: cash_switch().is_selected() == initial)
                ratio_xpath = ("//div[contains(@class,'st-key-pop_lab')]"
                               "//label[.//input[@role='switch']]"
                               "[contains(.,'REWARD:RISK FILTER')]")
                ratio_label = driver.find_element(By.XPATH, ratio_xpath)
                driver.execute_script("arguments[0].scrollIntoView({block:'center'})", ratio_label)
                assert not ratio_label.find_element(By.CSS_SELECTOR, 'input[role="switch"]').is_selected()
                disabled = WebDriverWait(driver, 20).until(lambda browser: browser.execute_script("""
                    const input=document.querySelector('.st-key-pop_lab input[aria-label="MIN REWARD:RISK"]');
                    if (!input || !input.disabled) return null;
                    const a=getComputedStyle(input);
                    const channels=value=>(value.match(/[\\d.]+/g)||[]).map(Number);
                    const luminance=value=>{
                        const rgb=channels(value).slice(0,3).map(v=>{
                            v/=255;return v<=.04045?v/12.92:Math.pow((v+.055)/1.055,2.4);
                        });
                        return .2126*rgb[0]+.7152*rgb[1]+.0722*rgb[2];
                    };
                    const ratio=(x,y)=>{const a=luminance(x),b=luminance(y);
                        return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);};
                    return {disabled:input.disabled,value:input.value,
                            textRatio:ratio(a.webkitTextFillColor||a.color,a.backgroundColor),opacity:a.opacity};
                """))
                assert (disabled["disabled"] and float(disabled["value"]) == 2
                        and disabled["textRatio"] >= 4.5 and float(disabled["opacity"]) >= .75), disabled
                ratio_label.click()
                WebDriverWait(driver, 20).until(lambda browser: not browser.find_element(
                    By.CSS_SELECTOR, 'input[aria-label="MIN REWARD:RISK"]').get_property('disabled'))
                assert float(driver.find_element(By.CSS_SELECTOR,
                    'input[aria-label="MIN REWARD:RISK"]').get_attribute('value')) == 2
                driver.find_element(By.XPATH, ratio_xpath).click()
                WebDriverWait(driver, 20).until(lambda browser: browser.find_element(
                    By.CSS_SELECTOR, 'input[aria-label="MIN REWARD:RISK"]').get_property('disabled'))
                if mobile:
                    remove = driver.find_element(By.CSS_SELECTOR,
                        '.st-key-pop_lab [data-testid="stMultiSelect"] [data-tag] button[aria-label^="Remove"]')
                    remove.click()
                    WebDriverWait(driver, 20).until(lambda _: not driver.find_elements(
                        By.CSS_SELECTOR, '.st-key-pop_lab [data-testid="stMultiSelect"] [data-tag]'))
                driver.find_element(By.XPATH, '//button[normalize-space()="RUNNING TOOLBAR TEST"]').click()
                WebDriverWait(driver, 5).until(lambda browser: browser.find_elements(
                    By.CSS_SELECTOR, '[data-testid="stStatusWidget"]'))
                toolbar = driver.execute_script("""
                    const status=document.querySelector('[data-testid="stStatusWidget"]');
                    const toolbar=document.querySelector('[data-testid="stToolbar"]');
                    const bounds=node=>{const r=node.getBoundingClientRect();
                        return {left:r.left,right:r.right,top:r.top,bottom:r.bottom};};
                    const overlap=(a,b)=>Math.max(0,Math.min(a.right,b.right)-Math.max(a.left,b.left)) *
                        Math.max(0,Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top));
                    const statusRect=bounds(status);
                    const buttons=[...document.querySelectorAll('[data-testid="stToolbar"] button')]
                        .filter(el=>el.getBoundingClientRect().width>0);
                    const stop=buttons.find(el=>/stop/i.test(el.getAttribute('aria-label')||
                        el.getAttribute('title')||el.textContent)) ||
                        [...status.querySelectorAll('button')].find(el=>/stop/i.test(el.textContent));
                    const others=buttons.filter(el=>el!==stop && !status.contains(el));
                    return {status:statusRect, outerBorder:parseFloat(getComputedStyle(status).borderTopWidth),
                        stop:stop&&bounds(stop), stopColor:stop&&getComputedStyle(stop).color,
                        maxNeighborOverlap:Math.max(0,...others.map(el=>overlap(statusRect,bounds(el)))),
                        toolbar:toolbar&&bounds(toolbar)};
                """)
                assert toolbar["outerBorder"] == 0, toolbar
                assert toolbar["stop"] and toolbar["stopColor"] != "rgb(0, 0, 0)", toolbar
                assert toolbar["maxNeighborOverlap"] <= 2, toolbar
                assert (toolbar["status"]["left"] >= -2 and
                        toolbar["status"]["right"] <= width + 3), toolbar
                print(f"P.O.P Lab {width}px browser contrast/layout/interaction PASS:",
                      {"alignmentGaps": observed["alignmentGaps"],
                       "switches": observed["switches"], "tags": observed["tags"],
                       "disabledSwitch": disabled,
                       "columnMenu": menu_observed,
                       "runningToolbar": toolbar,
                       "minimumInputContrast": min(x["ratio"] for x in observed["inputs"])})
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
