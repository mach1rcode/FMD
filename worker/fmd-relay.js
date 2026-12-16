/**
 * FMD relay — a Cloudflare Worker for the FMD dashboard data job.
 *
 * Some data sites refuse GitHub's servers (Yahoo charts, Cboe option chains, FRED).
 * The data job sends those requests here, and this worker gets them from Cloudflare's network.
 * It only forwards GET requests to the sites in ALLOW.
 *
 * Setup (about 5 minutes):
 *   1. dash.cloudflare.com > Workers & Pages > Create > Create Worker. Name: fmd-relay. Deploy.
 *   2. Edit code. Delete the sample code. Paste this whole file. Deploy.
 *   3. Open https://fmd-relay.<your-subdomain>.workers.dev/health — it shows {"ok":true,...}.
 *   Optional: Settings > Variables and Secrets > add a secret KEY. Then add the same value
 *   as the GitHub repository secret RELAY_KEY, so only the FMD data job can use the relay.
 *
 * Optional 15-minute timer (exact timing for the data job and alerts; GitHub's own schedule can run late):
 *   a. GitHub > Settings > Developer settings > Fine-grained tokens > Generate new token.
 *      Repository access: only mach1rcode/FMD. Permissions: Actions = Read and write. Generate, copy.
 *   b. In this worker: Settings > Variables and Secrets > add a secret GH_TOKEN with that token.
 *   c. In this worker: Settings > Triggers > Cron Triggers > add the schedule: every 15 minutes.
 *   The worker then starts the FMD "Data" workflow every 15 minutes.
 *
 * Use: GET /?url=<encoded https URL>    GET /health    GET /probe (tests each site once)
 */
const ALLOW = [
  'query1.finance.yahoo.com', 'query2.finance.yahoo.com', 'finance.yahoo.com', 'feeds.finance.yahoo.com',
  'cdn.cboe.com', 'fred.stlouisfed.org', 'api.stlouisfed.org', 'www.bls.gov', 'api.nasdaq.com', 'stooq.com',
];
const UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const CACHE = { 'cdn.cboe.com': 60, 'fred.stlouisfed.org': 900, 'api.stlouisfed.org': 900, 'www.bls.gov': 3600 };

function cors(r) {
  r.headers.set('Access-Control-Allow-Origin', '*');
  r.headers.set('Access-Control-Allow-Methods', 'GET, OPTIONS');
  return r;
}
function json(obj, status = 200) {
  return cors(new Response(JSON.stringify(obj), { status, headers: { 'Content-Type': 'application/json' } }));
}
function headersFor(host) {
  const h = { 'User-Agent': UA, 'Accept': '*/*', 'Accept-Language': 'en-US,en;q=0.9' };
  if (host === 'cdn.cboe.com') { h.Origin = 'https://www.cboe.com'; h.Referer = 'https://www.cboe.com/'; }
  if (host === 'api.nasdaq.com') { h.Origin = 'https://www.nasdaq.com'; h.Referer = 'https://www.nasdaq.com/'; h.Accept = 'application/json, text/plain, */*'; }
  if (host.endsWith('finance.yahoo.com')) { h.Referer = 'https://finance.yahoo.com/'; }
  return h;
}
async function relay(target) {
  const t = new URL(target);
  const r = await fetch(t.toString(), {
    headers: headersFor(t.hostname),
    cf: { cacheTtl: CACHE[t.hostname] || 30, cacheEverything: true },
  });
  const out = new Response(r.body, r);
  out.headers.delete('set-cookie');
  return cors(out);
}

async function dispatch(env) {
  if (!env.GH_TOKEN) return { ok: false, error: 'GH_TOKEN not set' };
  const r = await fetch('https://api.github.com/repos/mach1rcode/FMD/actions/workflows/data.yml/dispatches', {
    method: 'POST',
    headers: { 'Authorization': `Bearer ${env.GH_TOKEN}`, 'Accept': 'application/vnd.github+json',
               'User-Agent': 'fmd-relay', 'X-GitHub-Api-Version': '2022-11-28' },
    body: JSON.stringify({ ref: 'main' }),
  });
  return { ok: r.status === 204, status: r.status };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env));
  },

  async fetch(req, env) {
    const u = new URL(req.url);
    if (req.method === 'OPTIONS') return cors(new Response(null, { status: 204 }));
    if (req.method !== 'GET') return json({ error: 'GET only' }, 405);
    if (u.pathname === '/health') return json({ ok: true, name: 'fmd-relay', time: new Date().toISOString(), key: !!env.KEY, timer: !!env.GH_TOKEN });
    if (env.KEY && u.searchParams.get('key') !== env.KEY) return json({ error: 'bad key' }, 401);
    if (u.pathname === '/probe') {
      const tests = {
        yahoo_chart: 'https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d&interval=1d',
        cboe_quote: 'https://cdn.cboe.com/api/global/delayed_quotes/quotes/_SPX.json',
        cboe_options: 'https://cdn.cboe.com/api/global/delayed_quotes/options/_VIX.json',
        fred: 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=2026-11-01',
        yahoo_rss: 'https://finance.yahoo.com/news/rssindex',
        bls: 'https://www.bls.gov/schedule/news_release/bls.ics',
      };
      const out = {};
      await Promise.all(Object.entries(tests).map(async ([k, url]) => {
        const t0 = Date.now();
        try { const r = await fetch(url, { headers: headersFor(new URL(url).hostname) }); const b = await r.arrayBuffer(); out[k] = { code: r.status, bytes: b.byteLength, ms: Date.now() - t0 }; }
        catch (e) { out[k] = { error: String(e), ms: Date.now() - t0 }; }
      }));
      return json(out);
    }
    const target = u.searchParams.get('url');
    if (!target) return json({ error: 'add ?url=<encoded https URL>' }, 400);
    let t;
    try { t = new URL(target); } catch (e) { return json({ error: 'bad url' }, 400); }
    if (t.protocol !== 'https:' || !ALLOW.includes(t.hostname)) return json({ error: 'host not allowed' }, 403);
    try { return await relay(t.toString()); }
    catch (e) { return json({ error: String(e) }, 502); }
  },
};
