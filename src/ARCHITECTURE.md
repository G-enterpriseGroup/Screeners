# Raj's Terminal — Production Architecture

This file is the **first place to check before editing the terminal**.

The goal is simple: a change to one feature must not silently change another feature.

## Mandatory pre-edit gate

Before any coding or repository edit:

1. Read the root `AGENTS.md` completely.
2. Read this `src/ARCHITECTURE.md`.
3. Read the relevant feature history in `src/TERMINAL_CHANGELOG.md`.
4. Trace `streamlit_app.py -> feature route -> production owner file`.
5. Establish an explicit file whitelist for the task.
6. Do not edit files outside that whitelist unless a proven production dependency requires it.

`AGENTS.md` is the repository-wide change-isolation contract. These architecture rules refine it for Raj's Terminal. If two rules differ, follow the more restrictive scope-preservation rule.

## Golden rules

1. **Edit the feature owner file, not `terminal_core.py`, for feature UI changes.**
2. **Do not monkey-patch Streamlit globally at import time** (`st.button = ...`, `st.columns = ...`, `st.caption = ...`, etc.).
3. If a temporary Streamlit wrapper is absolutely required, install it only inside the feature render function and restore it in `finally`.
4. **Risk math and Risk UI are different ownership areas.** Never change sizing formulas when fixing appearance/search controls.
5. **GEX UI and GEX terminal-context plumbing are different ownership areas.**
6. Historical `*_v2.py`, `*_v4.py`, etc. files are not automatically production. Follow the production map below.
7. Before merging a feature change, run `python scripts/validate_architecture.py`.

## Standing UI rules

These are durable terminal preferences and should be checked on every UI change:

1. **Do not waste vertical space.** Controls/cards/components should reserve only the height required by their visible content.
2. **Remove redundant blank space** between navigation and active content, between controls, and inside cards.
3. **Keep feature fixes isolated.** A GEX request should not modify Risk Sizing, OAuth, Holdings, or navigation unless the production map explicitly identifies a shared dependency.
4. **Do not fix one feature by globally patching Streamlit.** Scope CSS and widget wrappers to the owning feature/component.
5. **Retest neighboring top-level tabs after any UI change** so a feature-specific improvement does not regress another tab.
6. For custom components, explicitly control iframe/component height when the visible UI is compact; do not rely on Streamlit's larger default frame height.
7. **Every editable text field must keep a clearly visible native blinking insertion caret.** Shared caret styling belongs in `src/theme.py`; do not fake the typing cursor with JavaScript or feature-specific pseudo-elements.
8. **All top-level terminal tabs use one shared page-header system owned by `streamlit_app.py`.** Holdings, Performance, Risk Sizing, Option Book, Bull Debit Spread, Muni Screeners, Rebalance Portfolio, Orders, and GEX must use the same full-width orange title bar, compact subtitle spacing, typography, and left alignment. Do not add competing one-off top-level headers inside feature files; internal feature section headers remain feature-owned.
9. **Session-scoped CSS must be emitted on every Streamlit render/session.** Do not use process-global "CSS already installed" flags for page/header styles; a later browser session may otherwise receive the markup without the stylesheet.

## Production feature map

| Feature | Production entry / owner | Supporting files | Do not edit for normal feature UI work |
|---|---|---|---|
| App routing / tab dispatch | `streamlit_app.py` | `src/tab_bar_v4.py` | `src/terminal_core.py` unless changing legacy shared core behavior |
| Native E*TRADE Bridge | `src/bridge_ui.py` | `src/bridge_tickets.py` ticket validation/risk/handoffs, `src/bridge_inbox.py` private MCP inbox client, `src/bridge_inbox_ui.py` import/review, `src/bridge_execution.py` one-time reviewed send, unchanged shared OAuth/client cache and E*TRADE transport | OAuth/session implementation, Risk/GEX/Holdings, shared theme |
| E*TRADE Risk Sizing production route | `src/risk_sizing_ui_v7.py` → `src/risk_sizing_ui_v10.py` | `src/risk_sizing_ui_v9.py`, `src/risk_sizing_ui_v2.py`, `src/ticker_autocomplete.py` | GEX, OAuth, Holdings, Schwab files |
| Vertical Options live order ticket | `src/vertical_options_ui.py` | `src/vertical_options.py`, `src/yfinance_options.py` public chain fallback, read-only option-chain normalization from `src/option_book.py`, existing `src/etrade_client.py` Preview/Place transport | Risk Sizing, Option Book UI, OAuth, GEX, Holdings |
| R.I.C. reverse iron condor scanner and order ticket | `src/reverse_iron_condor_ui.py` | `src/reverse_iron_condor.py`, `src/reverse_iron_condor_store.py`, private `ric_spread_scroller_v1` / `ric_pricing_preference_v1` components, unchanged quote bridge and existing market-data/E*TRADE transports | Original Vertical Options/Verti Phone owners, OAuth, Risk Sizing, shared theme |
| Earnings Calendars visual builder and order ticket | `src/earnings_calendar_ui.py` | `src/earnings_calendar.py` calendar validation/scenarios, `src/earnings_calendar_sources.py` read-only Sheets history/earnings, unchanged option-chain normalization, public fallback and E*TRADE transport | P.O.P Lab, Vertical Options, R.I.C., Risk, OAuth, GEX, shared theme |
| P.O.P Lab probability scanner and broker preview | `src/pop_lab_ui.py` | `src/pop_lab_filters.py` versioned optional-filter policy, `src/pop_lab_math.py` probability/payoff, `src/pop_lab_data.py` incremental chain validation, `src/pop_lab_scan.py` resumable enumeration/filtering, `src/pop_lab_jobs.py` temporary SQLite scan checkpoints/results, `src/pop_lab_universe.py` and `src/data/pop_lab_sp500.json` dated stock/ETF lists, existing browser state component under a separate namespace, read-only `src/option_book.py` preview payload, existing E*TRADE market and preview transport | Vertical Options, R.I.C., OAuth, GEX, shared theme and other tabs |
| P.O.P Lab durable background scans, source backlog and saved runs | `src/pop_lab_background_ui.py` → `src/pop_lab_background.py` | `scripts/run_pop_lab_scan.py` market-only worker, `.github/workflows/pop-lab-scan.yml`, existing Pop jobs/data/scan/math/universe owners, `src/POP_LAB_SETUP.md` dedicated configuration | OAuth UI, order submission, other feature credentials/storage, shared theme |
| P.O.P Lab observed earnings/IV research and encrypted history cache | `src/pop_lab_earnings_ui.py` | `src/pop_lab_earnings.py` Cboe/AlphaQuery/Yahoo observations/imports/event studies/scenario replay, `src/pop_lab_earnings_archive.py` bounded public EOD quotes, `src/pop_lab_earnings_backtest.py` pure entry/exit simulations, `src/pop_lab_optionomics.py` separate archived IV pairs, `src/pop_lab_background.py` dedicated encrypted documents | Original Earnings Calendars owners, broker orders, OAuth, GEX, shared theme |
| Verti Phone independent mobile verticals | `src/verti_phone_ui.py` | `src/components/vp_spread_scroller_v1/index.html`, `src/components/vp_pricing_preference_v1/index.html`, unchanged canonical `src/vertical_options.py` math, `src/vertical_options_store.py` result storage, public fallback and E*TRADE transport | Original Vertical Options UI/components/state, Risk Sizing, OAuth, shared theme |
| Protective Puts read-only analytics | `src/protective_puts_ui.py` | `src/protective_puts_portfolio_ui.py` portfolio proxy-put mode, `src/protective_puts.py` analytics/math, `src/protective_puts_sources.py` public fallback, read-only chain normalization from `src/option_book.py`, existing `src/etrade_client.py` quote/chain transport | Risk Sizing, Vertical Options ordering, OAuth, GEX, Holdings |
| Schwab Risk Sizing shell / future broker route | `src/schwab_risk_sizing_ui.py` | `src/risk_sizing.py` formulas after Schwab API/holdings adapter is available | E*TRADE Risk Sizing, GEX, OAuth, Holdings files |
| Risk sizing formulas only | `src/risk_sizing.py` | `src/trade_math.py` | UI files unless the UI needs to display a new result |
| GEX terminal wrapper/context | `src/gex_workspace_v2.py` | `src/gex_ui_v3.py`, `src/yfinance_options.py` public chain fallback when E*TRADE is not live | Risk/OAuth/Holdings files |
| Historical HEATMAPS | `streamlit_app.py` → `src/heatmaps_ui.py` | Existing `src/components/risk_book_state_v1/` browser-only state transport; yfinance historical adjusted-close data | GEX, Risk, OAuth, navigation appearance, shared theme |
| GEX UI / subtabs / tables | `src/gex_ui_v3.py` | `src/gex_ui.py` for E*TRADE GEX formulas/IV calculations; `src/gex_cboe.py` for isolated CBOE delayed-source GEX calculations; `src/gex_realized_vol.py` for GEX-only historical-volatility data/math | `streamlit_app.py` for ordinary GEX layout changes |
| Option Book options ticket | `src/option_book_ui.py` | `src/option_book.py`, `src/yfinance_options.py` public chain fallback, `src/etrade_client.py` preview transport, `src/ticker_autocomplete.py` | Risk/GEX/Holdings/OAuth UI/legacy Orders simulator |
| E*TRADE OAuth connection UI | `src/etrade_connection_ui_v2.py` | `src/etrade_client.py`, `src/session_persistence.py` | Risk/GEX files |
| E*TRADE optional encrypted authorization recovery | `src/session_persistence.py` → `src/session_resume_store.py` | Dedicated `src/pop_lab_background.py` configuration/storage, unchanged E*TRADE OAuth signer and existing after-unlock/save/disconnect hooks in `streamlit_app.py` | OAuth UI, terminal access/Touch ID, account/order state and other feature secrets |
| Terminal access / Touch ID lock | `src/lock_screen_v2.py` | `src/passkey_auth.py`, `src/components/lock_keypad_v2/` | Broker/Risk/GEX logic |
| Commit-triggered fresh-process reboot | `src/reboot_guard.py` | `streamlit_app.py` invokes the guard before app routing | Feature renderers |
| Holdings presentation | `src/holdings_snapshot_mode.py` | `src/stockanalysis_portfolio_v5.py` | Risk/GEX/OAuth files |
| E*TRADE Performance | `src/performance_ui.py` | `src/etrade_client.py` read-only transaction/portfolio/balance transport | Risk/GEX/OAuth/order files |
| Fixed Income | `src/fixed_income_ui.py` | `src/fixed_income.py` analytics; unchanged `src/etrade_client.py` transport and read-only Acquisition history cache | OAuth, Acquisition writes/FIFO, Performance, Risk/GEX/Holdings, shared theme |
| Networth | `src/networth_ui.py` | `src/networth.py` Plaid/balance-sheet service, `src/networth_store.py` encrypted private storage, `src/networth_email.py` balance-sheet emails, `scripts/sync_networth.py` scheduled worker, `src/components/networth_buckets_v1/index.html` account classification buckets | E*TRADE, Risk/GEX/Holdings, terminal authentication/session files, shared theme |
| Acquisition (shares FIFO/Pine + vertical history) | `src/acquisition_ui.py` | `src/components/acquisition_vertical_blotter_v1/index.html` header-filtered vertical table; existing `src/etrade_client.py` transactions/portfolio and Performance read-only normalization | Risk Sizing, Performance UI, OAuth, shared broker transport, GEX |
| Top navigation | `src/tab_bar_v4.py` | `src/components/terminal_tabs_v3/` | Feature content renderers |
| Strategies moving-average watchlists with column filters/sorting | `streamlit_app.py` → `src/strategies_ui.py` | `src/watchlist_sources.py` read-only GEX/holdings extraction; `src/pop_lab_universe.py` dated categories; `src/components/strategy_ma_grid_v1/index.html` header filtering/sorting; unchanged E*TRADE reads and yfinance daily history | Existing option scanners, broker transport and GEX state writes |
| Rebalance Portfolio | `src/rebalance_portfolio_ui.py` | `src/risk_sizing_ui.py`, `src/risk_sizing_ui_v2.py`, `src/risk_sizing.py` for shared read-only Risk book normalization/classification/intent memory | `streamlit_app.py`, Risk live-order workflow, OAuth/session UI, Holdings/GEX/Performance |
| Bull debit spread UI | `src/bull_debit_ui.py` | `src/bull_debit_spread.py`, `src/yfinance_options.py` public chain fallback | Risk/GEX files |
| Municipal tools | functions loaded from `src/terminal_core.py` + `src/muni_data.py` / `src/treasury_data.py` | muni/treasury data modules | Risk/GEX/OAuth files |
| Theme / shared appearance | `src/theme.py`, `src/layout_guardrails.py` | shared CSS helpers | Change only when the requested change is truly global |

## Native Bridge edit map

Production path: `streamlit_app.py` → `src/bridge_ui.py` → `src/bridge_tickets.py`, with the existing live E*TRADE client, shared connection strip and expiration timer. BRIDGE is pinned first in both new and saved navigation layouts. `_terminal_requested_tab` routes scanner handoffs through revision-bound navigation rather than an external page.

- Bridge owns exact stock / one-to-four option ticket editing, plain-text or JSON paste, session drafts, account selection, theoretical expiration risk, current broker previews and paginated order reads. Its new account selector defaults to available suffix `5474` and preserves explicit empty selections.
- Scanner owners stage exact tickets through `render_send_to_bridge`; handing off a ticket performs no broker call. Research provenance survives editing and draft reload, and blocks broker preview. Manual/scanner tickets remain preview-only. Imported ChatGPT MCP tickets can submit only through the separate owner-confirmed, exact-preview flow in `src/bridge_execution.py`. Existing scanners retain their separately reviewed live-order flows.
- Broker reviews bind exact contracts, quantities, limit, duration, accounts and connection identity and expire after two minutes. Broker errors or partial account acceptance clear the combined review. Aggregate fees/value remain unavailable when the broker supplies only per-instrument values. Risk is theoretical, assumes standard 100-share options, excludes fees/assignment/interim margin, and leaves calendar/closing-basis limits unknown.
- Session drafts belong only to the current terminal session. The dedicated `[bridge_inbox]` configuration connects the existing owner-private ETrade Bridge Site to this Terminal. ChatGPT queues immutable tickets; a 15-second Bridge fragment publishes a credential-free connection/account heartbeat and polls the encrypted inbox. Opaque draft links route only after terminal unlock. The primary UI shows incoming trade cards. An explicit REVIEW TRADE click claims/imports the exact draft, binds one verified account and requests one broker preview; receiving/polling never previews or submits. The selected review is read-only, with exact legs/limit/duration/account, broker fees/warnings and a fresh owner approval. Manual editing/account controls are not rendered while that review is active; manual tickets, orders and session drafts stay under collapsed OTHER TOOLS. Close clears the selected context, preview and queued preview event. The Site never receives Terminal broker credentials, and its legacy saved drafts remain separate.
- A live send requires the exact imported ticket, account, connection and original preview payload, a successful broker preview under two minutes old, an explicit confirmation and an atomic inbox reservation. Consume local send state before attempting the reservation. Never retry a SUBMITTING/UNKNOWN ticket or an uncertain broker call; report submission separately from execution and reconcile in pending/open orders. Polling/import/preview never submit, change or cancel orders. The existing Terminal OAuth and expiration timer are unchanged.
- Shared shell edits register only the route/header, navigation order/migration and programmatic handoff. Preserve existing OAuth/session semantics and shared appearance.

## Risk Sizing edit map

E*TRADE Risk Sizing has several historical versions. The current production import path is:

`streamlit_app.py` → `src/risk_sizing_ui_v7.py` → `src/risk_sizing_ui_v10.py` → v9/v2 helpers

The visible top-tab label is **E*TRADE RISK SIZING**, while the stable internal route key remains `RISK SIZING` so saved tab order/state is preserved. Schwab is a separate route: `streamlit_app.py` → `src/schwab_risk_sizing_ui.py`.

Use this decision tree:

- Change **Risk Part 2 ticker entry, separate Company / ETF display, auto quote, quote fail-safe behavior, or the reviewed live stock entry/protective-stop workflow** → `src/risk_sizing_ui_v10.py`.
- Change **authenticated Risk live-order Preview/Place/List/Cancel transport** → `src/etrade_client.py`. Option Book may reuse Preview transport but must remain unable to call live Place Order or Cancel Order.
- Change **Risk automatic fill monitoring, persistent protection-watch log, ready-to-send handoff, or browser restoration of an armed entry** → `src/risk_sizing_ui_v10.py`. The read-only watcher is invoked from the existing hidden `terminal_background_hooks` container in `streamlit_app.py` so it can keep checking while another top-level tab is active.
- **Critical broker constraint:** the background watcher may call E*TRADE `List Orders` only. It must never preview, place, change, or cancel an order. E*TRADE's developer terms prohibit Algorithmic / Automated Order Generation without a discrete, contemporaneous affirmative instruction for the specific order. A confirmed full fill may change the local state to `READY_TO_SEND`, but the protective stop still requires a live user click that rechecks the fill, previews the exact stop, and places it.
- Change **shared ticker/company directory data or Option Book autocomplete behavior** → `src/ticker_autocomplete.py`; E*TRADE Risk Sizing no longer uses the combined `SYMBOL — COMPANY NAME` selector.
- Change **compact card styling / Part 2 presentation inherited from v9** → `src/risk_sizing_ui_v9.py`.
- Change **existing Part 1 / Part 2 base widget sequence** → `src/risk_sizing_ui_v2.py`, only if a wrapper cannot safely solve it.
- Change **risk formulas** → `src/risk_sizing.py`.
- Change **Schwab Risk Sizing setup/readiness UI or future Schwab data binding** → `src/schwab_risk_sizing_ui.py` and future Schwab-specific API modules only.
- Keep Schwab holdings/session state separate from E*TRADE holdings/session state; never point the Schwab tab at E*TRADE data as a temporary shortcut.
- Do **not** edit GEX/OAuth/navigation to fix Risk Sizing content. Navigation may be edited only for the top-tab label/order itself.

## Shared option-chain fallback

Production options-market rule:

- **E*TRADE is primary whenever the connector is live.**
- When E*TRADE is not live, Bull Debit Spread, Vertical Options, Option Book, and GEX use `src/yfinance_options.py` for public quote/expiration/option-chain data.
- The adapter normalizes yfinance into the existing E*TRADE-style payload contract so feature math/parsers do not fork by source. For GEX, yfinance IV is retained and Black-Scholes gamma/vega are calculated in the adapter because public yfinance chains do not provide E*TRADE OptionGreeks.
- Public fallback is **market-data only**. It must never enable E*TRADE preview/place/change/cancel actions; Vertical Options and Option Book keep broker actions disabled until the live connector returns.
- Protective Puts already uses yfinance first when E*TRADE is not live and retains its isolated Yahoo HTML fallback if yfinance itself fails.

## Vertical Options edit map

Production path:

`streamlit_app.py` → `src/vertical_options_ui.py` → `src/vertical_options.py` + existing `src/etrade_client.py` broker transport

- Change **ticker/type/expiration/strike/quantity/limit/account controls, compact layout, quote presentation, multi-account review/send interaction** → `src/vertical_options_ui.py`.
- Change **canonical call/put debit-vertical validation or E*TRADE spread Preview/Place payload construction** → `src/vertical_options.py`.
- Vertical Options is exactly two legs, same expiration/type/quantity: CALL debit = BUY lower strike + SELL higher strike; PUT debit = BUY higher strike + SELL lower strike.
- Multi-account placement must use the same reviewed fingerprint for every selected account. Every account must preview successfully before the live SEND control is enabled.
- The live order action must remain a discrete, contemporaneous user click. Do not add background or automatic option-order submission.
- Preserve fragment-scoped reruns for ticket edits; do not globally patch Streamlit or edit Risk Sizing to achieve live updates.
- The spread grid owns visible live-quote scheduling in `src/components/vo_spread_scroller_v1/index.html`. Its persistent visibility observer consumes the latest delivered entry so coalesced hidden/visible transitions cannot leave a stale state or active hidden timer.
- Reuse existing E*TRADE OAuth/session and `ETradeClient.preview_order/place_order` transport without changing OAuth UI.
- Do not modify Option Book behavior; its existing UI remains disabled/preview-only unless separately requested.

## Earnings Calendars edit map

Production path: `streamlit_app.py` → `src/earnings_calendar_ui.py` → `src/earnings_calendar.py` and `src/earnings_calendar_sources.py`, with unchanged E*TRADE market-data and order transport.

- Keep the upcoming-earnings view, ticker/strategy lookup, complete available Sheets history, timeline, leg builder, Greek display and independent-expiration IV scenarios inside these feature owners. Preserve source timestamps, malformed/unknown data and actual coverage; historical win rates and theoretical curves are not forecasts.
- The pre-earnings calendar plan closes before the earnings announcement. Both expirations must fall after the earnings date when announcement timing is unknown, and each matched short/long pair uses the same type/strike with the long expiring later. Unknown event timing must require review rather than imply a safe hold.
- Live orders require fresh exact-contract broker quotes, a successful preview for every selected account, a matching current review fingerprint, separate confirmation and an explicit live Send click. Discovery, history refresh, scenarios and exports never submit orders. Public fallback data never enables broker submission. Keep account selection and review state feature-local; default to available suffix `5474` and preserve an explicit empty selection.
- Shared shell changes only register the tab key, standard header, dispatch and missing-only saved-order migrations. Do not edit shared styling, authentication/OAuth, broker transport or other option workspaces to implement this tab.

## P.O.P Lab edit map

Production path: `streamlit_app.py` → `src/pop_lab_ui.py` → `src/pop_lab_jobs.py` → `src/pop_lab_data.py::fetch_spot_batch/prepare_symbol/load_expiration` and `src/pop_lab_scan.py::scan_page` → `src/pop_lab_math.py`. Watchlist data follows `src/pop_lab_ui.py` → `src/pop_lab_universe.py` → `src/data/pop_lab_sp500.json`. The shared shell registers the top-level route and title. P.O.P Lab owns its settings, market-data validation, mathematical models and display; its preferences use the existing browser-state component with a separate namespace.

- New scanner submissions always use full Deep coverage over every selected ticker, eligible returned date and supported combination. There is no new Quick/Ranked selection or final strike/combination cutoff. Previously signed limited-mode requests/results retain their original criteria and explicit coverage labels; compatibility engines remain available only for those records. The UI advances fair resumable pages each second; per-page read/model quanta keep controls responsive and do not end a scan or discard its remaining cursor. Browser-session reads remain sequential. The hosted worker overlaps bounded market reads under one aggregate pace and the same data/authentication guards.
- Deep prioritizes near-spot and varied-width combinations while keeping every remaining structural slot queued exactly once. Identical immutable source/settings/model-time plans may be reused from a four-entry process cache; eviction rebuilds preparation without dropping work. Per-contract eligibility checks run before combination construction; the combination prefilter reuses that proof and retains the same assignment, structure, exact payoff/risk and reward:risk checks. There is no POP or strike-distance approximation. Completion describes the selected supported source/strategy scope; failed reads remain visible gaps. Probability/payoff math and qualification remain unchanged.
- Natural-price Deep condor scans may aggregate only ranges proved to fail the existing premium-sign or minimum reward:risk prefilter. Linear quote metadata and outward-rounded bounds preserve original floating-point tolerance; uncertain or unsupported inputs execute the original calculation. Batching is limited to the sole active family after its priority prefix, retaining every structural slot, page boundary, cursor order and exact rejection count. Accepted-trade analysis and qualification are unchanged.
- `src/pop_lab_jobs.py` stores compressed quote snapshots, fixed model valuation times, per-expiration cursors, counters and results in a private temporary SQLite database. Each checkpoint commits cursor progress with result inserts; unique strategy identities prevent duplicates on resume. Encoding reuses only deeply immutable exact quote/date/datetime subtrees within a single storage quantum, with strong-reference identity guards, while retaining byte-identical tagged JSON and the original generic codec behavior. Switching Quick to Deep with unchanged criteria resumes its saved cursors, preserves existing models/counters, and loads deferred chains without rereading the captured underlying or expiration list; source-freshness guards still apply. Depth is scheduling policy and is excluded from the scanner/model fingerprint. Pause performs no market reads. Criteria changes can recompute already captured sources when ticker/DTE/closing-mode scope is unchanged, while generation guards reject replaced jobs. All qualifying results remain on disk. Fresh qualified result payloads may use a lossless result-only zlib dictionary bound to the persisted result-origin identity and frozen source unit; the original tagged JSON bytes are recovered exactly for queries and exports, and legacy zlib rows remain readable alongside new rows. Dictionary creation and first results share the existing transaction; unchanged-result Quick-to-Deep resumes retain their original dictionaries, while resets/comparisons clear them. This does not rewrite existing result payloads or shrink an existing checkpoint automatically. A transactional singleton summary tracks exact result counts, maxima and tied-peak occurrence counts through insert/delete/update triggers. Clean summaries read that row; missing, malformed, missing-trigger or dirty states use the original aggregate, without writing during passive history reads. Active work initializes/repairs legacy summaries under a SQLite transaction; whole-table resets remove/reinstall the row triggers to retain the fast reset. The covering index remains available for exact fallback and legacy initialization. The shortlist query ranks all stored qualifiers within each ticker/strategy/expiration group by score and stable identity, selecting one representative per group before pagination; it must not group only an already limited page. Full-result queries remain available in pages of at most 100; only the disclosed near-match sample is limited to 100. Ticker/strategy view filters and shortlist/full-result selection change presentation only, without restarting work or changing qualification. The SQLite file alone is process/server temporary; the separately configured Actions wrapper publishes encrypted durable copies.
- Keep progress polling separate from the result snapshot a user is inspecting. Ordinary scan visits/reruns do not restore large remote SQLite snapshots; UPDATE RESULTS explicitly loads a verified checkpoint under a spinner. Saved-run history remains an explicit load request. The compact match table exposes ticker, strategy, expiry, exact buy/sell strikes, modeled POP, expiration risk, reward:risk and source status. A row selects the immutable contract identity; rankings and pages must not silently replace that trade. Defer detailed quote tables, payoff/stress charts, numerical checks and actions until the user opens trade details, and keep repeated source diagnostics inside the collapsed coverage panel. Retain NOT LIVE and assignment-research labels in both compact and detailed views.
- `src/pop_lab_universe.py` loads a dated local snapshot once per process, without fetching index membership on reruns. The 2026-12-14 State Street SPY common-share snapshot contains 503 share-class symbols representing 500 issuer CIKs and was cross-checked against the constituent table; cash and the contingent-value right are excluded. Original `BRK.B`/`BF.B` symbols remain in the snapshot, while watchlists use the existing `BRK-B`/`BF-B` convention. The 47 unleveraged ETF candidates cover broad markets, sectors, industries, bonds and commodities; the combined list contains 550 symbols. Inclusion establishes neither current option availability nor liquidity, and the dated list is not a live membership feed.
- Dynamic upcoming-30-day earnings and top-15-market-cap stock scopes use validated, exact-symbol batched underlying quotes for the dated S&P stock inventory. Unknown dates/caps remain excluded with coverage gaps; announcement timing/confirmation is unknown. Market-cap ranking deduplicates share classes by issuer. These discovery reads do not establish option liquidity or a verified earnings announcement time.
- `src/pop_lab_background_ui.py` owns run location, durable controls, saved-run pagination and source/log downloads. `src/pop_lab_background.py` owns dedicated Fernet configuration, owner-bound indices, CAS manifests, immutable encrypted checkpoints/logs/raw bundles and generation/lease fencing. `scripts/run_pop_lab_scan.py` runs market-only reads and exact model workers without a total application time deadline; it exposes no order operations. Before the hosted six-hour runner limit, the CLI publishes its verified checkpoint and automatically queues the next fenced generation of the same logical scan. Cancellation is checked atomically before automatic continuation. Authentication, rate-limit, publication and data failures remain explicit stops, never automatic retries of invalid authorization. Cancel is cooperative and finalization attempts to flush captured source receipts and the last checkpoint. Saved results use recorded prices/model times/criteria, remain non-live, and cannot broker-preview. The owner index retains all run IDs; `list_history(limit, offset)` pages manifests without pruning history.
- The production CLI overlaps one immutable checkpoint publication with model work using a single standard-library publisher thread. Capture locks the job only for a consistent SQLite backup, pins matching counters and job/scope/generation/lease identity, then releases the scanner. The publisher uses a separate HTTP session and caches; a shared request gate serializes GitHub HTTP while calculations continue. Finalization joins the pending publication and saves current full work; failures retain the last verified pointer. Generation-bound working counts update independently every 30 seconds and are explicitly distinct from saved checkpoint/table counts.
- Final Actions result export uses one indexed SQLite cursor ordered by score and identity, streaming every qualifying row into `results.jsonl.gz` in exact score/identity order with original log redaction and no repeated OFFSET queries. Legacy JSON payloads stream directly; numeric records reconstruct the original tagged JSON and immutable quote/leg metadata without repeating model calculations. The active workflow uploads the compressed artifact. The shared Streamlit transport configuration sets `global.minCachedMessageSize` above the maximum message size to avoid stale cached ForwardMsg references during overlapping timed fragment reruns; this is a proven framework dependency and changes no theme, authentication or security setting.
- Recorded closing comparisons use an explicit separate request kind and a new owner-bound job/signature. `src/pop_lab_jobs.py::replay_recorded_job` copies the verified source database to a new private path, resets result/cursor work for the comparison criteria, preserves captured quotes and fixed valuation times, and freezes missing sources as visible gaps. Store/worker ownership and version checks pin the original immutable checkpoint. The recorded worker has no market client or copied credentials and cannot fetch missing quotes; expired E*TRADE authorization does not prevent analysis of authorized saved data. The original market job/results/raw receipts stay unchanged. The owning dashboard labels recorded comparisons NOT LIVE, reports frozen-source coverage, and opens the original source run for its logs and raw responses. Re-enumeration remains necessary because the previous criteria may have pruned combinations before modeling.
- SQLite checkpoint storage uses a small authenticated parent descriptor and ordered, independently compressed chunks of at most 4 MiB raw data. Fresh jobs bundle two such blocks per verified encrypted document while preserving each block and whole-file hashes; prior four-block bundles remain readable. A successfully validated four-MiB independent-block restore retains that transport only for the same job/scope, avoiding a full representation rewrite and reusing verified blocks. Only an exact unknown-denied PUT rule-service-timeout diagnostic switches a new bundle publisher to the existing independent-block format; other permission, rate and policy errors still stop, and repository rules remain enabled. Existing independent 1 MiB/4 MiB descriptors remain readable with their original block size/count checks. Large restores resolve exact immutable paths from one complete Git tree response, then read ciphertext blobs directly by verified Git object identity; absent/truncated metadata falls back to Contents, while commit-pinned write readbacks keep the original path. Fernet path binding and all content hashes still validate each object. Verified hash/pointer caches retain the current complete snapshot instead of clearing at 2,048 objects. Restore/publication build operation-local replacements and install them only after successful validation; failed higher-level restoration/publication restores prior cache references. Metadata is bounded by the current and in-flight snapshots rather than an arbitrary working-set cutoff, preventing sequential cache thrashing above eight GiB of four-MiB blocks. Content-addressed encrypted chunks are verified before the parent/log/manifest is published, and verified unchanged chunks can be reused. Restoration validates chunk paths, sizes, hashes, order and the whole-file identity. Chunked snapshots have no fixed aggregate scan-size ceiling; backup and restore first check actual available temporary disk space with a 64 MiB reserve. The original base64/zlib checkpoint form remains readable under its existing 512 MiB decompression guard. This bounds individual uploads without raising the per-document budget or changing model/source data.
- `src/pop_lab_data.py` maps only the explicit `BRK-B`/`BRK.B` and `BF-B`/`BF.B` request/response aliases in its owned data paths, retaining canonical watchlist identities and original roots/OSI. It never strips punctuation generally or treats an unknown option root as a verified class share. Dynamic-universe and preview-spot reads outside that adapter have their own ownership paths; do not assume the adapter rewrites those requests.
- The raw source backlog retains original quote/expiration/chain responses with request arguments, provider/API version, completion times, per-read receipts and canonical SHA256 identities. Schema-2 bundles aggregate compressed, independently hashed response chunks; the reader retains schema-1 compatibility and verifies exact paths, provider/schema, owner/job/generation, hashes and decompression budgets. Responses are bounded at 16 MiB JSON, chunks at 1 MiB compressed, and the private pending compressed spool at 64 MiB; refused/oversize/unpublished data creates explicit gaps. Older generations remain available. The exact-ticker ZIP is an audit download, never an automatic source for fresh pricing or qualification. No account/OAuth/header/consumer-secret material belongs in source payloads.
- Actions enables optional bulk checkpoint reads and page checkpoint writes only in `scripts/run_pop_lab_scan.py`. Bulk restoration pins a complete Git tree and shallow commit, fetches bounded batches of only selected encrypted blob IDs without checkout, and retains Git identity, Fernet/path, block/full-file and SQLite checks. Unsupported Git, incomplete metadata or insufficient disk selects the existing reader before transfer; provider denials and transfer failures never select an alternate transport. Child Git credentials/configuration/home are isolated from the host. Default frontend transport and nonbatched commit-pinned write readbacks remain unchanged.
- The CLI batches only immutable page/index ciphertext with GitHub's native `createCommitOnBranch` and expected-head CAS. Bounded requests retain all objects; limits apply to each request, never total scan coverage. Pinned commit/path/blob identities, signed ancestry and authenticated Git readback verify each batch before indexes and parent/log/manifest promotion. Individual production requests are bounded at 20 MiB. Confirmed stale-head conflicts rebase immutable additions; transient service failures permit bounded same-writer recovery only after fresh authenticated HEAD reads. Applied-but-lost mutations additionally require a bounded verified signed linear ancestry proof back to the attempted parent and exact original-object readback pinned to that commit. Permission, rate, payload-policy, mixed, unknown and TLS failures remain stops; there is no alternate writer. Mutable manifests retain existing owner/generation/lease checks and Contents CAS. Fixed-label phase and batch timings expose capture, fingerprint, packing and provider delays without document contents or credentials.
- Page checkpoints retain one verified full legacy base plus a flat authoritative latest-page map, with bounded encrypted data/index packs and no patch-manifest chain. Consistent captures compare fixed 4 KiB page hashes to avoid republishing whole 4 MiB blocks after scattered B-tree updates. Restoration validates the complete original base, applies each selected page pack once through a temporary SQLite map, and verifies final file SHA, integrity, criteria and ownership. Compact same-job/scope/signature cache state is copied for the publisher and replaced only after successful parent publication; failed saves preserve previous state and pointers. This changes storage granularity, never results, cursors, source/model clocks, coverage or filters. All legacy checkpoint readers remain supported.
- `src/pop_lab_earnings_ui.py` owns observed-history loading/imports, source selectors, compact history/backtest tables and encrypted content-addressed snapshots. The daily IV matrix retains every reported earnings date in a rolling three-year Eastern-date window, including fully missing IV rows; averages/medians use the same displayed cohort, never older hidden observations. `src/pop_lab_earnings.py` loads official Cboe 30-day volatility-index closes only for exact verified mappings AAPL/VXAPL, AMZN/VXAZN, GOOG/VXGOG, GS/VXGS and IBM/VXIBM; do not substitute another underlying or alias GOOGL. AlphaQuery's at-most64-row 30-day IV mean remains a separate limited source for other symbols. Independent Yahoo earnings HTML preserves explicit Eastern provider timestamps and reported-EPS evidence; it is not dependent on AlphaQuery. Daily Yahoo OHLC is split-adjusted, while total-return adjusted close is not used. Correctly labeled refreshes retire only the legacy mislabeled Yahoo/raw group. Every source, definition, observation date, partial failure and sample count stays explicit; imports require units/provenance and older observations remain retained.
- `src/pop_lab_earnings_archive.py` uses only the canonical anonymous free OnclickMedia options API and its returned availability/strike limits (currently six months and sixteen near-money strikes per expiry), without keys, cookies, paid-scope workarounds or speculative calendar/strike sweeps. Load only finite declared event windows, reuse identical requests, enforce forty-date and aggregate-byte budgets, and retain original safe request/body/time/SHA receipts. Validate provider ticker/date/OSI/type/strike/expiry, positive uncrossed quotes and explicit premium units. A same-day split-adjusted underlying close is nominal only when split history was checked and no later split exists; otherwise exclude selection rather than mix adjusted stock units and historical strikes. Select an entry expiry strictly after its planned exit using only entry inventory. Derived daily ATM call/put mean near30days is its own definition; it is not Cboe's index or AlphaQuery's mean. Missing or paywall-limited observations stay unavailable.
- `src/pop_lab_earnings_backtest.py` independently plans fixed calendar-day stock windows and historical option quote simulations. Current saved candidates and their remaining DTE are not inputs. Declare strategy/window/DTE before testing; choose expiry/strikes from entry quotes only and hold exact provider contract IDs/terms at exit. Natural execution buys at ask/sells at bid at entry and reverses at exit; fees/slippage apply on both sides. Missing exact exits, split windows, inconsistent snapshots or unknown units remain explicit exclusions. Canonical free quotes have no verified deliverables, so default results are per premium unit with explicit per-unit costs; never invent a100-share multiplier or actual contract-dollar P/L. Verified-standard100 mode is separate and must not pool unit bases. These are quote-based simulations, not executed fills, forecasts or a compounded portfolio backtest. Backtest controls perform no network reads until Run; view changes use saved results and source/settings fingerprints. Partial source failures retain recorded chains/receipts, visibly marked stale, and encrypted history keeps older snapshots.
- `src/pop_lab_optionomics.py` independently parses provider-reported fixed-strike call/put IV means near a14-day expiry before/after reaction sessions. Those pairs do not supply daily IV or announcement dates, exact quote clocks or original vendor, and cannot fill29/7/1 daily cells. Legacy saved-trade scenario replay still selects one IV definition and labels its flat-IV European approximation; it is not historical option fills/P&L. Original Earnings Calendars, broker/session owners and the scanner are separate.
- Reuse unchanged `src/vertical_options.py::validate_vertical` for debit-leg validation, the existing broker's option-chain/quote endpoints and `src/option_book.py` preview-only payload helper. Closing snapshots and American-short expiration-only research retain persistent research markers through checkpoints and result loading, original broker times, explicit NOT LIVE/research labels and blocked broker preview. Live-only validation remains strict. Never place an order, treat a public fallback as authenticated broker data, or modify other option scanners.

## R.I.C. edit map

Production path: `streamlit_app.py` → `src/reverse_iron_condor_ui.py` → `src/reverse_iron_condor.py` + `src/reverse_iron_condor_store.py` + existing market-data and E*TRADE transports.

- R.I.C. is an independently owned copy of the desktop Vertical Options workflow. Keep widget, result, selection, account, browser-preference and order-review identities separate from both vertical tabs.
- Every candidate contains one same-expiry bear put debit spread below spot and bull call debit spread above spot: short put < long put < spot < long call < short call. The total four-leg debit funds both wings. Both directional profits, using their own width minus the total cost, must satisfy at least 1:2 risk:reward; use the narrower wing for the conservative displayed reward. Both breakevens include the total debit and any configured fee estimate.
- Preserve complete qualifying result retention, column filters, year views, full exports, exact four-contract OptionStrat/TradingView links, public-price labeling and discrete fresh exact-leg requote → all-account preview → confirmation → explicit live Send. A scan, selection, refresh, chart link or export must never submit an order.
- Account preferences stay R.I.C.-local, default to suffix `5474` when available and retain explicit empty selections. Never restore trading approvals from scan recovery. Styling belongs only to the R.I.C. owner and its private components.
- Performance is temporarily hidden through `DISABLED_TAB_ROUTES`; preserve its renderer, header and implementation for later reactivation.

## Verti Phone edit map

Production path:

`streamlit_app.py` → `src/verti_phone_ui.py` → unchanged `src/vertical_options.py` + `src/vertical_options_store.py` + existing E*TRADE/public market-data transports.

- VERTI PHONE is an independently owned copy of the complete Vertical Options workflow, with responsive presentation for iPhone 16 Pro Max. Phone UI changes belong only in `src/verti_phone_ui.py` and its `vp_spread_scroller_v1` / `vp_pricing_preference_v1` components.
- Keep phone widget/session keys, browser preferences, scan recovery, selected spreads and order-review state separate from the original Vertical Options tab. Never modify the original UI/components to style the phone route.
- Reuse the unchanged canonical pricing/payoff/payload math, complete indexed result-store implementation, read-only market-data helpers and existing E*TRADE order transport. Preserve complete scans/results/exports, seven-day expiry eligibility, editable minimum reward/risk, quote freshness and discrete requote → all-account preview → confirmation → SEND safeguards. Never restore an old live-order review or add automatic orders.
- Navigation adds only the VERTI PHONE key, shared header/dispatch and missing-only saved-order migration immediately after VERTICAL OPTIONS. Preserve explicit user placement and shared navigation/theme appearance.

## Protective Puts edit map

Production path:

`streamlit_app.py` → `src/protective_puts_ui.py` → `src/protective_puts_portfolio_ui.py` + `src/protective_puts.py` + `src/protective_puts_orders.py` for reviewed single-leg PUT orders

- Change **ticker/purchase price/shares/expiration scope, compact layout, scan progress, table, or CSV export** → `src/protective_puts_ui.py`.
- Change **protective-put premium cost, breakeven, strike floor, max-loss math, or normalized analysis columns** → `src/protective_puts.py`.
- Change **portfolio holdings selection, editable SPY/QQQ proxy list, priority DTE, crash scenario, premium budget, and cheapest-per-expiry table** → `src/protective_puts_portfolio_ui.py`. Reuse Risk Sizing's read-only holdings normalization and the existing Protective Puts quote/chain loaders; do not edit Risk Sizing.
- Change **portfolio hedge stress-payoff, complete put-chain ranking, and premium-inclusive contract sizing math** → `src/protective_puts.py`.
- Change **reviewed single-leg put BUY_OPEN LIMIT payload safety** → `src/protective_puts_orders.py`; order selection/confirmation belongs in `src/protective_puts_portfolio_ui.py`. The zero-loss target is a *modeled expiration-date stress outcome*, never a guaranteed maximum loss for a basket of securities with proxy ETF puts.
- Reuse `src/option_book.py::extract_option_rows` for read-only E*TRADE option-chain normalization; do not duplicate broker payload parsing.
- When E*TRADE is not live, public fallback belongs only in `src/protective_puts_sources.py`: try yfinance first, then direct Yahoo Finance HTML scraping. Never route this fallback through OAuth or shared broker files.
- Protective Puts SINGLE HOLDING remains read-only. PORTFOLIO HEDGE is live-order capable only after an explicit user selection, a successful E*TRADE preview for every chosen single-leg PUT BUY_OPEN LIMIT order, a fresh review, and a separate affirmative confirmation followed by SEND LIVE. `src/protective_puts_orders.py` owns validated payload construction; only `src/protective_puts_portfolio_ui.py` may call the broker preview/place methods. Enter-to-scan and row checkmarks must never submit orders, and an uncertain broker response must stop the basket without automatic retries.
- Preserve full coverage as one put contract per 100 shares; the production UI accepts only 100-share lots.
- ASK is the conservative put-purchase reference. LAST is retained only to match the legacy Married Put analysis as a historical trade reference.
- Keep Protective Puts styling local to `src/protective_puts_ui.py` and the portfolio-specific `src/protective_puts_portfolio_ui.py`; do not edit Risk Sizing or the shared theme to imitate its appearance.

## GEX edit map

Production path:

`streamlit_app.py` → `src/gex_workspace_v2.py` → `src/gex_ui_v3.py`

- Change **subtabs, tables, multi-ticker layout, settings, notes, TradingView presentation** → `src/gex_ui_v3.py`. Overview row events use `src/gex_ui_v3_proven.py` → `src/components/gex_overview_v1/index.html`; DTE/delete actions must report component events and rerun without navigating away from the authenticated Streamlit session.
- Overview DTE values open the GEX-owned numeric editor. Save snaps to a nonexpired E*TRADE expiration (ties earlier), refreshes only that ticker, and persists the exact integer through `src/gex_ui.py` browser/vault state. Preserve nonpreset values and 0DTE; do not restrict them to the legacy menu. `src/gex_ui_v3_base.py` Settings must display the saved exact override.
- Shared page headings use `st.html`, not raw HTML inside `st.markdown`: Markdown's trailing negative margin can under-measure a title/subtitle block and overlap the first feature row.
- Change **GEX IV Rank / IV-HV formulas and E*TRADE option-IV aggregation** → `src/gex_ui.py`.
- Change **CBOE delayed option-chain retrieval / CBOE-only GEX normalization** → `src/gex_cboe.py`; keep it isolated from E*TRADE session plumbing.
- Change **E*TRADE vs CBOE Overview tabs, saved MASTER A6 source selection, or source-specific TradingView presentation** → `src/gex_ui_v3.py` (with the stable source-overview slot in `src/gex_ui_v3_base.py`).
- Change **GEX-only adjusted-close retrieval or 30-day historical-volatility math** → `src/gex_realized_vol.py`.
- Change **how GEX obtains the live E*TRADE client / vault key / session touch callback / non-sensitive login marker, or loads the optional GEX historical-data token** → `src/gex_workspace_v2.py`.
- GEX auto-refresh-on-login is still GEX-owned. When a non-GEX top-level tab is active, `streamlit_app.py` may dispatch the zero-height `gex_workspace_v2.maybe_auto_refresh_on_login()` hook after authenticated E*TRADE context exists; the hook must not modify OAuth/login behavior or other tab content.
- Do not patch global Streamlit functions from GEX.

## Option Book edit map

Production path:

`streamlit_app.py` → `src/option_book_ui.py` → `src/option_book.py` + `src/etrade_client.py` broker preview transport

- Change **ticket layout, strategy controls, legs, quote presentation, local drafts** → `src/option_book_ui.py`.
- **Visual reference:** E*TRADE Risk Sizing is the canonical Option Book UI reference. Match its orange-filled internal section bars, Courier New typography, 38px control height, 52px metric-card height, 4px vertical rhythm, 8px horizontal rhythm, black surfaces, orange borders, and green/red/blue financial meaning. Copy the visual contract into Option Book locally; do not edit Risk Sizing to style Option Book.
- Change **net debit/credit math, option-chain normalization, PreviewOrderRequest construction** → `src/option_book.py`.
- Change **authenticated E*TRADE order transport** → `src/etrade_client.py`; Option Book is preview-only and must never call `place_order` or `cancel_order`, while Risk Sizing may call Preview/Place/List/Cancel only through explicit user-authorized live-order controls. Keep OAuth UI changes in `src/etrade_connection_ui_v2.py`.
- Reuse `src/ticker_autocomplete.py` for ticker/company-name search; do not create a second symbol directory.
- The public E*TRADE Order API documents Preview and Place endpoints but not a Power E*TRADE Saved Orders endpoint. Option Book therefore stores drafts locally and may broker-preview them, but must not map a Save button to live Place Order submission.
- Preserve single-leg LIMIT/STOP/STOP_LIMIT/MARKET and multi-leg NET_DEBIT/NET_CREDIT/MARKET behavior. E*TRADE rejects multi-leg stop/stop-limit orders.
- Do not modify the legacy `ORDERS` OCO simulator when changing Option Book.

## Terminal access / Touch ID edit map

Production lock path:

`streamlit_app.py` → `src/lock_screen_v2.py` → `src/passkey_auth.py` + `src/components/lock_keypad_v2/index.html`

- Change **lock keypad / Touch ID interaction** → `src/lock_screen_v2.py` and the v2 keypad component only.
- Change **WebAuthn verification or reboot-safe credential-record persistence** → `src/passkey_auth.py`.
- The app must never store or receive a raw fingerprint/biometric template or passkey private key. Only the public WebAuthn verification record may be persisted.
- The reboot-safe browser record must remain integrity-protected by the server-derived HMAC before it is trusted after a process/container restart.
- Touch ID enrollment is **browser/Mac scoped**. Never treat the process-global server credential cache as proof that a fresh browser owns another Mac's passkey. A browser must restore its own sealed record or enroll a new platform passkey after the access-code check.
- Multiple Macs/browsers may each enroll their own platform credential for the same terminal identity. Re-enrolling one Mac must not make another Mac's browser appear enrolled or force it into a cross-device/security-key chooser.
- Do not use the old lock module's OAuth/title wrappers when changing Touch ID; production OAuth remains owned by `src/etrade_connection_ui_v2.py`.

## Production reboot edit map

Production path:

`streamlit_app.py` → `src/reboot_guard.py`

- For non-managed/local hosts, preserve the commit-change guard so a Git revision change cannot silently reuse stale interpreter state.
- On Streamlit Community Cloud (`/mount/src/...`), do **not** call `os._exit` or otherwise hard-kill the managed server from app code. Community Cloud owns deploy/reboot lifecycle; self-termination can surface the browser-level `Oh no. Error running app.` page.
- After production pushes, verify both the health endpoint and a real rendered browser page; a healthy `/_stcore/health` endpoint alone does not prove the frontend avoided the `Oh no` state.
- Do not put feature behavior or broker/session logic in the reboot guard.

## OAuth edit map

Production path:

`streamlit_app.py` → `src/etrade_connection_ui_v2.py`

- Change **OAuth panel height, code field, Verify button, connection strip layout** → `src/etrade_connection_ui_v2.py` only.
- Change **API request/signature/token behavior** → `src/etrade_client.py`.
- Change **saved-session behavior** → `src/session_persistence.py`; optional encrypted recovery and its purpose/scope/expiry/disconnect validation belong in `src/session_resume_store.py`.
- Encrypted recovery uses only the explicitly authorized dedicated Pop configuration and the vault/consumer/environment-bound path on `pop-lab-data`. Save only the OAuth pair, original issue time and recorded activity; never restore accounts, request tokens, verifiers, order state or approvals. New authorizations save immediately, changed activity is checkpointed at most every five minutes, and failures back off. Recovery requires terminal unlock, a fresh authoritative read, an uncached read-only broker verification and an authority reread to fence concurrent disconnect/replacement. Preserve the original two-hour inactivity and issued-day midnight-Eastern expiry, including DST; never renew authorization automatically.
- Ordinary Disconnect confirms a CAS tombstone before forgetting memory, preventing saved-authorization recovery across processes. It does not cancel an independently dispatched Actions worker. If tombstone publication fails, a confirmed official current-token revoke may allow Disconnect; that invalidates worker requests using the same token. If neither succeeds, fail before forgetting memory. LOCK retains authorization under the existing timers. Recovery requires a successful prior save and current GitHub/broker availability; first rollout cannot recover credentials lost before the first checkpoint. Configuration belongs in `src/POP_LAB_SETUP.md`; no other feature's keys may be borrowed.

## Holdings edit map

- Change Holdings UI → `src/holdings_snapshot_mode.py`.
- Change classification panels → `src/stockanalysis_portfolio_v5.py` and its cache helpers.
- Do not change Risk Sizing or GEX to fix Holdings.

## Performance edit map

Production path:

`streamlit_app.py` → `src/performance_ui.py` → `src/etrade_client.py` (read-only account/transaction data)

- Change **Performance table, live line chart, metric formulas, account picker, refresh behavior, or coverage messaging** → `src/performance_ui.py`.
- Change **read-only E*TRADE transaction HTTP transport/pagination** → `src/etrade_client.py`.
- Performance is read-only and must never call order preview/place/cancel methods.
- E*TRADE transaction history is a rolling API window. Never label unavailable pre-window history as complete ITD; show the earliest loaded transaction and keep ALL-TIME explicitly coverage-aware until older history is seeded.
- The 30-second live fragment refreshes current portfolio/balance data only while Performance is active. Historical transactions are session-cached until the user selects REFRESH PERFORMANCE.
- Do not change Risk Sizing, GEX, Holdings, OAuth, or shared theme files for Performance-only work.

## Fixed Income edit map

Production path: `streamlit_app.py` → `src/fixed_income_ui.py` → `src/fixed_income.py` and unchanged read-only E*TRADE account/portfolio/balance/transaction methods.

- Account preferences and reviewed CD/bond terms stay Fixed Income-local. The explicitly requested default is the unique Parminder account; unavailable/ambiguous matches require selection. Preserve explicit empty selections across reruns and feature visits.
- Read a copy of the existing Acquisition history cache when available; never invoke its sync/archive writers from this feature. Page all API-available transactions, merge corrections by transaction ID, retain older cached rows, and advance coverage only after success. Keep coverage and snapshot times in the copyable client text.
- Separate external deposits, current face principal, account cash, recorded paid interest and future estimates. Exclude stocks/options/equity funds. Unknown coupon, principal, maturity or currency must not become invented amounts; reviewed terms may fill broker omissions. A passed maturity date alone does not prove redemption or payment.
- Simple ACT/365 CD estimates are estimates of future interest, not an exact final coupon or guaranteed return. Current gain/loss covers fixed-income positions only. Projected fixed-income plus account-cash value replaces current security market values with remaining par and future interest; never add historical paid interest twice.
- Register only the new tab key, missing-only server/browser saved-order migration, standard shared header and dispatch. Preserve theme, OAuth, trading, Acquisition and other features.

## Networth edit map

Production path: `streamlit_app.py` → `src/networth_ui.py` → `src/networth.py` + `src/networth_store.py` + `src/networth_email.py`.

- Networth owns Plaid Hosted Link, account classifications, daily balance sheets, and its dedicated `[networth]` secrets. Keep E*TRADE connections and session persistence separate.
- `src/networth_email.py` owns saved balance-sheet email rendering/delivery, custom Eastern-time date/interval/weekday schedules, and the encrypted deduplicated outbox for manual sends, completed balance slots and independently scheduled cached snapshots. Custom emails never pull Plaid; activation prevents retroactive sends and the 24-hour recovery window does not backfill older mail. Email failures preserve balance checkpoints; unconfirmed SMTP delivery must not automatically resend.
- Account drag/drop belongs to `src/components/networth_buckets_v1/index.html`; `src/networth_ui.py` validates moves and saves only the affected preference through the encrypted store. Excluded accounts remain linked and sync. Do not store account settings in the component or change historical classifications when editing the current statement.
- Classifications are Asset, Liability, Equity, Excluded, or Unclassified. Net worth is Assets minus Liabilities; classified Equity is separate, with reconciliation Assets minus Liabilities minus Equity. Preserve signed credit balances, unknown balances and separate currencies; never sum currencies without exchange rates.
- Store access tokens and account data only in authenticated ciphertext in a verified private repository, on the dedicated `networth-data` branch. State and daily captures use separate encrypted documents. Restore before writes; preserve concurrent classifications with SHA compare-and-swap. Failed refreshes retain prior balances with visible errors and timestamps.
- `.github/workflows/networth-sync.yml` invokes `scripts/sync_networth.py` once daily at 12 noon Eastern in `America/New_York`, independently of an open browser. The encrypted `schedule_enabled` setting defaults on for existing ledgers; explicit off stops scheduled Plaid calls and after-pull emails, while manual sync and independent custom email schedules stay available. Noon fallback attempts reuse the same slot. A separate ten-minute email-only cron must bypass Plaid configuration, clients and sync even at noon. GitHub schedules can be delayed or skipped; actual capture times must remain visible. Never fabricate missed historical balances or advertise unconfigured scheduling as active.
- Shared shell edits register only the NETWORTH key, header, dispatch and saved-order migration. Do not change navigation appearance, global styling, broker logic or unrelated feature files.
- Activation and matching Streamlit/Actions configuration are documented in `src/NETWORTH_SETUP.md`.

## Acquisition edit map

Production path: `streamlit_app.py` → `src/acquisition_ui.py` → existing read-only `src/etrade_client.py` APIs and Performance transaction-normalization helpers.

- ACQUISITION is an independently owned tab; add its key only to the shared navigation and header/dispatch shell. It is never a live-order entrypoint.
- First authenticated visit restores preserved private/encrypted raw history for **every** linked account before broker polling. Only an account with no saved source history bootstraps the API-available two-year window. Subsequent due/manual syncs retrieve a seven-day overlap after the saved checkpoint, merge by transaction ID, and never advance the checkpoint when a fetch fails. A process-scoped access-code/account vault avoids repeated network calls on tab switches and ordinary browser reruns; worker restarts load the durable GitHub records and checkpoints rather than repeating full broker history.
- FIFO matches only EQ/ETF shares; sales consume the oldest purchases. The FIFO table and OPEN LOTS // FIFO export contain only unsold BUY portions that reconcile exactly to current broker share counts (`TICKER MM.DD.YYYY PRICE QTY B`). Unknown older trades, transfers, splits or corporate-action gaps must be prominently shown and omitted from the open-lot export—not invented.
- The copy section defaults to BOUGHT + SOLD: original recorded equity/ETF executions from the selected account's cached history, including closed positions, formatted `TICKER MM.DD.YYYY PRICE QTY B/S`. Its ticker picker covers current holdings plus historical trade symbols and retains per-account selections, including empty selections. Preserve the original open-lot export as a separate copy mode; never invent historical BUY executions from surviving broker tax lots or imply that cached history is complete lifetime history.
- VERTICALS // OPENED + CLOSED uses the same cached raw account history, with independent ticker preferences. Pair explicit option BTO/STO opening or STC/BTC closing legs only across compatible underlying/root/expiry/type/currency/multiplier identities, distinct strikes and balanced contract totals. Prefer a shared order/date; label exact non-midnight intraday timestamp-only pairs TIME // INFERRED. Never infer from date/expiration alone, generic BUY/SELL, assignment or expiration. Keep ambiguous/incomplete legs visible for review and outside vertical copy/TXT; weighted premiums exclude fees and do not establish realized P&L or a flat position. Existing share copy/archive formats and FIFO remain unchanged.
- Its separate lifecycle blotter matches exact ordered long/short spread identities FIFO, with opened/closed dates, partial matched quantities, remaining openings and unmatched/review status. Realized P&L allocates signed recorded net transaction cash proportionally; that amount already includes charges. Only when recorded cash is absent may explicit multipliers and signed fees derive cash. Never assume a 100 multiplier, subtract fees twice, invent missing opening basis, mix currencies or value unresolved leg/assignment/expiry activity. Timestamp-inferred slices and totals remain explicitly inferred, and open quantities have no implied live valuation.
- Before derived pairing, reconcile only unique reciprocal provisional/settled option aliases with identical account, trade day, complete product/context, action phase, signed quantity, price, recorded cash and currencies. Require zero provisional posting/settlement markers and positive settled markers; conflicting or multiple candidates remain unresolved. Preserve every raw transaction and retain superseded IDs separately from cash-bearing execution IDs. Use settled cash/fees once; provisional fee estimates never overwrite them.
- Acquisition may hydrate missing option order references through the additive read-only `ETradeClient.get_transaction_details` GET. Persist the response as opaque JSON under neutral per-row metadata, bound to a digest of the unchanged source transaction, so recursive legacy field searches cannot consume proof as financial input. Validate exact transaction/account/date/contract/quantity/price/cash and all supplied action/context evidence before using a positive broker order number. Partial lookups preserve existing timestamp cohorts; contradictory orders remain unresolved. Restore proof across restarts and identical overlapping list rows, invalidate corrected sources, and throttle failed lookups for 30 minutes while retaining cash history/checkpoints. Detail hydration belongs only to account sync, never table filtering; absent broker proof must not be relabeled as order-confirmed. Derived algorithm 3 rebuilds from preserved source history without a full broker reimport. Private/encrypted publisher schemas remain unchanged.
- To value worthless expiry, require explicit broker expiry disposition for both exact legs, compatible signed disposal quantities/currency/context, zero recorded cash/price and known remaining opening basis. Consume only uniquely attributable remaining FIFO inventory; debit expiry realizes its remaining net cost as a loss and credit expiry retains its net credit. Partial closes retain their own results, and only the confirmed remaining contracts expire. A passed date alone, missing/ambiguous expiry leg, exercise or assignment is not a zero-value close. Render unclosed past-expiry rows as unverified at display time without inventing settlement or rewriting the durable report merely because a date changed. P&L remains numeric for sorting/export; Acquisition-only Styler formatting shows signed two-decimal green gains, red losses and neutral zero/unknown values.
- The vertical P&L blotter is the first account table, independent of share holdings and copy modes. Default to every retained spread record and show actual archive coverage; never claim unavailable account-inception history. Its per-account ticker and column filters run in a local fragment over cached records, with totals calculated from exactly the filtered rows, separated by currency and evidence. Allocate displayed entry/exit cash from matching canonical event IDs and contract quantities; unknown cash stays blank. Preserve lifecycle calculations, archive versions and history sync behavior when changing this presentation.
- Actual column-header filters, readable cells and aligned sticky grand totals belong to the isolated Acquisition table component. Python validates only filter/sort/page messages and owns all financial rows and totals; never accept browser-supplied cash or recompute P&L in JavaScript. Scope/context/revision acknowledgements reject stale/reset/account-crossing messages. Bound displayed pages while calculating totals from the full filtered set. Label the E*TRADE transaction source, last successful sync and durable-cache status accurately; filtering must never trigger broker/archive reads or a full history import.
- Versioned vertical JSON/CSV reports live beside each account's canonical raw history and named mirrors in verified PRIVATE Portfolio. Build them from the final verified canonical merge; raw history remains authoritative. Restore derived records only when account/schema/algorithm/source/result fingerprints and record shapes match. Cache per access/account/source/version; source corrections invalidate calculations, unchanged filter/rerun visits make no GitHub/broker calls, and empty recent syncs still persist the checkpoint. Cache failures remain visible without losing raw records. Private verification remains mandatory before actual plaintext publication; no financial plaintext is sent to public Screeners.
- For incomplete transaction history, Acquisition may use the read-only E*TRADE `/portfolio/{positionId}` tax-lot detail API for **only unreconciled current share positions**. Export dated/positive-price broker tax lots only when all remaining quantities match the broker position; label them `E*TRADE LOT` (not transaction-derived FIFO because specific-lot sale selection may differ). Cache position-lot reads per terminal/account/position and keep retry/manual refresh safe. Matching current share counts take precedence over a historic unmatched sale marker when no currently held lot is missing.
- Persistent GitHub history uses a standalone `src/acquisition_history_github.py` with authenticated Fernet encryption, requiring a separate `ACQUISITION_ARCHIVE_KEY` Streamlit secret and an authorized GitHub write token. It stores **ciphertext only**, under hashed per-account filenames on the existing `gex-bridge-data` branch, never plaintext or account identifiers in GitHub. It restores before broker polling, merges corrections and older records, handles concurrent writes with blob-SHA compare-and-swap, verifies immutable commits and never deletes prior snapshots on failure. Archive unavailability must be visible and must never be advertised as durable.
- The read-only Acquisition background hook in `streamlit_app.py` checks authenticated E*TRADE account inventory every 15 minutes (including initial login) and calls the existing checkpoint-based Acquisition batch sync; no separate login/OAuth or trading action is introduced. It does not treat an empty/failed account response as removal.
- A separate **readable** all-time-available share trade blotter is published by `src/acquisition_private_blotter.py` into the verified **PRIVATE** `G-enterpriseGroup/Portfolio` repository on its data-only `acquisition-history-data` branch, never into public `Screeners`. Each account has both a full original-transaction JSON history (deduplication/corrections) and a human-readable `.txt` list of all stock/ETF BUY and SELL events in the exact Pine format, including fully closed trades. Private repo visibility is verified against GitHub before any plaintext write. A dedicated `[acquisition] blotter_token` or `ACQUISITION_BLOTTER_TOKEN` can be used when the public repo GitHub PAT lacks private-repo permission; do not disclose secrets. The View GitHub Archive action opens only a verified private plaintext TXT. Preserve the existing encrypted legacy backup for recovery and FIFO logic, and do not count a failed private write as saved.
- The verified private blotter retains hashed canonical per-account JSON/TXT ledgers and additionally publishes verified human-readable name folders at `acquisition/history/by-account/<broker-account-name> - <last4> -- <account-hash>/`. Same-name accounts are separated by the stable keyed hash; re-naming a broker account produces a new current named mirror while older mirrors remain preserved. A failed named mirror must not be advertised as saved.
- Visual styling is locally scoped to the Acquisition root, following Risk Sizing’s compact black/orange Courier design. Do not change Performance, Risk Sizing, OAuth, shared theme, or any other tab to implement Acquisition.

## Rebalance Portfolio edit map

Production path:

`streamlit_app.py` → `src/rebalance_portfolio_ui.py`

- Change **target weights, per-position drift bands, loss-review threshold, hard concentration limit, minimum-trade rule, cash-first funding, plan table, or Rebalance-only layout** → `src/rebalance_portfolio_ui.py`.
- Rebalance intentionally shares Risk Sizing's `risk_sizing_account` selector state, holdings normalization, account balance source, and persisted LONG-TERM intent memory so both workspaces describe the same E*TRADE book. This is a read-only dependency; do not edit Risk Sizing to change Rebalance behavior.
- Rebalance v1 is long-only and analysis-only. It may read accounts, portfolio, balances, and Risk intent state, but it must never preview, place, change, or cancel an E*TRADE order.
- Targets/bands are browser-persisted per hashed account key. New positions seed their target to the current account weight; this intentionally produces no trade until Raj defines a desired target.
- `TO BAND` is the default low-turnover mode: trade only after a band breach and move just inside the band. `TO TARGET` is optional and intentionally higher turnover.
- Underweights at or below the configured loss-review threshold must be labeled `REVIEW LOSS` and receive no automatic ADD proposal.
- LONG-TERM overweights use the wider saved/default band and remain explicit review items; do not silently convert Risk LONG-TERM classifications into routine tactical trims.
- Excess cash above the target cash allocation funds underweights first; required trim proceeds may fund remaining eligible buys. Trades below the configured minimum dollar threshold are suppressed.
- Do not change OAuth/session UI, Risk live-order logic, Holdings, GEX, Performance, navigation, or shared theme files for Rebalance-only work.

## Historical Heatmaps edit map

Production path: `streamlit_app.py` → `src/heatmaps_ui.py`.

- `src/heatmaps_ui.py` owns sector default symbols, custom watchlist editing, historical adjusted-close download, return math, heatmap styling, CSV exports, and browser-persisted settings.
- Historical market-data pulls use Yahoo/yfinance `period="max"` and adjusted daily closing prices. A fund's *first available* observation is not assumed to equal its official inception date; no pre-inception cells are fabricated. Monthly and annual calendar returns compound the observed daily adjusted-close returns, including partial first/current periods.
- Memory uses the existing zero-height browser state component with a feature-specific localStorage key and four rolling backups. Browser hydration must complete before a new Streamlit process writes anything, to prevent reboot defaults erasing saved selections. The watchlist is browser-profile-specific; do not assume cloud cross-device synchronization.
- Navigation changes only add the stable `HEATMAPS` tab key, its shared header, and the render dispatch. Keep E*TRADE OAuth and order placement completely out of Heatmaps.
- Do not edit `src/theme.py`, GEX, Risk Sizing, OAuth, Holdings, or `src/terminal_core.py` to change Heatmaps content.

## Top navigation edit map

- **Raj's Strategies intent (2026-12-28):** The Strategies tab now contains GEX and selected E*TRADE account watchlists with daily moving averages and signed percentage price distances, owned by `src/strategies_ui.py`. `src/watchlist_sources.py` reads the canonical `_gex_state` hydrated by the existing terminal background hook; neither consumer mounts another GEX memory component or changes GEX state. P.O.P Lab's linked GEX watchlist always includes every source ticker. Future OptionStrat strategies belong under their own owner. Schwab Risk Sizing, Rebalance Portfolio and Protective Puts remain temporarily hidden.

Production path:

`streamlit_app.py` → `src/tab_bar_v4.py` → `src/components/terminal_tabs_v3/index.html`

- Change **top-tab width/spacing/frame height/navigation appearance** → `src/tab_bar_v4.py` and/or `src/components/terminal_tabs_v3/index.html` only.
- The top navigation component is intentionally **48px tall**. Its keyed `terminal_navigation` container and frame CSS are emitted on every render, never only at import time.
- `streamlit_app.py::_terminal_tab_layout` owns the reusable `terminal_tab_shell`: navigation → shared page heading → feature content, with a fixed 4px shell gap. Background state hooks belong in the nonvisual `terminal_background_hooks` container inside content, never between navigation and heading.
- Add a tab key in `DEFAULT_TAB_ORDER`, its title/subtitle in `_TERMINAL_PAGE_HEADERS`, and its dispatch inside `_terminal_tab_layout`. New tabs inherit the same shell automatically. Do not add page-level spacer rows or negative margins; feature-owned sections remain inside `terminal_page_content`.
- The iframe reports its height through Streamlit messages only. Never mutate parent wrappers from component JavaScript.
- Do not edit GEX/Risk/OAuth feature files to correct whitespace caused by the top navigation component.

## Shared-code warning

`src/terminal_core.py` is a large legacy definition source loaded by `streamlit_app.py`. Treat it as **shared infrastructure**. A feature-specific visual request should almost never require editing it.

If a requested change appears to require `terminal_core.py`, first verify that the feature cannot be handled in its production owner module above.

## Required change discipline

For every future change:

1. Identify the feature in the production map.
2. Touch the smallest possible owner file set.
3. Do not introduce a global Streamlit assignment.
4. Run the architecture validator.
5. Re-test the feature changed **and** confirm the other top-level tabs still render.


### P.O.P hosted exact batch execution (2027-01-01)

The production CLI selects up to four spawned model processes according to available CPUs. `src/pop_lab_parallel.py` gives each process one already validated, immutable expiration source until that unit completes, avoiding repeated preparation eviction across the four-entry scalar plan cache. Children receive only source/model metadata, clear inherited service environment before computation, have no market client, and write private SQLite units. The parent verifies closed-file SHA256, integrity, unit/source/valuation/origin/criteria/generation/cursor/counters, dictionaries and numeric records, then merges results, diagnostics and progress in one parent-only transaction. The attached child is read-only; no cross-database WAL atomicity is assumed. Cancellation joins workers and retains valid committed partial coverage; replaced or corrupt work cannot advance the parent. All qualifiers remain retained and global near-match retention remains the original100 rows.

`src/pop_lab_scan_batch.py` separates logical structural accounting from bounded expensive model evaluation. `src/pop_lab_condor_ranges.py` preserves credit/width correlation in conservative Natural-price condor rejection proofs. For positive reward/risk floor R, passing requires total wing credit to reach R/(1+R) times the larger wing width plus costs, with outward floating-point allowances and original rejection precedence. Only proven rejected ranges are aggregated; uncertain cases execute the original check. The sole-active-family and prioritized cursor rules remain. `src/pop_lab_batch_math.py` batches shared distribution/analysis work with existing NumPy; Python scalar CDF/log/round behavior is retained where needed and unsupported shapes fall back. No fast-math, approximate probability, sampling, final combination budget or altered qualification is used.

`src/pop_lab_records.py` stores every already computed numeric result in a versioned source/origin-bound lossless record. Shared exact metadata and immutable quote references replace repeated tagged JSON fields; float64/int64/None masks preserve values and types, including signed zero. Context/body hashes, bounds, source identities and schema checks fail closed. Queries/exports recover exact original tagged JSON; no probability or payoff work is deferred to export. Old plain/dictionary rows remain readable. Existing databases are not automatically migrated or compacted.

Source-only parent advancement batches up to25 underlying quotes and requests fresh expiration inventories, then loads every eligible chain while model children run. Three independent market sessions overlap network latency at one aggregate .25-second default/minimum request pace (at most four starts per second). Only market methods/validated quote paths are exposed. The parent checks ownership/cancellation, drains original completion-time receipts locally and publishes them separately; no concurrent receipt callback performs GitHub writes. Expiry is checked again after pacing waits; auth/rate errors stop rather than retry. A bounded six-chain prefetch window is a resource quantum, never a coverage limit. Frozen sources perform no network reads.

Large checkpoint restores may prefetch up to four immutable Git batches with aggregate disk reservation before launches. Consumption stays in the original path order and retains pinned commit/tree, object mode/type/length/Git hash, Fernet path binding, raw/block/page and whole-file checks. Insufficient space selects the original serial path before network work; a launched failure never switches transports or writers. All prefetched readers are closed on failure. This changes restore scheduling only, not publication permissions or signatures. Full-market five-minute completion requires separate live evidence; local batch/parallel or rejected-range fixtures do not establish that target.
