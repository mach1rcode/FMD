# FMD — Financial Markets Dashboard

One landing page for the markets: indices, futures, volatility, dealer gamma, sectors, breadth, the yield curve, the Fed, macro data, an events calendar, the morning Market Structure Brief, news, and push alerts. It also opens Sift, and has tabs for Outlast and the tax app.

Open: https://mach1rcode.github.io/FMD/

## Tabs

| Tab | What it shows |
|---|---|
| Home | Index tiles, futures (outside the session), cross-asset strip, the latest brief (regime, score, top 3, live SPX triggers), next events with a countdown, market structure (gamma, VIX curve, expected move), sectors, breadth, rates, macro, headlines |
| Markets | All instruments; technicals (6-month chart, 50/200-day averages, the brief's support and resistance, RSI, cross status); VIX term structure and dealer gamma for SPX and QQQ; sectors by period; S&P 500 breadth and movers |
| Rates & Macro | Treasury yield curve (now, 1 week, 1 month, 1 year ago), 2s10s and 3m10y, 2-yr and 10-yr, the Fed (target range, effective rate, 2-yr vs target, SEP median), and FRED series for inflation, labor, growth, credit and liquidity |
| Calendar | Economic releases, FOMC, earnings, option and VIX expiries, Treasury auctions, holidays. Filter by type, importance or ticker. A bell marks items that send an alert |
| Brief | Each morning brief: regime, score, top 3, live triggers, scenarios, snapshot levels with live prices, scorecard, changes, and the full email |
| Options | The daily option search (earnings trades, index spreads, LEAPS, long shots, rejects), the model earnings scan (event-only implied move vs past moves; odds, EV and size for calls, puts and spreads at fill prices; flow), the scan record (every structure tested, graded against the market's odds), and the idea tracker that prices each flagged contract every day at the mid and at fill prices |
| News | Yahoo Finance, Hacker News, and Citrini (private Substack: research with full paid text, post comments, subscriber Chat) |
| Tax guide | Federal tax reference for the year: brackets for each filing status, capital gains, standard and senior deduction, gift and estate, Social Security, Medicare and IRMAA, IRA, HSA, workplace plans, SEP and SIMPLE, AMT, SALT, the Uniform Lifetime Table, with the prior year beside each item. It has a quick tax estimate, an RMD calculator, a print view and links to every source |
| Sift | The Sift screener, inside the dashboard |
| Outlast, Tax | Placeholders. Put a web address in Settings › Apps to open the app here |

## Add to an iPhone Home Screen

1. Open the link above in Safari.
2. Tap Share, then "Add to Home Screen".
3. Open FMD from the Home Screen. Push alerts work only from there.

## Push alerts (one-time setup, about 2 minutes)

1. In FMD (from the Home Screen), tap the bell, then "Turn on alerts". Allow notifications.
2. Tap "Copy code".
3. On GitHub, open FMD › Settings › Secrets and variables › Actions › New repository secret. Name: `PUSH_CONFIG`. Value: the code. Save.
4. In about 15 minutes, you get the alert "FMD alerts are on".

For a second device, use `PUSH_CONFIG_2` (and `PUSH_CONFIG_3`).

The phone makes its own key pair. The code holds the private key, so keep it only in the secret.

What you get (edit `config/alerts.json` to change it):

- 8:00pm, Sunday to Thursday: tomorrow's key events and earnings.
- 7:35am on trading days: the brief's regime and score, today's events, and the SPX expected move.
- About 30 minutes before ★★★ releases (CPI, jobs, PCE, GDP advance, FOMC) and before key after-close earnings.
- Release results when FRED posts them (CPI, jobs, PCE, GDP).
- During the session: an asset trades through a trigger in today's brief, VIX crosses 20 or 30, or the S&P 500 moves 2%.
- When the daily option search is ready: its top ideas.
- No alerts from 10:00pm to 6:30am.

GitHub can start scheduled runs some minutes late. For this reason the "soon" alerts have a 30-minute lead.

The Calendar tab also has a calendar feed (`calendar.ics`) for the iPhone Calendar app.

## How the data works

`.github/workflows/data.yml` runs about every 15 minutes. It reads the last data from the `data` branch, refreshes each part on its own schedule, sends due alerts, and pushes the new files to the `data` branch. The app reads the files from `raw.githubusercontent.com/mach1rcode/FMD/data/`.

| Part | Sources | Refresh |
|---|---|---|
| Quotes and technicals | Yahoo Finance; Cboe delayed quotes; FRED and Coinbase as backups | Every run from 4:00am to 8:15pm ET on trading days, else hourly. History after the close |
| Dealer gamma | Cboe delayed SPX and QQQ option chains (model estimate) | Every run in the session |
| Yield curve | U.S. Treasury daily par yield curve (FRED as backup) | Every 2 hours |
| Fed and macro | FRED | Every 6 hours, and every run from 8:25 to 11:30am ET (release window) |
| Calendar | Seed file of official dates (`config/calendar_seed.json`); live BLS calendar, Fed FOMC page and TreasuryDirect auctions when they answer; rules for expiries, claims and ISM | Hourly; live sources twice a day |
| Earnings | Finnhub if `FINNHUB_API_KEY` is set, else the Nasdaq earnings calendar (Nasdaq refuses the data job since December 2026) | Every 6 hours |
| Past report dates (option scan) | SEC 8-K filings, item 2.02; Nasdaq if there are none | At each scan |
| Breadth | Daily closes of S&P 500 members (member list, sectors and market caps from Sift) | Once a day after the close |
| News | Yahoo Finance RSS, Hacker News (Algolia API) | Every run |
| Brief | `briefs/YYYY-MM-DD.html` and `.json`, written by the 7:04am "Daily Market Structure Brief" task | When a brief arrives |
| Option scan | Cboe delayed option chains for companies that report in the next 16 days; Nasdaq past report dates; daily closes | After the close, and mid-morning |
| Scan record | Every structure the scan tests (`state/options_paper.json`), settled at the close of the first session after the report | With the scan |
| Option search | `options/YYYY-MM-DD.json`, written by the 8:17am "Daily Option Search" task | When a file arrives |
| Idea tracker | Cboe delayed option chains for each open idea | Hourly in the session, and after the close |

The gamma model assumes dealers are long calls and short puts. GEX per 1% move = gamma × open interest × 100 × spot² × 1%. The flip is where the net gamma profile crosses zero. Paid providers use other models, so their levels differ.

Settings › Data status in the app shows when each part ran, and which sources worked.

### Data routes

Some sites refuse GitHub's servers. The job uses these routes:

- **PDG worker** (`pdg-proxy.rpaschen.workers.dev`): Yahoo quotes, 50/200-day averages and 52-week range.
- **FMD relay** (`worker/fmd-relay.js`, deployed as `fmd-relay.rpaschen.workers.dev`): Yahoo charts and news, FRED, BLS. Setup steps are at the top of the file. The job checks `/health` at the start of each run and uses the relay only when it answers.
- **Timer** (optional, in the same worker): a Cloudflare cron trigger starts the data job every 15 minutes through GitHub's API, because GitHub's own schedule can start late. Steps are at the top of `worker/fmd-relay.js`.
- **Direct**: Cboe (with browser headers), Nasdaq, U.S. Treasury, the Fed, TreasuryDirect, Coinbase, Hacker News, Sift.

Settings › Data status in the app shows which sources worked in the last run. `status.json` on the `data` branch also has a "probes" section that tests each route every 6 hours, and `build.log` shows the last run.

### Optional

- `FRED_API_KEY` (repository secret): a free FRED API key (fred.stlouisfed.org › My Account › API Keys). The job then reads FRED through the official API, which answers GitHub's servers.
- `RELAY_KEY` (repository secret): the same value as the `KEY` secret on the relay worker, if you lock the relay.
- `FINNHUB_API_KEY` (repository secret): a free Finnhub key, if the Nasdaq earnings calendar stops working.
- `config/settings.json`: earnings list size, key earnings tickers, the price proxy, contact email, and the option scan settings (`options`: market weight, commission per contract, Kelly fraction, wide-market limit).

## Option scan rules (v3)

The scan follows the "How to find an edge in the options market" primer:

1. **Market odds (page 01).** The strike chain gives the market's own distribution for the price at expiry: P(S > K) = −ΔC/ΔK between strikes.
2. **Base rate (pages 02, 06).** The stock's past reports (usually 4 to 8) are blended with the market's odds: p = (n × p_past + k × p_market) / (n + k), with k = 5. With few reports, the market decides most of the answer.
3. **EV over all outcomes (page 03).** The average return over every past move and every market outcome, not one +200% line. Past moves are valued at the close after the report, with IV back at its base level.
4. **Greeks (page 04).** The event-only implied move takes the normal-day variance out of the straddle (base vol from the next expiry, or 30-day realized vol). "Flat" = the return if the stock does not move. The tracker shows Δ, Θ and vega per contract.
5. **Calibration (page 05).** Each tested structure stores its odds. The scan record shows the Brier score of the model, the market and past reports only, and predicted vs actual by bucket.
6. **Count every test (page 06).** All structures go to the paper record, with the rule version, not only the ones that pass. Stats count events, because structures on one event move together.
7. **Costs (page 07).** Buy at the ask, sell at the bid, pay half the spread to exit, and pay commissions each way.
8. **Size (page 08).** Size = half of full Kelly (setting), from the same blended outcomes, as a share of the speculative sleeve.

The daily option search task can copy `p_200`, `p_mkt` and `size` from `options_scan.json` into each idea. The idea card and tracker then show them.

## Private Substack (News › Citrini)

- Paid posts, comments and Chat come from the `fmd-relay` Cloudflare worker straight to the app. They never go to GitHub: this repository is public.
- The worker needs two secrets: `APP_KEY` (made in FMD › Settings › Substack › Make a key) and `SUBSTACK_SID` (your `substack.sid` login cookie from substack.com; it gives the full paid posts, comments and Chat). Optional: `SUBSTACK_SID_SITE` (the same cookie from www.citriniresearch.com, if the substack.com cookie does not work there) and `SUBSTACK_FEED` (a private RSS link; Substack gives one only with podcasts).
- Each device keeps the key in its own storage (Settings › Substack). Settings › Substack › Test shows which part works.
- The worker caches answers in memory: posts 10 minutes, comments 5, Chat 3. The News tab shows a "new" badge for new posts and Chat threads.
- Comments and Chat use Substack's unofficial web API. If Substack changes it, or the cookie expires (it lasts months), those parts stop. Then get a new cookie, or ask Claude to update the worker.

## Tax guide data

- One file for each tax year in `tax/` (`2026.json`, `2027.json`), listed in `tax/index.json`. `2025.json` holds only the prior-year column for 2026.
- Every number comes from an official release: IRS revenue procedures and notices, the SSA COLA fact sheet, the CMS Medicare fact sheet and IRS Pub. 590-B. Each file lists its sources.
- The tab opens on the current tax year (Eastern time). On Jan 1 it moves to the new year by itself, if that year's file is in `tax/`. Before then, the next year shows as a preview.
- A scheduled task makes next year's file on Dec 2 and checks it again on Jan 2. `status: "partial"` and `pending` mark items that are not published yet.
- `python tests/test_tax.py` checks the files: bracket math against the IRS base-tax column, threshold order, and changes from the prior year. The "Tax guide data check" workflow runs it on each change.

## Files

| File | Purpose |
|---|---|
| `index.html` | The app (one file, no build step) |
| `sw.js`, `manifest.json`, `icons/` | Home Screen app and push alerts |
| `pipeline/build.py` | Runs the data job |
| `pipeline/sources.py` | All downloads |
| `pipeline/market.py` | Quotes, technicals, VIX curve, dealer gamma |
| `pipeline/macro.py` | Yield curve, Fed, FRED series |
| `pipeline/calendar_build.py` | Calendar and the `.ics` feed |
| `pipeline/breadth.py` | S&P 500 breadth |
| `pipeline/news.py` | Headlines |
| `pipeline/briefs.py` | Brief index, and a parser for briefs that have only HTML |
| `pipeline/options.py` | Earnings option scan, option search files, idea tracker |
| `pipeline/alerts.py` | Push alert rules and sending |
| `worker/fmd-relay.js` | Cloudflare relay for sites that refuse GitHub |
| `options/` | Daily option search files |
| `config/` | Alert rules, settings, official release dates |
| `briefs/` | Morning briefs |
| `tax/` | Tax guide data, one file per tax year |
| `tests/` | Checks for alerts, calendar rules, the brief parser and the option scan math; `fake_build.py` makes sample data for previews |

Preview with sample data: `python tests/fake_build.py --out sample`, then serve the folder and open `index.html?data=sample/`.

---

For internal research purposes only. Not a recommendation.
