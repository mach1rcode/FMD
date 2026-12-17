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
 *      GET /sub/... (private Substack for the News tab; see the Substack section below)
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

/* ======================= Substack (private) =======================
 * Research, comments and Chat from one paid Substack, for the FMD News tab.
 * The text goes from Substack to this worker to your FMD app only. Nothing goes to GitHub.
 * Every /sub/ request must send the header X-FMD-Key with the value of APP_KEY.
 *
 * Setup (Settings > Variables and Secrets > Add > type "Secret"):
 *   APP_KEY        Make it in FMD > Settings > Substack > "Make a key". Required.
 *   SUBSTACK_SID   The value of your "substack.sid" cookie from substack.com (full paid posts, comments, Chat).
 *                  You can also paste a full cookie string, for example "substack.sid=...; substack.lli=...".
 *   SUBSTACK_SID_SITE  Optional: the "substack.sid" cookie from the publication's own domain
 *                  (www.citriniresearch.com), if the substack.com cookie does not work there.
 *   SUBSTACK_FEED  Optional: a private RSS link, if the publication gives one (Substack gives it with podcasts).
 * Optional plain-text variables: SUBSTACK_HOST (www.citriniresearch.com), SUBSTACK_SUB (citriniresearch),
 *   SUBSTACK_PUB_ID (836125), SUBSTACK_NAME (Citrini Research).
 *
 * Routes: /sub/health  /sub/posts  /sub/post?slug=  /sub/comments?id=  /sub/chat  /sub/thread?id=
 */
const SUB = { host: 'www.citriniresearch.com', sub: 'citriniresearch', pub: 836125, name: 'Citrini Research' };
const APP_ORIGINS = ['https://mach1rcode.github.io', 'http://localhost:8765'];
const MEMO = new Map();   // short in-memory cache (the Cache API does not work on workers.dev)
let FULL = new Map();     // slug -> feed item with full HTML

function subCfg(env) {
  return { host: env.SUBSTACK_HOST || SUB.host, sub: env.SUBSTACK_SUB || SUB.sub,
           pub: Number(env.SUBSTACK_PUB_ID || SUB.pub), name: env.SUBSTACK_NAME || SUB.name };
}
function subHeaders(req, extra) {
  const o = req.headers.get('Origin') || '';
  const h = Object.assign({ 'Vary': 'Origin' }, extra || {});
  if (APP_ORIGINS.includes(o)) h['Access-Control-Allow-Origin'] = o;
  return h;
}
function subJson(req, obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: subHeaders(req, { 'Content-Type': 'application/json', 'Cache-Control': 'private, no-store' }) });
}
function subPreflight(req) {
  return new Response(null, { status: 204, headers: subHeaders(req, {
    'Access-Control-Allow-Methods': 'GET, OPTIONS', 'Access-Control-Allow-Headers': 'X-FMD-Key', 'Access-Control-Max-Age': '86400' }) });
}
function sameKey(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let r = 0; for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}
async function memo(key, ttl, fn, fresh) {
  const hit = MEMO.get(key);
  if (!fresh && hit && hit.exp > Date.now()) return hit.v;
  const v = await fn();
  if (v && !v.error) MEMO.set(key, { v, exp: Date.now() + ttl * 1000 });
  if (MEMO.size > 300) MEMO.delete(MEMO.keys().next().value);
  return v;
}
function cookie(env, host) {
  const site = (env.SUBSTACK_SID_SITE || '').trim(), main = (env.SUBSTACK_SID || '').trim();
  const s = (host && host === subCfg(env).host && site) ? site : main;
  if (!s) return '';
  return s.includes('=') ? s : `substack.sid=${s}`;
}
// GET with up to 4 manual redirects, so the cookie is sent again after each redirect.
async function sget(url, env, opt = {}) {
  let u = url;
  for (let i = 0; i < 5; i++) {
    const h = { 'User-Agent': UA, 'Accept': opt.accept || 'application/json', 'Accept-Language': 'en-US,en;q=0.9' };
    const ck = opt.auth ? cookie(env, new URL(u).hostname) : '';
    if (ck) h.Cookie = ck;
    const r = await fetch(u, { headers: h, redirect: 'manual' });
    if (r.status >= 300 && r.status < 400 && r.headers.get('location')) { u = new URL(r.headers.get('location'), u).toString(); continue; }
    return r;
  }
  throw new Error('too many redirects');
}
function tagOf(s, name) {
  const m = s.match(new RegExp(`<${name}(?:\\s[^>]*)?>([\\s\\S]*?)</${name}>`, 'i'));
  if (!m) return '';
  let v = m[1].trim();
  const c = v.match(/^<!\[CDATA\[([\s\S]*?)\]\]>$/);
  return c ? c[1] : v.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
}
function plain(html) {
  return (html || '').replace(/<(script|style)[\s\S]*?<\/\1>/gi, ' ').replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;|&#8217;/g, "'")
    .replace(/\s+/g, ' ').trim();
}
function parseFeed(xml) {
  const out = [];
  for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
    const s = m[1], link = tagOf(s, 'link'), d = tagOf(s, 'pubDate');
    out.push({ slug: (link.match(/\/p\/([^/?#]+)/) || [])[1] || '', title: tagOf(s, 'title'), link,
               date: d ? new Date(d).toISOString() : null, desc: tagOf(s, 'description'), html: tagOf(s, 'content:encoded') });
  }
  return out;
}
function postRow(f, a, login) {
  const html = (f && f.html) || '';
  const full = f && plain(html).length > 1500 ? true : (login ? null : false);  // null: full text comes from the login when opened
  return { id: a ? a.id : null, slug: (f && f.slug) || (a && a.slug), title: (f && f.title) || (a && a.title) || '',
           subtitle: (a && a.subtitle) || '', date: (a && a.post_date) || (f && f.date), url: (a && a.canonical_url) || (f && f.link),
           audience: a ? a.audience : null, type: a ? a.type : 'newsletter', comments: a ? a.comment_count : null,
           reactions: a ? a.reaction_count : null, full,
           excerpt: plain(html || (f && f.desc) || (a && a.description) || '').slice(0, 320) };
}
async function subPosts(env, fresh) {
  const c = subCfg(env);
  return memo('posts', 600, async () => {
    const out = { name: c.name, host: c.host, posts: [], src: {} };
    let feed = [], arch = [];
    if (env.SUBSTACK_FEED) {
      try { const r = await sget(env.SUBSTACK_FEED, env, { accept: 'application/rss+xml, application/xml, text/xml, */*' });
            out.src.feed = r.status; if (r.ok) feed = parseFeed(await r.text()); }
      catch (e) { out.src.feed = String(e); }
    } else out.src.feed = 'not set (optional)';
    try { const r = await sget(`https://${c.host}/api/v1/archive?sort=new&limit=25`, env, { auth: true });
          out.src.archive = r.status; if (r.ok) arch = await r.json(); }
    catch (e) { out.src.archive = String(e); }
    const bySlug = new Map((Array.isArray(arch) ? arch : []).map(p => [p.slug, p])), seen = new Set(), rows = [];
    const login = !!(env.SUBSTACK_SID || env.SUBSTACK_SID_SITE);
    for (const f of feed) { seen.add(f.slug); rows.push(postRow(f, bySlug.get(f.slug), login)); }
    for (const a of bySlug.values()) if (!seen.has(a.slug)) rows.push(postRow(null, a, login));
    rows.sort((x, y) => String(y.date || '').localeCompare(String(x.date || '')));
    FULL = new Map(feed.filter(f => f.slug && f.html).map(f => [f.slug, f]));
    out.posts = rows.slice(0, 30);
    if (!out.posts.length) out.error = `no posts (feed ${out.src.feed}, archive ${out.src.archive})`;
    return out;
  }, fresh);
}
async function subPost(env, slug) {
  if (!/^[a-z0-9-]{1,200}$/i.test(slug || '')) return { error: 'bad slug' };
  const c = subCfg(env);
  if (!FULL.has(slug)) await subPosts(env, !MEMO.has('posts') ? false : true);
  const f = FULL.get(slug);
  let html = (f && f.html) || '', src = f && f.html ? 'feed' : 'none', title = f && f.title, date = f && f.date, url = f && f.link;
  const tried = {};
  if (plain(html).length < 1500) {
    for (const host of [c.host, `${c.sub}.substack.com`]) {
      try { const r = await sget(`https://${host}/api/v1/posts/${slug}`, env, { auth: true }); tried[host] = r.status;
            if (r.ok) { const p = await r.json(); if ((p.body_html || '').length > html.length) { html = p.body_html; src = 'login'; }
                        title = title || p.title; date = date || p.post_date; url = url || p.canonical_url; } }
      catch (e) { tried[host] = String(e); }
      if (plain(html).length >= 1500) break;
    }
  }
  return { slug, title, date, url, html, src, tried, full: plain(html).length > 1500 };
}
function commentRow(x) {
  const reactions = x.reaction_count != null ? x.reaction_count : Object.values(x.reactions || {}).reduce((s, v) => s + (+v || 0), 0);
  return { id: x.id, name: x.name || (x.user && x.user.name) || '', handle: x.handle || '', date: x.date || x.created_at || null,
           body: x.body || '', reactions, writer: !!(x.is_author || x.author_is_admin || (x.metadata && x.metadata.is_author)),
           children: (x.children || []).map(commentRow) };
}
async function subComments(env, id, fresh) {
  if (!/^\d{1,14}$/.test(id || '')) return { error: 'bad id' };
  const c = subCfg(env);
  return memo('c' + id, 300, async () => {
    const q = `/api/v1/post/${id}/comments?all_comments=true&sort=newest_first`;
    const hosts = [c.host, `${c.sub}.substack.com`];
    const tried = {};
    for (let i = 0; i < hosts.length; i++) {
      try { const r = await sget(`https://${hosts[i]}${q}`, env, { auth: true }); tried[hosts[i]] = r.status;
            if (r.ok) { const j = await r.json(); const list = (j.comments || []).map(commentRow);
                        if (list.length || i === hosts.length - 1) return { comments: list, host: hosts[i], tried }; } }
      catch (e) { tried[hosts[i]] = String(e); }
    }
    return { comments: [], tried };
  }, fresh);
}
async function subChat(env, fresh) {
  const c = subCfg(env);
  return memo('chat', 180, async () => {
    const r = await sget(`https://substack.com/api/v1/community/publications/${c.pub}/posts`, env, { auth: true });
    if (!r.ok) return { threads: [], status: r.status, error: r.status === 401 || r.status === 403 ? 'Chat needs a valid SUBSTACK_SID cookie' : r.status === 402 ? 'Chat needs a paid subscription' : 'HTTP ' + r.status };
    const j = await r.json();
    return { status: r.status, threads: (j.threads || []).map(t => {
      const p = t.communityPost || {}, u = t.user || {};
      return { id: p.id, date: p.created_at, body: p.body || '', comments: p.comment_count || 0, reactions: p.reaction_count || 0,
               name: u.name || '', handle: u.handle || '', writer: !!(t.pub_roles && t.pub_roles.role === 'admin'),
               images: (p.mediaAttachments || []).filter(m => m.type === 'image' && m.url).map(m => m.url).slice(0, 4) };
    }) };
  }, fresh);
}
async function subThread(env, id) {
  if (!/^[a-z0-9-]{6,64}$/i.test(id || '')) return { error: 'bad id' };
  return memo('t' + id, 120, async () => {
    const r = await sget(`https://substack.com/api/v1/community/posts/${id}/comments?order=asc&initial=true`, env, { auth: true });
    if (!r.ok) return { replies: [], status: r.status, error: 'HTTP ' + r.status };
    const j = await r.json();
    return { status: r.status, more: !!j.more, replies: (j.replies || []).map(x => {
      const m = x.comment || {}, u = x.user || {};
      return { id: m.id, date: m.created_at, body: m.body || '', reactions: m.reaction_count || 0, name: u.name || '', handle: u.handle || '',
               writer: !!(x.pub_roles && x.pub_roles.role === 'admin'),
               images: (m.mediaAttachments || []).filter(a => a.type === 'image' && a.url).map(a => a.url).slice(0, 4) };
    }) };
  });
}
// Counts and status codes only, no content: shows which parts work.
async function subHealth(env) {
  const c = subCfg(env);
  const out = { name: c.name, host: c.host, pub: c.pub, secrets: { APP_KEY: !!env.APP_KEY, SUBSTACK_FEED: !!env.SUBSTACK_FEED, SUBSTACK_SID: !!env.SUBSTACK_SID, SUBSTACK_SID_SITE: !!env.SUBSTACK_SID_SITE } };
  try { const p = await subPosts(env, true);
        out.posts = { feed: p.src.feed, archive: p.src.archive, count: p.posts.length, full_text: p.posts.filter(x => x.full).length };
        const paid = p.posts.find(x => x.audience === 'only_paid') || p.posts[0];
        if (paid) { const fp = await subPost(env, paid.slug); out.full_post = { title: fp.title, src: fp.src, full: fp.full, words: plain(fp.html).split(' ').length, tried: fp.tried }; }
        const withC = p.posts.find(x => x.id && x.comments > 0);
        if (withC) { const cm = await subComments(env, String(withC.id), true); out.comments = { post_comments: withC.comments, returned: cm.comments.length, tried: cm.tried }; }
        else out.comments = { note: 'no recent post with comments' }; }
  catch (e) { out.posts = { error: String(e) }; }
  try { const ch = await subChat(env, true); out.chat = { status: ch.status, threads: ch.threads.length, error: ch.error }; }
  catch (e) { out.chat = { error: String(e) }; }
  return out;
}
async function substack(req, env, u) {
  if (req.method === 'OPTIONS') return subPreflight(req);
  if (req.method !== 'GET') return subJson(req, { error: 'GET only' }, 405);
  if (!env.APP_KEY) return subJson(req, { error: 'APP_KEY not set in the worker' }, 401);
  if (!sameKey(req.headers.get('X-FMD-Key') || '', env.APP_KEY)) return subJson(req, { error: 'bad key' }, 401);
  const q = u.searchParams;
  try {
    switch (u.pathname) {
      case '/sub/health': return subJson(req, await subHealth(env));
      case '/sub/posts': return subJson(req, await subPosts(env, q.get('fresh') === '1'));
      case '/sub/post': return subJson(req, await subPost(env, q.get('slug')));
      case '/sub/comments': return subJson(req, await subComments(env, q.get('id'), q.get('fresh') === '1'));
      case '/sub/chat': return subJson(req, await subChat(env, q.get('fresh') === '1'));
      case '/sub/thread': return subJson(req, await subThread(env, q.get('id')));
    }
  } catch (e) { return subJson(req, { error: String(e) }, 502); }
  return subJson(req, { error: 'not found' }, 404);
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
    if (u.pathname.startsWith('/sub/')) return substack(req, env, u);
    if (req.method === 'OPTIONS') return cors(new Response(null, { status: 204 }));
    if (req.method !== 'GET') return json({ error: 'GET only' }, 405);
    if (u.pathname === '/health') return json({ ok: true, name: 'fmd-relay', time: new Date().toISOString(), key: !!env.KEY, timer: !!env.GH_TOKEN,
      substack: { key: !!env.APP_KEY, feed: !!env.SUBSTACK_FEED, sid: !!env.SUBSTACK_SID, sid_site: !!env.SUBSTACK_SID_SITE } });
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
