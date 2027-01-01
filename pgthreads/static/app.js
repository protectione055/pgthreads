'use strict';

const $ = (s, r = document) => r.querySelector(s);
const enc = encodeURIComponent;
const COMMIT_MSG = '/COMMIT_MSG';
const MAIL_SET = '@files';      // comments on a mail line, from earlier versions
const BIG_DIFF = 3000;

const S = {
  cfg: null, topics: [], filter: '', topic: null, detail: null,
  act: { threads: [] }, rev: -1, cfRev: -1, pendingCfRev: null,
  topicDirty: null,
  ps: new Map(), route: null, seq: 0, navSeq: 0, openingRef: null,
  tabCounts: {},
  feed: { key: '', items: [], hasMore: false, nextOffset: 0, loading: false, error: null },
  feedSeq: 0, feedTimer: null,
  openThreads: new Set(), sync: null, syncAll: {}, cf: null, list: null,
  fresh: new Set(),     // mails that were new when the open thread was read
  mine: [],             // the threads the user wrote in, on every list
  replyDrafts: new Map(),
};
// The third tab next to the lists: what concerns the user, wherever it is.
const YOU = 'you';

// ------------------------------------------------------------ helpers

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'checked' || k === 'value' || k === 'disabled' || k === 'selected' || k === 'hidden') e[k] = v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  put(e, kids);
  return e;
}

// Like Node.append, but takes nested arrays and skips null and false.
function put(parent, ...kids) {
  for (const k of kids.flat(Infinity)) {
    if (k == null || k === false) continue;
    parent.appendChild(k.nodeType ? k : document.createTextNode(String(k)));
  }
  return parent;
}

const ls = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
};

async function api(path, body) {
  const opt = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {};
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({ error: r.statusText }));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

function toast(msg, bad) {
  const t = h('div', { class: 'toast' + (bad ? ' bad' : '') }, msg);
  // inside an open dialog, or the dialog's top layer would cover it
  (document.querySelector('dialog[open]') || document.body).append(t);
  setTimeout(() => t.remove(), bad ? 9000 : 3000);
}

async function run(fn) {
  try { await fn(); } catch (e) { toast(String(e.message || e), true); }
}

function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + 'm ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ago';
  if (s < 86400 * 30) return Math.floor(s / 86400) + 'd ago';
  return new Date(ts * 1000).toISOString().slice(0, 10);
}

function me() { return (S.cfg && S.cfg.me) || { name: '', email: '' }; }
function myEmails() {
  const s = (me().email || '').trim();
  return s ? s.split(/[\s,;]+/).filter(Boolean) : [];
}
function currentUser() { return (S.cfg && S.cfg.user) || null; }
function mail() {
  return (S.cfg && S.cfg.mail) || {
    signed_in: false, provider: '', provider_label: '', email: '', name: '',
    configs: {
      outlook: { configured: false, client_id: '' },
      gmail_oauth: { configured: false, client_id: '', has_secret: false },
      gmail_smtp: { configured: true },
    },
  };
}
function outlook() {
  return (S.cfg && S.cfg.outlook) || { configured: false, client_id: '', signed_in: false, email: '', name: '' };
}

// "3 hours ago", for the lines that say how fresh something is
function agoLong(ts) {
  const s = Date.now() / 1000 - ts;
  const say = (n, unit) => n + ' ' + unit + (n === 1 ? '' : 's') + ' ago';
  if (s < 90) return 'just now';
  if (s < 3600) return say(Math.round(s / 60), 'minute');
  if (s < 86400) return say(Math.round(s / 3600), 'hour');
  return say(Math.round(s / 86400), 'day');
}
function mcpUrl() { return location.origin + '/mcp'; }

async function copyText(text, note) {
  try {
    await navigator.clipboard.writeText(text);
    note.textContent = ' Copied.';
  } catch (e) {
    note.textContent = ' Copy failed, select the text instead.';
  }
}

// A small, safe Markdown renderer: everything is escaped first.
function md(src) {
  const esc = s => s.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const inline = s => {
    const codes = [];
    let o = esc(s).replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return '\u0001' + (codes.length - 1) + '\u0001'; });
    o = o.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    o = o.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    o = o.replace(/(^|[\s(（:：,，;；])(https?:\/\/[^\s<)）,，;；]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
    return o.replace(/\u0001(\d+)\u0001/g, (_, i) => '<code>' + codes[+i] + '</code>');
  };
  const lines = String(src || '').replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let i = 0;
  const isBlock = l => /^(#{1,6} |```|\s*[-*] |\s*\d+[.)] |> |\|)/.test(l);
  while (i < lines.length) {
    const l = lines[i];
    if (l.startsWith('```')) {
      const buf = [];
      i++;
      while (i < lines.length && !lines[i].startsWith('```')) buf.push(lines[i++]);
      i++;
      out.push('<pre><code>' + esc(buf.join('\n')) + '</code></pre>');
    } else if (/^#{1,6} /.test(l)) {
      const n = Math.min(l.match(/^#+/)[0].length + 1, 5);
      out.push(`<h${n}>${inline(l.replace(/^#+ /, ''))}</h${n}>`);
      i++;
    } else if (/^\s*([-*]|\d+[.)]) /.test(l)) {
      const ordered = /^\s*\d/.test(l);
      const items = [];
      while (i < lines.length && (/^\s*([-*]|\d+[.)]) /.test(lines[i]) || (/^\s+\S/.test(lines[i]) && items.length))) {
        const m = lines[i].match(/^(\s*)([-*]|\d+[.)]) (.*)$/);
        if (m) items.push({ pad: Math.floor(m[1].length / 2), text: m[3] });
        else items[items.length - 1].text += '\n' + lines[i].trim();
        i++;
      }
      const tag = ordered ? 'ol' : 'ul';
      out.push(`<${tag}>` + items.map(it => `<li style="margin-left:${it.pad * 18}px">${inline(it.text).replace(/\n/g, '<br>')}</li>`).join('') + `</${tag}>`);
    } else if (l.startsWith('> ')) {
      const buf = [];
      while (i < lines.length && lines[i].startsWith('>')) buf.push(lines[i++].replace(/^> ?/, ''));
      out.push('<blockquote>' + buf.map(inline).join('<br>') + '</blockquote>');
    } else if (l.startsWith('|')) {
      const rows = [];
      while (i < lines.length && lines[i].startsWith('|')) rows.push(lines[i++]);
      const cells = r => r.replace(/^\||\|\s*$/g, '').split('|').map(c => c.trim());
      const sep = rows.length > 1 && /^\|[\s:|-]+\|?\s*$/.test(rows[1]);
      let t = '<table>';
      rows.forEach((r, k) => {
        if (sep && k === 1) return;
        const tag = sep && k === 0 ? 'th' : 'td';
        t += '<tr>' + cells(r).map(c => `<${tag}>${inline(c)}</${tag}>`).join('') + '</tr>';
      });
      out.push(t + '</table>');
    } else if (l.trim() === '') {
      i++;
    } else {
      const buf = [];
      while (i < lines.length && lines[i].trim() !== '' && !(buf.length && isBlock(lines[i]))) buf.push(lines[i++]);
      out.push('<p>' + buf.map(inline).join('<br>') + '</p>');
    }
  }
  const d = h('div', { class: 'md' });
  d.innerHTML = out.join('');
  return d;
}

// ------------------------------------------------------------- routing

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, '');
  const cut = raw.indexOf('?');
  const parts = (cut < 0 ? raw : raw.slice(0, cut)).split('/').map(decodeURIComponent);
  return {
    topic: parts[0] === 't' && parts[1] ? parts[1] : null,
    tab: TABS[parts[2]] ? parts[2] : 'thread',
    params: new URLSearchParams(cut < 0 ? '' : raw.slice(cut + 1)),
  };
}

function href(topic, tab, params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v != null && v !== '') q.set(k, v);
  const qs = q.toString();
  return '#/t/' + enc(topic) + '/' + (tab || 'thread') + (qs ? '?' + qs : '');
}

function go(topic, tab, params) {
  const target = href(topic, tab, params);
  if (location.hash === target) route();
  else location.hash = target;
}

async function route() {
  const nav = ++S.navSeq;
  const r = parseHash();
  S.route = r;
  if (!r.topic) {
    S.topic = null;
    S.topicDirty = null;
    S.detail = null;
    S.fresh = new Set();
    renderSidebar();
    renderHome();
    return;
  }
  if (S.topic !== r.topic || !S.detail) {
    if (S.topic !== r.topic) { S.fresh = new Set(); S.topicDirty = null; }
    S.topic = r.topic;
    S.detail = null;
    S.ps.clear();
    renderSidebar();
    $('#main').replaceChildren(h('div', { class: 'empty' }, 'Loading…'));
    try {
      const [d, a] = await Promise.all([
        api('/api/topic?name=' + enc(r.topic)), api('/api/activity?topic=' + enc(r.topic))]);
      if (S.topic !== r.topic || nav !== S.navSeq) return;
      S.detail = d;
      S.act = a;
      markSeen(d);
    } catch (e) {
      if (S.topic !== r.topic || nav !== S.navSeq) return;
      $('#main').replaceChildren(h('div', { class: 'error' }, String(e.message || e)));
      return;
    }
  }
  renderSidebar();
  await renderTopic(false);
  findCf(r.topic);
}

// The CommitFest entry of the thread just opened: one question to the
// archive, asked once a day at most.  The page does not wait for it.
function findCf(topic) {
  const d = S.detail;
  if (!d || d.cf_asked || (S.sync && S.sync.offline)) return;
  d.cf_asked = true;
  api('/api/cf/lookup', { topic }).then(async cf => {
    if (S.topic !== topic || !S.detail) return;
    const changed = JSON.stringify(cf) !== JSON.stringify(S.detail.cf);
    S.detail.cf = cf;
    if (!changed) return;
    // an entry that is Committed also sets the thread aside: read it again
    const ok = await syncActivity(true);
    if (ok && !hasDraft()) await renderTopic(true, true);
  }).catch(() => { d.cf_asked = false; });
}

// Opening a thread tells the server that its mail was seen, so the list stops
// calling it new.  The mails themselves keep their "new" tag for as long as
// the thread stays open.
function markSeen(d) {
  for (const m of d.messages) if (m.new) S.fresh.add(m.msgid);
  if (!d.messages.length) return;
  const last = Math.max(...d.messages.map(m => m.ts));
  if (d.seen != null && d.seen >= last) return;
  d.seen = last;
  api('/api/seen', { topic: d.name, ts: last }).then(() => {
    const rows = S.topics.concat(S.mine, S.feed.items).filter(t => t.name === d.name && t.new);
    if (rows.length) {
      for (const row of rows) row.new = 0;
      if (S.tabCounts) {
        for (const lst of d.lists || []) {
          if (S.tabCounts[lst] > 0) S.tabCounts[lst]--;
        }
        if (S.mine.some(t => t.name === d.name) && S.tabCounts[YOU] > 0) S.tabCounts[YOU]--;
      }
      renderLists();
      renderSidebar();
    }
  }).catch(() => { /* a convenience: the thread is shown all the same */ });
}

let topicsSeq = 0;

async function loadTopics() {
  const reqList = S.list;
  const seq = ++topicsSeq;
  try {
    const mine = me().email ? api('/api/topics?mine=1') : Promise.resolve([]);
    let topics, mineRows;
    if (reqList === YOU) topics = mineRows = await mine;
    else [topics, mineRows] = await Promise.all([api('/api/topics?list=' + enc(reqList)), mine]);
    if (seq !== topicsSeq || reqList !== S.list) return false;
    S.topics = topics;
    S.mine = mineRows;
    renderLists();
    return true;
  } catch (e) {
    if (seq === topicsSeq && reqList === S.list) toast(String(e.message || e), true);
    return false;
  }
}

// Total threads with new mail across tabs (used in browser tab title).
const alerts = () => {
  if (S.tabCounts && S.tabCounts[YOU] != null) return S.tabCounts[YOU];
  return S.mine.filter(t => !t.mark && t.new).length;
};

function mergeLocalIntoFeed() {
  if (!S.feed.items.length) return;
  const byName = new Map();
  for (const t of S.topics.concat(S.mine)) byName.set(t.name, t);
  let changed = false;
  S.feed.items = S.feed.items.map(it => {
    const hit = byName.get(it.name);
    if (hit) { changed = true; return hit; }
    return it;
  }).filter(it => !it.mark);
  if (changed) renderSidebar();
}

async function syncActivity(autoRefresh) {
  if (!S.topic) return false;
  const topic = S.topic;
  const [d, a] = await Promise.all([
    api('/api/topic?name=' + enc(topic)), api('/api/activity?topic=' + enc(topic))]);
  if (S.topic !== topic) return false;
  if (autoRefresh && hasDraft()) {
    $('#refresh-pill').hidden = false;
    return false;
  }
  // Patch sets can change under us: new mail, or a patch an agent submitted.
  if (!S.detail || JSON.stringify(S.detail.sets) !== JSON.stringify(d.sets)) S.ps.clear();
  S.detail = d;
  S.act = a;
  markSeen(d);
  const loaded = await loadTopics();
  if (loaded) S.rev = a.rev;
  renderSidebar();
  return loaded;
}

async function afterWrite(autoRefresh) {
  const ok = await syncActivity(autoRefresh);
  if (autoRefresh && !ok) return false;
  const rendered = await renderTopic(true, autoRefresh);
  if (!rendered && autoRefresh) $('#refresh-pill').hidden = false;
  return ok && rendered;
}

async function reloadTopic() {
  S.detail = null;
  S.ps.clear();
  await loadTopics();
  await route();
}

function hasDraft() {
  for (const t of document.querySelectorAll('#main textarea')) if (t.value.trim()) return true;
  return false;
}

const topicSig = () => JSON.stringify(S.topics.find(t => t.name === S.topic) || null);

async function poll() {
  if (document.hidden) return;
  let r;
  try { r = await api('/api/rev'); } catch (e) { return; }
  // the server was upgraded under this page: its script no longer fits
  if (r.version && S.cfg.version && r.version !== S.cfg.version) { location.reload(); return; }
  takeStatus(r);
  renderLists();
  renderSync();
  const cfMoved = r.cf_rev != null && r.cf_rev !== S.cfRev;
  if (r.rev === S.rev && !cfMoved) return;
  // rev is "<comments>.<mail cache>".  While the list is syncing the second
  // part moves all the time, so only redraw an open bug when its own row,
  // its comments, or CommitFest data changed.
  const commentsMoved = String(r.rev).split('.')[0] !== String(S.rev).split('.')[0];
  const prevTopic = S.topic;
  const before = topicSig();
  const loaded = await loadTopics();
  if (!loaded) return;
  mergeLocalIntoFeed();
  renderSidebar();
  if (S.topic !== prevTopic) return;
  if (S.topic && S.detail) {
    if (!commentsMoved && !cfMoved && S.topicDirty !== S.topic && before === topicSig()) {
      S.rev = r.rev;
      if (r.cf_rev != null) S.cfRev = r.cf_rev;
      return;
    }
    S.topicDirty = S.topic;
    // Do not redraw under someone who is typing; offer a refresh instead.
    if (hasDraft()) {
      S.pendingCfRev = r.cf_rev != null ? r.cf_rev : S.cfRev;
      $('#refresh-pill').hidden = false;
      return;
    }
    const updated = await afterWrite(true);
    if (!updated) {
      if (r.cf_rev != null) S.pendingCfRev = r.cf_rev;
      return;
    }
    S.topicDirty = null;
    if (r.cf_rev != null) S.cfRev = r.cf_rev;
    S.pendingCfRev = null;
  } else {
    S.topicDirty = null;
    S.rev = r.rev;
    if (r.cf_rev != null) S.cfRev = r.cf_rev;
    S.pendingCfRev = null;
    if (!S.topic) renderHome();
  }
}

// ---------------------------------------------------------------- sync

// "you" spans the lists: it shows the one that is syncing or failed, else
// the one that was synced longest ago.
function syncOf(all) {
  if (S.list !== YOU) return all[S.list];
  const sts = Object.values(all), at = st => Math.max(st.synced_at || 0, st.checked_at || 0);
  return sts.find(st => st.state === 'syncing') || sts.find(st => st.error) ||
    sts.slice().sort((a, b) => at(a) - at(b))[0];
}

function takeStatus(r) {
  S.syncAll = r.sync;
  S.sync = syncOf(r.sync);
  S.cf = r.cf;
  if (r.tab_counts) S.tabCounts = r.tab_counts;
}

function syncText() {
  const st = S.sync;
  if (!st) return null;
  if (st.state === 'syncing') {
    return { cls: '', text: st.phase === 'patches' ? 'Fetching patches… ' + st.done + ' of ' + st.total + ' threads'
        : st.phase === 'threads' ? 'Loading threads… ' + st.done + ' of ' + st.total
          : 'Syncing…' };
  }
  const at = Math.max(st.synced_at || 0, st.checked_at || 0);
  const part = at && (st.synced_at || 0) < (st.checked_at || 0);
  if (st.error) {
    return { cls: 'bad', text: 'Sync failed: ' + st.error + '.' };
  }
  if (st.offline) return { cls: '', text: 'Offline: showing the cache only.' };
  if (at) return { cls: part ? 'part' : '', text: part ? 'Sync incomplete. Click Sync to continue.' : 'Up to date.' };
  return { cls: '', text: 'Not synced yet. Click Sync to read ' + st.list + '.' };
}

function renderSync() {
  const box = $('#sync');
  if (S.cfg && S.cfg.auto_sync) {
    box.hidden = true;
    renderCf();
    const home = $('#home-sync');
    if (home) home.replaceWith(homeSync());
    return;
  }
  const t = syncText();
  box.hidden = !t;
  if (!t) return;
  const busy = S.sync.state === 'syncing';
  box.className = 'sync ' + t.cls;
  box.title = '';
  box.replaceChildren(h('span', { class: 'grow' }, t.text),
    S.sync.offline ? null : h('button', { disabled: busy, title: 'Read new mail on ' + (S.list === YOU ? 'all lists' : S.list) + ' from ' + S.cfg.archive + ' now', onclick: () => run(async () => {
      for (const name of S.list === YOU ? S.cfg.lists : [S.list]) S.syncAll = await api('/api/sync', { list: name });
      S.sync = syncOf(S.syncAll);
      S.sync.state = 'syncing';
      renderSync();
      schedulePoll(500);
    }) }, busy ? 'Syncing' : 'Sync'));
  renderCf();
  const home = $('#home-sync');
  if (home) home.replaceWith(homeSync());
}

function homeSync() {
  if (S.cfg && S.cfg.auto_sync) return h('div', { id: 'home-sync' });
  const st = S.sync;
  const t = syncText();
  if (!t || !st || (st.state !== 'syncing' && !st.error && t.cls !== 'part')) return h('div', { id: 'home-sync' });
  return h('div', { id: 'home-sync', class: t.cls === 'bad' ? 'error' : 'banner' }, t.text,
    t.cls === 'bad' ? ' Check the network, then click Sync.' : null);
}

// The CommitFest index: which entry belongs to which thread.
function renderCf() {
  const box = $('#cf');
  const st = S.cf;
  if (S.cfg.archive === 'pg.ddx.io') {
    // CommitFest lookups run silently in the background on pg.ddx.io.
    box.hidden = true;
    return;
  }
  box.hidden = !st;
  if (!st) return;
  const busy = st.state === 'syncing';
  let text;
  if (busy) text = st.total ? 'Reading CommitFest entries… ' + st.done + ' of ' + st.total : 'Reading the CommitFest…';
  else if (st.error) text = 'CommitFest: ' + st.error;
  else if (st.indexed < st.entries) text = 'CommitFest: ' + st.indexed + ' of ' + st.entries + ' entries read. Click Sync to go on.';
  else if (st.synced_at) text = 'CommitFest: ' + st.entries + ' entries';
  else text = 'CommitFest entries are shown only when a mail links to one.';
  box.className = 'sync cf' + (st.error ? ' bad' : '');
  box.replaceChildren(h('span', { class: 'grow' }, text),
    st.offline ? null : h('button', { disabled: busy,
      title: 'Read the open CommitFest from commitfest.postgresql.org, to find the entry of every thread. ' +
        'The first time reads one page per entry, about 650 pages and 12 minutes; after that only new entries.',
      onclick: () => run(async () => { S.cf = await api('/api/cf/sync', {}); renderCf(); }) },
    busy ? 'Syncing' : st.entries ? 'Sync' : 'Build index'));
}

// ------------------------------------------------------------- sidebar

function renderMe() {
  const m = mail();
  const u = currentUser();
  const btn = $('#me');
  btn.replaceChildren();
  if (u) {
    put(btn,
      m.signed_in ? h('span', { class: 'acct-dot', title: 'Sending mailbox: ' + m.email + ' (' + (m.provider_label || m.provider) + ')' }) : null,
      u.username);
    btn.title = 'Account settings (' + u.username + ')' + (m.signed_in ? ' · Sending via ' + m.email : '');
  } else if (m.signed_in && m.email) {
    put(btn, h('span', { class: 'acct-dot', title: 'Sending mailbox: ' + (m.provider_label || m.provider) }), m.email);
    btn.title = 'Account & email settings';
  } else {
    put(btn, 'Account & email');
    btn.title = 'Manage registered filter emails and sending mailbox';
  }
}

async function refreshAccountState() {
  const cfg = await api('/api/config');
  S.cfg.me = cfg.me;
  S.cfg.mail = cfg.mail;
  S.cfg.outlook = cfg.outlook;
  S.cfg.user = cfg.user;
  renderMe();
  await loadTopics();
  if (useRemoteFeed()) loadFeed(true);
  else renderSidebar();
  if (!S.topic) renderHome();
  if (S.topic && S.detail && !hasDraft()) await afterWrite();
  else if (S.topic && S.detail) updateComposerOutlookUI();
}

function svgIcon(kind, size = 18) {
  const NS = 'http://www.w3.org/2000/svg';
  const el = (tag, attrs) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    return n;
  };
  if (kind === 'google') {
    const s = el('svg', { width: size, height: size, viewBox: '0 0 24 24', 'aria-hidden': 'true' });
    s.append(
      el('path', { fill: '#4285F4', d: 'M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z' }),
      el('path', { fill: '#34A853', d: 'M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z' }),
      el('path', { fill: '#FBBC05', d: 'M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l3.66-2.84z' }),
      el('path', { fill: '#EA4335', d: 'M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z' })
    );
    return s;
  }
  if (kind === 'microsoft') {
    const s = el('svg', { width: size, height: size, viewBox: '0 0 21 21', 'aria-hidden': 'true' });
    s.append(
      el('rect', { x: 1, y: 1, width: 9, height: 9, fill: '#F25022' }),
      el('rect', { x: 11, y: 1, width: 9, height: 9, fill: '#7FBA00' }),
      el('rect', { x: 1, y: 11, width: 9, height: 9, fill: '#00A4EF' }),
      el('rect', { x: 11, y: 11, width: 9, height: 9, fill: '#FFB900' })
    );
    return s;
  }
  if (kind === 'key') {
    const s = el('svg', { width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' });
    s.append(
      el('circle', { cx: 7.5, cy: 15.5, r: 4.5 }),
      el('path', { d: 'm21 2-9.6 9.6' }),
      el('path', { d: 'm15.5 7.5 3 3L22 7l-3-3' })
    );
    return s;
  }
  if (kind === 'sliders') {
    const s = el('svg', { width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' });
    s.append(
      el('line', { x1: 4, y1: 7, x2: 20, y2: 7 }),
      el('circle', { cx: 9, cy: 7, r: 2 }),
      el('line', { x1: 4, y1: 17, x2: 20, y2: 17 }),
      el('circle', { cx: 15, cy: 17, r: 2 })
    );
    return s;
  }
  const s = el('svg', { width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '2', 'stroke-linecap': 'round', 'aria-hidden': 'true' });
  s.append(el('path', { d: 'M18 6 6 18M6 6l12 12' }));
  return s;
}

function meDialog(after, opts = {}) {
  const m = mail();
  const u = currentUser();
  const cfgs = m.configs || {};
  const gOauthCfg = cfgs.gmail_oauth || { configured: false, client_id: '', has_secret: false };
  const olCfg = cfgs.outlook || { configured: false, client_id: '' };

  const section = opts.section || 'identity';
  const switching = !!opts.switching;
  const view = opts.view || 'choose'; // 'choose' | 'gmail_oauth' | 'gmail_smtp' | 'outlook'

  const reopen = (nextOpts = {}) => meDialog(after, {
    section: nextOpts.section != null ? nextOpts.section : section,
    switching: nextOpts.switching != null ? nextOpts.switching : switching,
    view: nextOpts.view != null ? nextOpts.view : view,
  });

  const dlg = $('#dlg');
  const closeDlg = () => dlg.close();
  const gmailRedirectUri = location.origin + '/api/mail/gmail/callback';
  const outlookRedirectUri = location.origin + '/api/mail/outlook/callback';
  const openOAuth = provider => {
    const w = window.open('/api/mail/login?provider=' + provider, 'pgthreads_mail_oauth', 'width=540,height=680');
    if (!w) location.href = '/api/mail/login?provider=' + provider;
  };

  // ---- Header
  const topBar = h('div', { class: 'acct-top' },
    h('h3', null, 'Account'),
    h('button', { class: 'acct-close', title: 'Close', 'aria-label': 'Close', onclick: closeDlg }, svgIcon('close', 16)));

  const userBar = (S.cfg && S.cfg.auth_required && u)
    ? h('div', { class: 'acct-user' },
      h('span', { class: 'avatar' }, (u.username[0] || 'U').toUpperCase()),
      h('span', null, u.username),
      h('button', { class: 'acct-signout', onclick: () => run(async () => {
        await api('/api/auth/logout', {});
        location.reload();
      }) }, 'Sign out'))
    : null;

  const myList = myEmails();
  const nav = h('div', { class: 'acct-nav' },
    h('button', {
      class: section === 'identity' ? 'active' : '',
      onclick: () => reopen({ section: 'identity' }),
    }, 'My emails', myList.length ? h('span', { class: 'acct-count' }, String(myList.length)) : null),
    h('button', {
      class: section === 'sending' ? 'active' : '',
      onclick: () => reopen({ section: 'sending', view: 'choose', switching: false }),
    }, m.signed_in ? h('span', { class: 'acct-dot' }) : null, 'Sending'));

  // ---- Section 1: Registered filter emails
  const addInp = h('input', {
    type: 'email', value: '',
    placeholder: 'you@example.com',
    autocomplete: 'email',
  });
  const saveEmails = async (list) => {
    S.cfg.me = await api('/api/me', { email: list.join(', ') });
    renderMe();
    await loadTopics();
    if (useRemoteFeed()) loadFeed(true);
    else renderSidebar();
    if (!S.topic) renderHome();
    if (S.topic && S.detail) await afterWrite();
    if (after) await after();
    reopen({ section: 'identity' });
  };
  const doAddEmail = () => run(async () => {
    const raw = addInp.value.trim();
    if (!raw) return;
    const extras = raw.split(/[\s,;]+/).map(x => x.trim().toLowerCase()).filter(Boolean);
    const merged = Array.from(new Set(myList.concat(extras)));
    await saveEmails(merged);
  });
  addInp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); doAddEmail(); } });

  const chips = myList.length
    ? h('div', { class: 'email-chips' }, ...myList.map(addr =>
      h('span', { class: 'email-chip' },
        addr,
        h('button', {
          title: 'Remove ' + addr,
          onclick: () => run(() => saveEmails(myList.filter(x => x !== addr))),
        }, '×'))))
    : null;

  const identityPanel = h('div', { class: 'acct-body' },
    h('p', { class: 'acct-lead' }, 'Addresses you post from, used to highlight your threads.'),
    chips,
    h('div', { class: 'acct-add-row' },
      addInp,
      h('button', { class: 'primary', onclick: doAddEmail }, 'Add')),
    me().name ? h('div', { class: 'acct-foot-note' }, 'Recognized name: ', h('b', null, me().name)) : null);

  // ---- Section 2: Sending Mailbox
  let sendingPanel = null;
  if (!m.signed_in || switching) {
    if (view === 'choose') {
      const gmailRow = h('div', { class: 'provider-row' },
        h('button', {
          class: 'provider-btn',
          onclick: () => {
            if (gOauthCfg.configured) openOAuth('gmail_oauth');
            else reopen({ section: 'sending', view: 'gmail_oauth', switching: true });
          },
        }, svgIcon('google', 18), 'Continue with Gmail', h('span', { class: 'provider-chev' }, '›')),
        gOauthCfg.configured ? h('button', {
          class: 'provider-cfg',
          title: 'Edit Gmail OAuth credentials',
          'aria-label': 'Edit Gmail OAuth credentials',
          onclick: () => reopen({ section: 'sending', view: 'gmail_oauth', switching: true }),
        }, svgIcon('sliders', 15)) : null);

      const outlookRow = h('div', { class: 'provider-row' },
        h('button', {
          class: 'provider-btn',
          onclick: () => {
            if (olCfg.configured) openOAuth('outlook');
            else reopen({ section: 'sending', view: 'outlook', switching: true });
          },
        }, svgIcon('microsoft', 17), 'Continue with Outlook', h('span', { class: 'provider-chev' }, '›')),
        olCfg.configured ? h('button', {
          class: 'provider-cfg',
          title: 'Edit Outlook Client ID',
          'aria-label': 'Edit Outlook Client ID',
          onclick: () => reopen({ section: 'sending', view: 'outlook', switching: true }),
        }, svgIcon('sliders', 15)) : null);

      sendingPanel = h('div', { class: 'acct-body' },
        switching ? h('div', { class: 'acct-subhead' },
          h('button', { class: 'acct-back', onclick: () => reopen({ section: 'sending', switching: false, view: 'choose' }) }, '← Back'),
          h('span', { class: 'acct-subhead-title' }, 'Switch mailbox'))
          : h('p', { class: 'acct-lead' }, 'Connect a mailbox to send replies.'),
        h('div', { class: 'provider-stack' }, gmailRow, outlookRow),
        h('div', { class: 'acct-or' }, 'or'),
        h('button', {
          class: 'provider-btn subtle',
          onclick: () => reopen({ section: 'sending', view: 'gmail_smtp', switching: true }),
        }, svgIcon('key', 15), 'Gmail App Password'));
    } else if (view === 'gmail_oauth') {
      const gCid = h('input', {
        type: 'text', value: gOauthCfg.client_id || '',
        placeholder: 'xxxx.apps.googleusercontent.com',
        autocomplete: 'off', spellcheck: 'false',
      });
      const gSec = h('input', {
        type: 'password', value: '',
        placeholder: gOauthCfg.has_secret ? 'Saved — leave blank to keep' : 'GOCSPX-...',
        autocomplete: 'off', spellcheck: 'false',
      });
      const onSubmit = e => {
        e.preventDefault();
        run(async () => {
          const cid = gCid.value.trim();
          const sec = gSec.value.trim();
          if (!cid) { gCid.focus(); throw new Error('Enter your Google OAuth Client ID.'); }
          if (!sec && !gOauthCfg.has_secret) { gSec.focus(); throw new Error('Enter your Google OAuth Client Secret.'); }
          S.cfg.mail = await api('/api/mail/config', {
            provider: 'gmail_oauth',
            client_id: cid,
            client_secret: sec || undefined,
          });
          openOAuth('gmail_oauth');
        });
      };
      sendingPanel = h('div', { class: 'acct-body' },
        h('div', { class: 'acct-subhead' },
          h('button', { class: 'acct-back', onclick: () => reopen({ section: 'sending', view: 'choose' }) }, '← Back'),
          h('span', { class: 'acct-subhead-title' }, svgIcon('google', 16), 'Gmail')),
        h('form', { class: 'acct-form', onsubmit: onSubmit },
          h('label', { class: 'acct-field' }, 'Client ID', gCid),
          h('label', { class: 'acct-field' }, 'Client Secret', gSec),
          h('button', { class: 'primary acct-submit', type: 'submit' }, 'Continue with Google')),
        h('details', { class: 'acct-help' },
          h('summary', null, 'Setup guide ▾'),
          h('ol', null,
            h('li', null, 'Enable ', h('a', { href: 'https://console.cloud.google.com/apis/library/gmail.googleapis.com', target: '_blank', rel: 'noopener noreferrer' }, 'Gmail API'), ' and add yourself as a test user.'),
            h('li', null, 'Create a Web OAuth client with redirect URI ', h('code', null, gmailRedirectUri)),
            h('li', null, 'Paste Client ID & Secret above.'))));
    } else if (view === 'gmail_smtp') {
      const sEmail = h('input', {
        type: 'email', value: (m.provider === 'gmail_smtp' ? m.email : '') || '',
        placeholder: 'you@gmail.com', autocomplete: 'email',
      });
      const sPass = h('input', {
        type: 'password', value: '',
        placeholder: '16-character App Password', autocomplete: 'off',
      });
      const sName = h('input', {
        type: 'text', value: (m.provider === 'gmail_smtp' ? m.name : '') || me().name || '',
        placeholder: 'Optional',
      });
      const onSubmit = e => {
        e.preventDefault();
        run(async () => {
          const out = await api('/api/mail/gmail/smtp', {
            email: sEmail.value.trim(),
            app_password: sPass.value,
            name: sName.value.trim(),
          });
          S.cfg.mail = out.mail;
          await refreshAccountState();
          toast('Connected ' + out.mail.email + '.');
          reopen({ section: 'sending', switching: false, view: 'choose' });
        });
      };
      sendingPanel = h('div', { class: 'acct-body' },
        h('div', { class: 'acct-subhead' },
          h('button', { class: 'acct-back', onclick: () => reopen({ section: 'sending', view: 'choose' }) }, '← Back'),
          h('span', { class: 'acct-subhead-title' }, svgIcon('google', 16), 'Gmail App Password')),
        h('form', { class: 'acct-form', onsubmit: onSubmit },
          h('label', { class: 'acct-field' }, 'Gmail address', sEmail),
          h('label', { class: 'acct-field' }, 'App Password', sPass),
          h('label', { class: 'acct-field' }, 'Display name', sName),
          h('button', { class: 'primary acct-submit', type: 'submit' }, 'Connect')),
        h('details', { class: 'acct-help' },
          h('summary', null, 'Where to get an App Password ▾'),
          h('ol', null,
            h('li', null, 'Turn on 2-Step Verification on your Google Account.'),
            h('li', null, 'Generate a password at ', h('a', { href: 'https://myaccount.google.com/apppasswords', target: '_blank', rel: 'noopener noreferrer' }, 'Google App Passwords'), '.'))));
    } else {
      const cidInput = h('input', {
        type: 'text', value: olCfg.client_id || '',
        placeholder: '00000000-0000-0000-0000-000000000000',
        autocomplete: 'off', spellcheck: 'false',
      });
      const onSubmit = e => {
        e.preventDefault();
        run(async () => {
          const cid = cidInput.value.trim();
          if (!cid) { cidInput.focus(); throw new Error('Enter your Microsoft App Client ID.'); }
          if (cid !== (olCfg.client_id || '')) {
            S.cfg.mail = await api('/api/mail/config', { provider: 'outlook', client_id: cid });
          }
          openOAuth('outlook');
        });
      };
      sendingPanel = h('div', { class: 'acct-body' },
        h('div', { class: 'acct-subhead' },
          h('button', { class: 'acct-back', onclick: () => reopen({ section: 'sending', view: 'choose' }) }, '← Back'),
          h('span', { class: 'acct-subhead-title' }, svgIcon('microsoft', 15), 'Outlook')),
        h('form', { class: 'acct-form', onsubmit: onSubmit },
          h('label', { class: 'acct-field' }, 'Application (client) ID', cidInput),
          h('button', { class: 'primary acct-submit', type: 'submit' }, 'Continue with Microsoft')),
        h('details', { class: 'acct-help' },
          h('summary', null, 'Setup guide ▾'),
          h('ol', null,
            h('li', null, 'Open ', h('a', { href: 'https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade', target: '_blank', rel: 'noopener noreferrer' }, 'Azure App Registrations'), ' → New registration (Personal Microsoft accounts).'),
            h('li', null, 'Add Mobile/desktop redirect URI ', h('code', null, outlookRedirectUri)),
            h('li', null, 'Copy the Application (client) ID above.'))));
    }
  } else {
    const alreadyInFilter = myList.includes((m.email || '').toLowerCase());
    const provIcon = m.provider === 'outlook' ? svgIcon('microsoft', 20) : svgIcon('google', 20);
    sendingPanel = h('div', { class: 'acct-body' },
      h('div', { class: 'acct-connected' },
        provIcon,
        h('div', { class: 'acct-connected-info' },
          h('div', { class: 'acct-connected-email' }, m.email || 'Connected'),
          h('div', { class: 'acct-connected-meta' },
            h('span', { class: 'acct-dot', style: 'margin-right:0' }),
            m.provider_label || m.provider,
            m.name ? ' · ' + m.name : null))),
      h('div', { class: 'acct-connected-acts' },
        h('button', { onclick: () => reopen({ section: 'sending', switching: true, view: 'choose' }) }, 'Switch'),
        h('button', { class: 'danger', onclick: () => run(async () => {
          S.cfg.mail = await api('/api/mail/logout', {});
          renderMe();
          updateComposerOutlookUI();
          reopen({ section: 'sending', switching: false, view: 'choose' });
        }) }, 'Disconnect')),
      !alreadyInFilter && m.email ? h('button', {
        class: 'acct-also',
        onclick: () => run(async () => {
          await saveEmails(Array.from(new Set(myList.concat([m.email.toLowerCase()]))));
          toast('Added ' + m.email + ' to My emails.');
        }),
      }, '+ Also add ' + m.email + ' to My emails') : null);
  }

  dlg.className = 'acct-dlg';
  dlg.replaceChildren(...[topBar, userBar, nav, section === 'identity' ? identityPanel : sendingPanel].filter(Boolean));
  dlg.onclick = e => { if (e.target === dlg) dlg.close(); };
  if (!dlg.open) dlg.showModal();
  return dlg;
}

async function readNow(ref, row, list, pin = false) {
  if (row && row.classList.contains('busy')) return;
  if (row) row.classList.add('busy');
  const nav = ++S.navSeq;
  try {
    const out = await api('/api/open', { ref, list, pin });
    await loadTopics();
    mergeLocalIntoFeed();
    renderSidebar();
    if (nav === S.navSeq) go(out.topic);
  } catch (e) {
    if (nav === S.navSeq) toast(String(e.message || e), true);
    if (row) row.classList.remove('busy');
  }
}

function parseArchiveRef(raw) {
  const bugsHere = S.list === 'pgsql-bugs' || (S.list === YOU && S.cfg.lists.includes('pgsql-bugs'));
  const num = bugsHere ? raw.match(/^(?:bug\s*)?#?\s*(\d{3,7})$/i) : null;
  const isRef = !!(num || raw.includes('/message-id/') || /^<?[^\s<>@]+@[^\s<>@]+>?$/.test(raw));
  return { num, isRef };
}

async function openArchiveRef(raw, num) {
  if (S.openingRef) return;
  const nav = ++S.navSeq;
  S.openingRef = raw;
  renderSidebar();
  try {
    const out = await api('/api/open', { ref: raw, list: num ? 'pgsql-bugs' : S.list === YOU ? undefined : S.list });
    if ($('#q').value.trim() === raw) {
      $('#q').value = '';
      S.filter = '';
    }
    await loadTopics();
    if (nav === S.navSeq) go(out.topic);
  } finally {
    S.openingRef = null;
    renderSidebar();
  }
}

function feedParams() {
  const raw = $('#q').value.trim();
  const patch = $('#only-patches').checked;
  const mine = S.list === YOU || $('#only-mine').checked;
  const list = S.list === YOU ? '' : S.list;
  return { raw, patch, mine, list, key: JSON.stringify({ list, raw, patch, mine }) };
}

function useRemoteFeed() {
  if (!S.cfg || S.cfg.archive !== 'pg.ddx.io' || (S.sync && S.sync.offline)) return false;
  if (S.list === YOU && !me().email) return false;
  if ($('#only-noreply').checked || $('#only-new').checked || $('#only-aside').checked) return false;
  const raw = $('#q').value.trim();
  if (raw && parseArchiveRef(raw).isRef) return false;
  return true;
}

function resetFeed() {
  clearTimeout(S.feedTimer);
  S.feedTimer = null;
  S.feedSeq++;
  S.feed = { key: '', items: [], hasMore: false, nextOffset: 0, loading: false, error: null };
}

async function loadFeed(reset = true) {
  clearTimeout(S.feedTimer);
  S.feedTimer = null;
  if (!useRemoteFeed()) { renderSidebar(); return; }
  const p = feedParams();
  if (reset) {
    S.feed = { key: p.key, items: [], hasMore: false, nextOffset: 0, loading: true, error: null };
  } else {
    if (S.feed.loading || !S.feed.hasMore || S.feed.key !== p.key) return;
    S.feed.loading = true;
    S.feed.error = null;
  }
  const seq = ++S.feedSeq;
  renderSidebar();
  try {
    const q = new URLSearchParams();
    if (p.list) q.set('list', p.list);
    if (p.raw) q.set('q', p.raw);
    if (p.patch) q.set('patch', '1');
    if (p.mine) q.set('mine', '1');
    q.set('offset', String(S.feed.nextOffset));
    q.set('limit', '40');
    const out = await api('/api/feed?' + q.toString());
    if (seq !== S.feedSeq) return;
    const incoming = out.items || [];
    if (reset) {
      S.feed.items = incoming;
    } else {
      const seen = new Set(S.feed.items.map(t => t.name));
      for (const it of incoming) {
        if (!seen.has(it.name)) { seen.add(it.name); S.feed.items.push(it); }
      }
    }
    S.feed.hasMore = !!out.has_more;
    S.feed.nextOffset = out.next_offset || 0;
    S.feed.loading = false;
  } catch (e) {
    if (seq !== S.feedSeq) return;
    S.feed.loading = false;
    S.feed.error = String(e.message || e);
  }
  renderSidebar();
}

function scheduleFeed(delay = 350) {
  clearTimeout(S.feedTimer);
  S.feedTimer = null;
  if (!useRemoteFeed()) { renderSidebar(); return; }
  S.feedTimer = setTimeout(() => loadFeed(true), delay);
}

function renderLists() {
  const n = alerts();
  const tabCount = name => {
    if (name === YOU && !me().email) return 0;
    if (S.tabCounts && S.tabCounts[name] != null) return S.tabCounts[name];
    return name === YOU ? n : 0;
  };
  $('#lists').replaceChildren(...S.cfg.lists.concat(YOU).map(name => {
    const cnt = tabCount(name);
    return h('button', {
      class: name === S.list ? 'on' : '',
      title: name !== YOU ? 'Show ' + name + (cnt ? ' (' + cnt + ' with new mail)' : '')
        : 'The threads you wrote in or reviewed, on every list' +
          (cnt ? '. ' + cnt + (cnt === 1 ? ' has' : ' have') + ' mail you have not seen.' : ''),
      onclick: () => run(async () => {
        if (name === S.list) return;
        S.list = name;
        S.topics = [];
        resetFeed();
        ls.set('pgthreads.list', name);
        S.sync = syncOf(S.syncAll);
        renderLists();
        renderSync();
        renderSidebar();
        await loadTopics();
        if (useRemoteFeed()) loadFeed(true);
        else renderSidebar();
        if (!S.topic) renderHome();
      }),
    }, name.replace(/^pgsql-/, ''), cnt ? h('span', { class: 'tab-dot', 'aria-label': cnt + ' new' }) : null);
  }));
  $('#lists').hidden = false;
  const totalNew = Object.values(S.tabCounts || {}).reduce((a, b) => a + b, 0) || n;
  document.title = (totalNew ? '(' + totalNew + ') ' : '') + 'pgthreads';
}

function renderSidebar() {
  if (S.list === YOU && !me().email) {
    $('#aside-count').textContent = '';
    $('#new-count').textContent = '';
    $('#topics').replaceChildren(h('div', { class: 'empty' },
      'Add your email to see the threads you wrote in. ',
      h('button', { class: 'link', onclick: () => meDialog() }, 'Add your email')));
    return;
  }
  const noReply = $('#only-noreply').checked, patches = $('#only-patches').checked, mine = $('#only-mine').checked;
  const aside = $('#only-aside').checked, fresh = $('#only-new').checked;
  const f = S.filter;
  // threads set aside as ignored or committed leave the list; one box shows
  // them, and only them
  const nAside = S.topics.filter(t => t.mark).length;
  $('#aside-count').textContent = nAside ? ' (' + nAside + ')' : '';
  const nNew = S.topics.filter(t => !t.mark && t.new).length;
  $('#new-count').textContent = nNew ? ' (' + nNew + ')' : '';
  const raw = $('#q').value.trim();
  const { num, isRef } = parseArchiveRef(raw);
  const showOpenRef = isRef && !(num && S.topics.some(t => t.bug === +num[1]));
  const remoteMode = useRemoteFeed();
  let listRows;
  if (remoteMode) {
    listRows = S.feed.items;
  } else {
    listRows = S.topics.filter(t => !!t.mark === aside &&
      (!noReply || t.replies === 0) && (!patches || t.has_patches) && (!mine || t.mine) && (!fresh || t.new) &&
      (!f || [t.name, t.title, t.subject, t.reporter || ''].join(' ').toLowerCase().includes(f)));
    if (S.list === YOU) listRows.sort((a, b) => !!b.new - !!a.new || b.mtime - a.mtime);
  }
  const box = $('#topics');
  box.replaceChildren(...listRows.slice(0, 500).map(t => {
    const subject = t.title ? t.subject.replace(/^BUG #\d+:\s*/, '') : t.subject;
    // a thread that was not loaded yet: one click loads it now
    const attrs = t.pending ? {
      class: 'topic pending', href: '#', title: t.remote ? 'Click to load this thread.' : 'Not loaded yet. Click to load.',
      onclick: e => { e.preventDefault(); readNow(t.ref, e.currentTarget, t.list, !!t.remote); },
    } : { class: 'topic' + (t.name === S.topic ? ' on' : '') + (t.new ? ' fresh' : ''), href: href(t.name) };
    return h('a', attrs,
      h('div', { class: 'n' }, t.title || subject,
        t.pending && !t.remote ? h('span', { class: 'badge' }, 'not loaded') : null,
        t.new ? h('span', { class: 'badge new', title: t.mine
          ? 'Mail from others since you last wrote in this thread or opened it'
          : 'Mail since you last opened this thread' }, t.new + ' new') : null,
        t.mark ? h('span', { class: 'badge mark-' + t.mark,
          title: t.mark_auto ? 'Its CommitFest entry is Committed' : 'You set it aside' }, t.mark) : null,
        t.has_patches ? h('span', { class: 'badge patch', title: 'has a patch' }, 'patch') : null,
        t.cf && t.cf.length ? h('span', { class: 'badge cf', title: 'CommitFest entry #' + t.cf.join(', #') }, 'CF') : null,
        t.mine && S.list !== YOU ? h('span', { class: 'badge mine', title: 'you wrote in or reviewed this thread' }, 'you') : null,
        t.open_threads ? h('span', { class: 'badge open', title: 'open comment threads' }, t.open_threads) : null),
      t.title ? h('div', { class: 's' }, subject) : null,
      h('div', { class: 'm' }, (S.list === YOU ? t.list.replace(/^pgsql-/, '') + ' · ' : '') + (t.reporter || t.last_author) +
        (t.replies == null ? '' : ' · ' + (t.replies ? t.replies + (t.replies === 1 ? ' reply' : ' replies') : 'no replies')) +
        (t.mtime ? ' · ' + ago(t.mtime) : '')));
  }));
  const loading = remoteMode && (S.feed.loading || !!S.feedTimer);
  // A Message-ID or archive link in the search box can be fetched; on
  // pgsql-bugs a bug number too.
  if (showOpenRef) {
    const fetching = S.openingRef === raw;
    box.prepend(h('button', {
      class: 'open-ref',
      disabled: !!S.openingRef,
      onclick: () => run(() => openArchiveRef(raw, num)),
    }, fetching ? (num ? 'Fetching BUG #' + num[1] + '…' : 'Fetching…')
      : (num ? 'Open BUG #' + num[1] + ' from the archive (Enter)' : 'Open this thread from the archive (Enter)')));
  }
  if (!listRows.length && !showOpenRef) {
    put(box, h('div', { class: 'empty' }, loading ? 'Loading…'
      : remoteMode && S.feed.error ? S.feed.error
      : (mine || S.list === YOU) && !me().email ? ['Add your email to see the threads you wrote in. ',
        h('button', { class: 'link', onclick: () => meDialog() }, 'Add it')]
      : !remoteMode && !S.topics.length ? 'No threads yet.'
      : aside && !nAside ? 'Nothing is set aside. Open a thread and use Ignore or Mark committed to take it out of the list.'
      : 'Nothing matches.'));
  } else if (remoteMode && S.feed.loading) {
    put(box, h('div', { class: 'dim older' }, 'Loading more…'));
  } else if (remoteMode && S.feed.error) {
    put(box, h('div', { class: 'error' }, S.feed.error));
  } else if (listRows.length > 500) {
    put(box, h('div', { class: 'dim' }, (listRows.length - 500) + ' more, narrow the search.'));
  }
}

// ---------------------------------------------------------------- home

function renderHome() {
  ++S.seq;
  $('#main').replaceChildren(h('div', { class: 'home' },
    h('h1', { class: 'title' }, 'pgthreads'),
    h('p', { class: 'subject' }, S.list === YOU ? (me().email
      ? 'Threads you wrote in or reviewed, on all lists.' +
        (alerts() ? ' ' + alerts() + (alerts() === 1 ? ' has' : ' have') + ' mail you have not seen.' : '')
      : 'Add your email, top right, to see the threads you wrote in or reviewed.')
      : 'Threads on ' + S.list + '.'),
    homeSync(),
    md('1. **Pick a thread** on the left: bug reports on `bugs`, patches and discussions on `hackers`. ' +
       'Search keywords directly, or paste an archive link or bug number.\n' +
       '2. **Read & quote like GitHub.** Select any text in a mail and click **Quote** (or press `r`) to quote it into the reply editor at the bottom. Comment on patch lines on the **Patches** tab and import them into the same reply.\n' +
       '3. **Send via personal Outlook.** Sign in with your Outlook account at the top right, check the 72-character guide line, preview the exact headers and plain-text body, and send.'),
    h('div', { class: 'section-title' }, 'Let an agent help'),
    md('Connect any MCP client once:\n\n```\nclaude mcp add --transport http pgthreads ' + mcpUrl() + '\n```\n\n' +
       'Then ask it, for example: `review the newest patch of bug 19780 in pgthreads`, or ' +
       '`write a fix for bug 19780 and submit it to pgthreads`. What it writes shows up here by itself. ' +
       'Its comments go into a mail only when you pick them.')));
}

// --------------------------------------------------------------- topic

async function renderTopic(keepScroll, autoRefresh) {
  const d = S.detail, r = S.route;
  if (!d) return false;
  const seq = ++S.seq;
  const y = window.scrollY;
  const tabs = [['thread', 'Thread', d.messages.length], ['patches', 'Patches', d.sets.length]];
  const body = h('div');
  const root = h('div', null,
    h('div', { class: 'bar' },
      h('div', { class: 'grow' },
        h('h1', { class: 'title' }, d.title || d.subject),
        d.title ? h('p', { class: 'subject' }, d.subject.replace(/^BUG #\d+:\s*/, '')) : null,
        h('p', { class: 'statusline dim' }, (d.bug ? 'Reported by ' : 'Started by ') + d.reporter + ' · ' + d.lists.join(', ') + ' · ',
          h('a', { href: d.url, target: '_blank', rel: 'noopener noreferrer' }, 'thread in the archive'),
          d.fetched_at ? h('span', { title: new Date(d.fetched_at * 1000).toLocaleString() }, ' · read ' + agoLong(d.fetched_at)) : null),
        d.cf.map(e => h('p', { class: 'statusline cfline' },
          h('a', { href: e.url, target: '_blank', rel: 'noopener noreferrer' }, 'CommitFest #' + e.id + (e.name ? ' ' + e.name : '')),
          e.status ? h('span', { class: 'tag ' + (/commit/i.test(e.status) ? 'ok' : /wait|reject|withdraw|return/i.test(e.status) ? 'warn' : '') }, e.status) : null,
          e.cf ? h('span', { class: 'dim' }, e.cf) : null,
          e.via === 'mail' && !e.name ? h('span', { class: 'dim' }, 'linked from a mail') : null,
          e.via === 'title' ? h('span', { class: 'dim', title: 'The archive has not tied this entry to the thread yet; it has the same title' }, 'matched by title') : null))),
      markButtons(d),
      S.sync && S.sync.offline ? null : h('button', { title: 'Read this thread from ' + S.cfg.archive + ' again', onclick: e => run(async () => {
        e.target.disabled = true;
        try { await api('/api/sync', { topic: d.name }); } finally { e.target.disabled = false; }
        await reloadTopic();
        toast('Thread is up to date.');
      }) }, 'Refresh thread')),
    h('nav', { class: 'tabs' }, tabs.map(([id, label, n]) => h('a', {
      class: id === r.tab ? 'on' : '', href: href(d.name, id),
    }, label, n ? h('span', { class: 'badge' }, n) : null))),
    body);
  try {
    await TABS[r.tab](body);
  } catch (e) {
    body.replaceChildren(h('div', { class: 'error' }, String(e.message || e)));
  }
  if (seq !== S.seq) return false;
  if (autoRefresh && hasDraft()) {
    $('#refresh-pill').hidden = false;
    return false;
  }
  $('#refresh-pill').hidden = true;
  $('#main').replaceChildren(root);
  const tid = r.params.get('thread');
  const mail = r.params.get('mail');
  const compose = r.params.get('compose');
  if (keepScroll) window.scrollTo(0, y);
  else if (compose && document.getElementById('reply-composer')) {
    const el = document.getElementById('reply-composer');
    el.scrollIntoView({ block: 'start' });
    const ta = el.querySelector('textarea');
    if (ta) ta.focus();
  }
  else if (mail && document.getElementById('mail-' + mail)) document.getElementById('mail-' + mail).scrollIntoView({ block: 'start' });
  else if (tid && $('#thread-' + CSS.escape(tid))) {
    const el = $('#thread-' + CSS.escape(tid));
    const file = el.closest('.file');
    if (file) file.classList.remove('closed');
    el.classList.remove('closed');
    el.classList.add('flash');
    el.scrollIntoView({ block: 'center' });
    setTimeout(() => el.classList.remove('flash'), 2500);
  } else window.scrollTo(0, 0);
  return true;
}

// Take a thread out of the list, or put it back.  A note for yourself: the
// mailing list hears nothing of it.
function markButtons(d) {
  const set = mark => run(async () => {
    await api('/api/mark', { topic: d.name, mark });
    d.mark = mark;
    await loadTopics();
    renderSidebar();
    await renderTopic(true);
    if (mark) toast('Set aside as ' + mark + '. Find it under "set aside" on the left.');
  });
  if (d.mark) {
    return [h('span', { class: 'tag mark-' + d.mark,
      title: d.mark_auto ? 'Its CommitFest entry is Committed, so it left your list by itself' : '' },
    'set aside: ' + d.mark + (d.mark_auto ? ' in the CommitFest' : '')),
      h('button', { title: 'Put this thread back into the list', onclick: () => set(null) }, 'Put back')];
  }
  return [
    h('button', { title: 'Not for you: take this thread out of your list', onclick: () => set('ignored') }, 'Ignore'),
    h('button', { title: 'The fix went in: take this thread out of your list', onclick: () => set('committed') }, 'Mark committed')];
}

// -------------------------------------------------------------- thread

function linkify(text) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(/https?:\/\/[^\s<>"')\]]+/g)) {
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(h('a', { href: m[0], target: '_blank', rel: 'noopener noreferrer' }, m[0]));
    last = m.index + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

// Mail text as it was written, with runs of quoted lines folded away.
function mailBody(text) {
  const lines = text.split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const quoted = /^\s*>/.test(lines[i]);
    const part = [];
    while (i < lines.length && /^\s*>/.test(lines[i]) === quoted) part.push(lines[i++]);
    if (quoted) {
      out.push(h('details', { class: 'quote' },
        h('summary', null, part.length + (part.length === 1 ? ' quoted line' : ' quoted lines')),
        h('pre', null, linkify(part.join('\n')))));
    } else if (part.join('').trim()) {
      out.push(h('pre', { class: 'mailtext' }, linkify(part.join('\n').replace(/^\n+|\n+$/g, ''))));
    }
  }
  return out;
}

const MAX_ATTACHMENTS = 10;
const MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024;

function fmtBytes(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / (1024 * 1024)).toFixed(2) + ' MB';
}

function readFileBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => {
      const s = String(r.result || '');
      const idx = s.indexOf(',');
      resolve(idx >= 0 ? s.slice(idx + 1) : s);
    };
    r.onerror = () => reject(new Error('Could not read ' + file.name));
    r.readAsDataURL(file);
  });
}

function getReplyDraft(topic, d) {
  let dr = S.replyDrafts.get(topic);
  if (!dr) {
    const saved = ls.get('pgthreads.reply.' + topic);
    if (saved) {
      try {
        const parsed = JSON.parse(saved);
        dr = {
          replyN: parsed.replyN || (d.messages.length ? d.messages[d.messages.length - 1].n : 1),
          to: parsed.to || '',
          cc: parsed.cc || '',
          subject: parsed.subject || '',
          inReplyTo: parsed.inReplyTo || '',
          references: Array.isArray(parsed.references) ? parsed.references : [],
          body: parsed.body || '',
          commentIds: new Set(Array.isArray(parsed.commentIds) ? parsed.commentIds : []),
          attachments: Array.isArray(parsed.attachments) ? parsed.attachments : [],
          quotedMailN: parsed.quotedMailN || null,
          headersLoadedFor: parsed.headersLoadedFor || null,
        };
      } catch (e) { /* ignore corrupt draft */ }
    }
  }
  if (!dr) {
    const last = d.messages[d.messages.length - 1];
    dr = {
      replyN: last ? last.n : 1,
      to: '', cc: '', subject: '', inReplyTo: '', references: [],
      body: '', commentIds: new Set(), attachments: [], quotedMailN: null, headersLoadedFor: null,
    };
  }
  if (!Array.isArray(dr.attachments)) dr.attachments = [];
  S.replyDrafts.set(topic, dr);
  return dr;
}

function saveReplyDraft(topic, dr) {
  const atts = Array.isArray(dr.attachments) ? dr.attachments : [];
  if (!dr.body.trim() && !dr.commentIds.size && !atts.length) {
    ls.set('pgthreads.reply.' + topic, null);
    return;
  }
  const base = {
    replyN: dr.replyN, to: dr.to, cc: dr.cc, subject: dr.subject,
    inReplyTo: dr.inReplyTo, references: dr.references,
    body: dr.body, commentIds: [...dr.commentIds],
    attachments: atts,
    quotedMailN: dr.quotedMailN, headersLoadedFor: dr.headersLoadedFor,
  };
  try {
    localStorage.setItem('pgthreads.reply.' + topic, JSON.stringify(base));
  } catch (e) {
    // If localStorage quota is full, still persist the text draft without attachments.
    base.attachments = [];
    ls.set('pgthreads.reply.' + topic, JSON.stringify(base));
  }
}

function clearReplyDraft(topic, dr) {
  dr.body = '';
  dr.commentIds.clear();
  dr.attachments = [];
  dr.quotedMailN = null;
  ls.set('pgthreads.reply.' + topic, null);
}

// Wrap prose paragraphs to maxLen (default 72) while preserving quoted lines,
// indented code/diff lines, and long URLs.  Only called when the user clicks
// the manual Wrap 72 button.
function wrapPgText(text, maxLen = 72) {
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let para = [];
  const flush = () => {
    if (!para.length) return;
    const words = para.join(' ').trim().split(/\s+/);
    let cur = '';
    for (const w of words) {
      if (!cur) cur = w;
      else if (cur.length + 1 + w.length <= maxLen) cur += ' ' + w;
      else { out.push(cur); cur = w; }
    }
    if (cur) out.push(cur);
    para = [];
  };
  for (const line of lines) {
    const keepRaw = !line.trim() || /^\s*>/.test(line) || /^(\s{2,}|\t)/.test(line) ||
      /^[+-]{3}\s/.test(line) || /^@@\s/.test(line) || /^https?:\/\/\S+$/.test(line.trim());
    if (keepRaw) {
      flush();
      out.push(line);
    } else {
      para.push(line.trim());
    }
  }
  flush();
  return out.join('\n');
}

function countLongProseLines(text, limit = 78) {
  let n = 0;
  for (const line of String(text || '').split('\n')) {
    if (line.length <= limit) continue;
    if (/^\s*>/.test(line) || /^(\s{2,}|\t)/.test(line) || /https?:\/\//.test(line)) continue;
    n++;
  }
  return n;
}

let activeComposer = null;

function updateComposerOutlookUI() {
  if (activeComposer && activeComposer.refreshOutlook) activeComposer.refreshOutlook();
}

function formatQuotedBlock(mail, rawText, includeAttribution) {
  const cleaned = String(rawText || '').replace(/\r\n/g, '\n').replace(/^\n+|\n+$/g, '');
  const quoted = cleaned.split('\n').map(l => (l.trim() ? '> ' + l : '>')).join('\n');
  if (!includeAttribution) return quoted;
  return 'On ' + mail.date + ' UTC, ' + mail.name + ' wrote:\n' + quoted;
}

function quoteIntoComposer(mail, text) {
  if (!activeComposer || !S.detail) return;
  const cleaned = String(text || '').trim();
  if (!cleaned) return;
  activeComposer.insertQuote(mail, cleaned);
}

let quotePop = null;

function hideQuotePop() {
  if (quotePop) quotePop.hidden = true;
}

function selectedMailQuote() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
  const text = sel.toString().trim();
  if (!text) return null;
  const range = sel.getRangeAt(0);
  const node = range.commonAncestorContainer.nodeType === 1
    ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
  if (!node) return null;
  const mailBodyEl = node.closest('.mail-body');
  if (!mailBodyEl) return null;
  const mailEl = mailBodyEl.closest('.mail');
  if (!mailEl || !mailEl.dataset.mailN || !S.detail) return null;
  const n = +mailEl.dataset.mailN;
  const mail = S.detail.messages.find(m => m.n === n);
  if (!mail) return null;
  return { mail, text, rect: range.getBoundingClientRect() };
}

function updateQuotePop() {
  const hit = selectedMailQuote();
  if (!hit || !activeComposer) { hideQuotePop(); return; }
  if (!quotePop) {
    quotePop = h('button', {
      id: 'quote-pop', class: 'quote-pop', hidden: true,
      title: 'Quote selected text into the reply editor (shortcut: r)',
      onmousedown: e => e.preventDefault(),
      onclick: () => {
        const cur = selectedMailQuote();
        hideQuotePop();
        if (cur) {
          quoteIntoComposer(cur.mail, cur.text);
          const sel = window.getSelection();
          if (sel) sel.removeAllRanges();
        }
      },
    }, '❝ Quote');
    document.body.append(quotePop);
  }
  const r = hit.rect;
  const top = Math.max(50, r.top - 36);
  const left = Math.max(12, Math.min(r.left + r.width / 2 - 42, window.innerWidth - 110));
  quotePop.style.top = top + 'px';
  quotePop.style.left = left + 'px';
  quotePop.hidden = false;
}

function renderReplyComposer(d) {
  const topic = d.name;
  const dr = getReplyDraft(topic, d);
  const unsentCount = S.act.threads.reduce((n, t) => n + t.comments.filter(c => c.sent_at == null).length, 0);

  const replySel = h('select', { title: 'Which message in this thread you are replying to (sets In-Reply-To & References)' },
    d.messages.map(m => h('option', { value: String(m.n) }, '#' + m.n + ' · ' + m.name + ' (' + m.date.slice(0, 10) + ')')));
  replySel.value = String(dr.replyN);

  const toInp = h('input', { type: 'text', value: dr.to, placeholder: 'recipient@example.org' });
  const ccInp = h('input', { type: 'text', value: dr.cc, placeholder: 'pgsql-hackers@lists.postgresql.org' });
  const subjInp = h('input', { type: 'text', value: dr.subject, placeholder: 'Re: ' + d.subject });
  const ta = h('textarea', {
    class: 'composer-ta',
    placeholder: 'Write your plain-text reply here…\nTip: select any text in a mail above and click Quote (or press r). The vertical line marks column 72.',
    spellcheck: 'true',
  });
  ta.value = dr.body;

  const cursorInfo = h('span');
  const patchInfo = h('span');
  const outlookSlot = h('span', { class: 'name-row' });

  const updateMeta = () => {
    const val = ta.value;
    const pos = ta.selectionStart || 0;
    const before = val.slice(0, pos);
    const lineNo = before.split('\n').length;
    const col = pos - before.lastIndexOf('\n') - 1;
    const lines = val.split('\n');
    const curLineLen = (lines[lineNo - 1] || '').length;
    const maxLen = lines.reduce((m, l) => Math.max(m, l.length), 0);
    cursorInfo.className = curLineLen > 72 ? 'warn' : '';
    cursorInfo.textContent = 'Ln ' + lineNo + ', Col ' + col + ' (line: ' + curLineLen + '/72 · max: ' + maxLen + ')';
    patchInfo.textContent = dr.commentIds.size
      ? '· ' + dr.commentIds.size + ' patch ' + (dr.commentIds.size === 1 ? 'comment' : 'comments') + ' attached'
      : '';
  };

  const syncFromInputs = () => {
    dr.to = toInp.value;
    dr.cc = ccInp.value;
    dr.subject = subjInp.value;
    dr.body = ta.value;
    saveReplyDraft(topic, dr);
    updateMeta();
  };

  const loadHeadersFor = async (mailN, force) => {
    dr.replyN = +mailN;
    replySel.value = String(mailN);
    if (!force && dr.headersLoadedFor === +mailN && (dr.to || dr.subject)) return;
    try {
      const hdrs = await api('/api/reply_headers?topic=' + enc(topic) + '&mail=' + enc(mailN));
      dr.to = (hdrs.to || []).join(', ');
      dr.cc = (hdrs.cc || []).join(', ');
      dr.subject = hdrs.subject || '';
      dr.inReplyTo = hdrs.in_reply_to || '';
      dr.references = hdrs.references || [];
      dr.headersLoadedFor = +mailN;
      toInp.value = dr.to;
      ccInp.value = dr.cc;
      subjInp.value = dr.subject;
      saveReplyDraft(topic, dr);
    } catch (e) {
      toast(String(e.message || e), true);
    }
  };

  replySel.addEventListener('change', () => loadHeadersFor(+replySel.value, true));
  for (const inp of [toInp, ccInp, subjInp]) inp.addEventListener('input', syncFromInputs);
  ta.addEventListener('input', syncFromInputs);
  ta.addEventListener('keyup', updateMeta);
  ta.addEventListener('click', updateMeta);

  const insertTextAtCursor = snippet => {
    const start = ta.selectionStart != null ? ta.selectionStart : ta.value.length;
    const end = ta.selectionEnd != null ? ta.selectionEnd : ta.value.length;
    const before = ta.value.slice(0, start);
    const after = ta.value.slice(end);
    const lead = before && !before.endsWith('\n\n') ? (before.endsWith('\n') ? '\n' : '\n\n') : '';
    const trail = '\n\n';
    ta.value = before + lead + snippet + trail + after;
    const nextPos = (before + lead + snippet + trail).length;
    ta.selectionStart = ta.selectionEnd = nextPos;
    syncFromInputs();
    ta.focus();
  };

  const refreshOutlook = () => {
    const m = mail();
    outlookSlot.replaceChildren();
    if (m.signed_in && m.email) {
      put(outlookSlot,
        h('span', { class: 'acct-dot' }),
        h('span', { class: 'dim' }, 'From: '),
        h('span', { class: 'mono' }, m.email),
        m.provider_label ? h('span', { class: 'provider-badge' }, m.provider_label) : null);
    } else {
      put(outlookSlot, h('button', { class: 'link', onclick: () => meDialog(null, { section: 'sending' }) }, 'Configure sending mailbox'));
    }
  };
  refreshOutlook();

  const importBtn = d.sets.length ? h('button', {
    title: 'Pick unsent patch diff comments and insert them with diff context into this reply',
    onclick: () => run(() => importCommentsDialog(topic, d.default_set, (text, cids, replyN) => {
      for (const id of cids) dr.commentIds.add(id);
      if (replyN && !dr.body.trim()) loadHeadersFor(replyN, true);
      insertTextAtCursor(text);
    })),
  }, 'Import patch comments', unsentCount ? h('span', { class: 'badge' }, unsentCount) : null) : null;

  const wrapBtn = h('button', {
    title: 'Manually wrap prose paragraphs to 72 characters (keeps quotes, indented code and URLs intact)',
    onclick: () => {
      const s = ta.selectionStart, e = ta.selectionEnd;
      if (s != null && e != null && e > s) {
        const wrapped = wrapPgText(ta.value.slice(s, e), 72);
        ta.value = ta.value.slice(0, s) + wrapped + ta.value.slice(e);
        ta.selectionStart = s;
        ta.selectionEnd = s + wrapped.length;
      } else {
        ta.value = wrapPgText(ta.value, 72);
      }
      syncFromInputs();
      toast('Wrapped prose lines to 72 characters.');
    },
  }, 'Wrap 72');

  const attList = h('div', { class: 'att-list' });
  const renderAttachments = () => {
    attList.replaceChildren();
    attList.hidden = !dr.attachments.length;
    for (let i = 0; i < dr.attachments.length; i++) {
      const a = dr.attachments[i];
      attList.append(h('span', { class: 'att-chip' },
        a.name,
        h('span', { class: 'att-size' }, fmtBytes(a.size)),
        h('button', {
          type: 'button',
          title: 'Remove ' + a.name,
          onclick: () => {
            dr.attachments.splice(i, 1);
            saveReplyDraft(topic, dr);
            renderAttachments();
          },
        }, '×')));
    }
  };
  renderAttachments();

  const addFiles = async (fileList) => {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    let total = dr.attachments.reduce((s, a) => s + (a.size || 0), 0);
    for (const f of files) {
      if (dr.attachments.length >= MAX_ATTACHMENTS) {
        throw new Error('At most ' + MAX_ATTACHMENTS + ' attachments per email.');
      }
      if (total + f.size > MAX_ATTACHMENT_BYTES) {
        throw new Error('Attachments exceed the 3 MB total size limit (' + fmtBytes(total + f.size) + ').');
      }
      const b64 = await readFileBase64(f);
      dr.attachments.push({
        name: f.name,
        size: f.size,
        type: f.type || '',
        data_b64: b64,
      });
      total += f.size;
    }
    saveReplyDraft(topic, dr);
    renderAttachments();
  };

  const fileInp = h('input', {
    type: 'file', multiple: true, hidden: true,
    onchange: () => run(async () => {
      try { await addFiles(fileInp.files); }
      finally { fileInp.value = ''; }
    }),
  });
  const attachBtn = h('button', {
    type: 'button',
    title: 'Attach patches, logs, or files (up to 3 MB total)',
    onclick: () => fileInp.click(),
  }, 'Attach files');

  const clearBtn = h('button', {
    onclick: () => {
      if ((ta.value.trim() || dr.attachments.length) && !confirm('Clear this reply draft?')) return;
      clearReplyDraft(topic, dr);
      ta.value = '';
      renderAttachments();
      updateMeta();
    },
  }, 'Clear');

  const sendBtn = h('button', {
    class: 'primary',
    onclick: () => run(async () => {
      if (!mail().signed_in) {
        toast('Configure a sending mailbox (Gmail or Outlook) in Account settings first.', true);
        meDialog(null, { section: 'sending' });
        return;
      }
      if (!ta.value.trim()) { ta.focus(); throw new Error('Write a reply before sending.'); }
      if (!dr.inReplyTo) await loadHeadersFor(dr.replyN, true);
      syncFromInputs();
      confirmSendDialog(topic, d, dr, async () => {
        clearReplyDraft(topic, dr);
        ta.value = '';
        renderAttachments();
        updateMeta();
        await afterWrite();
      });
    }),
  }, 'Send email');

  const box = h('div', { class: 'composer', id: 'reply-composer' },
    h('div', { class: 'composer-head' },
      h('span', { class: 'avatar' }, ((mail().name || me().name || (currentUser() && currentUser().username) || mail().email || 'Y')[0] || 'Y').toUpperCase()),
      h('b', null, 'Reply to thread'),
      h('span', { class: 'dim' }, 'Replying to'),
      replySel),
    h('div', { class: 'composer-headers' },
      h('label', null, 'To'), toInp,
      h('label', null, 'Cc'), ccInp,
      h('label', null, 'Subject'), subjInp),
    h('div', { class: 'composer-body' },
      ta,
      h('div', { class: 'composer-meta' }, cursorInfo, patchInfo)),
    attList,
    fileInp,
    h('div', { class: 'composer-foot' },
      attachBtn, importBtn, wrapBtn, clearBtn,
      h('span', { class: 'grow' }),
      outlookSlot,
      sendBtn));

  box.addEventListener('dragover', e => { e.preventDefault(); box.classList.add('drag-over'); });
  box.addEventListener('dragleave', e => { if (!box.contains(e.relatedTarget)) box.classList.remove('drag-over'); });
  box.addEventListener('drop', e => {
    e.preventDefault();
    box.classList.remove('drag-over');
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      run(() => addFiles(e.dataTransfer.files));
    }
  });

  activeComposer = {
    topic,
    refreshOutlook,
    focusReplyTo(mail) {
      loadHeadersFor(mail.n, true);
      box.scrollIntoView({ behavior: 'smooth', block: 'center' });
      ta.focus();
    },
    insertQuote(mail, text) {
      const same = dr.quotedMailN === mail.n && !!ta.value.trim();
      if (dr.replyN !== mail.n && !ta.value.trim()) loadHeadersFor(mail.n, true);
      else if (dr.replyN !== mail.n) loadHeadersFor(mail.n, true);
      dr.quotedMailN = mail.n;
      const block = formatQuotedBlock(mail, text, !same);
      insertTextAtCursor(block);
      box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    },
  };

  updateMeta();
  if (!dr.headersLoadedFor || (!dr.to && !dr.subject)) loadHeadersFor(dr.replyN, false);
  return box;
}

function tabThread(body) {
  activeComposer = null;
  hideQuotePop();
  const d = S.detail, topic = d.name;
  // comments on mail lines were possible in earlier versions; keep showing them
  const onMail = S.act.threads.filter(t => t.set_id === MAIL_SET);
  const loose = S.act.threads.filter(t => !t.set_id && !t.file);
  const fresh = d.messages.filter(m => S.fresh.has(m.msgid));
  if (fresh.length) put(body, h('div', { class: 'banner fresh' },
    fresh.length + (fresh.length === 1 ? ' new mail' : ' new mails') + ' since you last looked or wrote. ',
    h('a', { href: href(topic, 'thread', { mail: fresh[0].n }) }, 'Go to the first')));
  const timeline = h('div', { class: 'mail-timeline' });
  for (const m of d.messages) {
    const mine = onMail.filter(t => t.file === m.file);
    put(timeline, h('div', {
      class: 'mail' + (m.mine ? ' mine' : '') + (S.fresh.has(m.msgid) ? ' fresh' : ''),
      id: 'mail-' + m.n, 'data-mail-n': String(m.n),
    },
      h('div', { class: 'mail-head' },
        h('span', { class: 'avatar' }, (m.name[0] || '?').toUpperCase()),
        h('b', null, m.name),
        m.mine ? h('span', { class: 'tag ok' }, 'you') : null,
        S.fresh.has(m.msgid) ? h('span', { class: 'tag new' }, 'new') : null,
        m.reply_to ? h('a', { class: 'dim replyto', href: href(topic, 'thread', { mail: m.reply_to }),
          title: 'The mail this one answers' }, '↳ #' + m.reply_to + ' ' + S.detail.messages[m.reply_to - 1].name) : null,
        m.n === 1 && S.detail.bug ? h('span', { class: 'tag' }, 'report') : null,
        h('span', { class: 'dim', title: m.date + ' UTC' }, ago(m.ts)),
        h('span', { class: 'grow' }),
        h('button', {
          class: 'mail-act', title: 'Quote this mail into the reply editor',
          onclick: () => {
            const unquoted = m.body.split('\n').filter(l => !/^\s*>/.test(l)).join('\n').trim() || m.body.trim();
            quoteIntoComposer(m, unquoted);
          },
        }, 'Quote'),
        h('button', {
          class: 'mail-act', title: 'Reply to mail #' + m.n,
          onclick: () => { if (activeComposer) activeComposer.focusReplyTo(m); },
        }, 'Reply'),
        h('a', { href: m.url, target: '_blank', rel: 'noopener noreferrer', class: 'dim' }, '#' + m.n + ' in archive')),
      m.attachments.length ? h('div', { class: 'mail-att' }, m.attachments.map(a => a.patch && m.set
        ? h('a', { class: 'chip patch', href: href(topic, 'patches', { set: m.set }), title: 'Review this patch' }, a.name, ' · review')
        : h('a', { class: 'chip', href: a.url, target: '_blank', rel: 'noopener noreferrer', title: 'Open in the archive' }, a.name, ' · ', a.size))) : null,
      h('div', { class: 'mail-body' }, m.body.trim() ? mailBody(m.body) : h('span', { class: 'dim' }, '(no text)')),
      mine.length ? h('div', { class: 'mail-notes' }, mine.map(t => threadBox(t, {
        where: h('span', { class: 'snippet' }, t.line_text || ''),
      }))) : null));
  }
  put(body, timeline);
  if (loose.length) put(body, h('div', { class: 'section-title' }, 'Earlier comments on this thread'), loose.map(t => threadBox(t)));
  put(body, renderReplyComposer(d));
}

// ------------------------------------------------------------ comments

function commentForm({ placeholder, submit, onsubmit, oncancel }) {
  const ta = h('textarea', { placeholder: placeholder || 'Leave a comment. Markdown works.' });
  const err = h('span', { class: 'minus grow' });
  const ok = h('button', { class: 'primary' }, submit || 'Comment');
  const send = async () => {
    if (!ta.value.trim()) { ta.focus(); return; }
    ok.disabled = true;
    try {
      await onsubmit(ta.value);
    } catch (e) {
      err.textContent = String(e.message || e);
      ok.disabled = false;
    }
  };
  ok.addEventListener('click', send);
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send(); });
  return h('div', { class: 'cform' }, ta,
    h('div', { class: 'actions' }, err,
      oncancel ? h('button', { onclick: oncancel }, 'Cancel') : null, ok));
}

function sentTag(c) {
  if (c.sent_at != null) {
    return c.sent_n
      ? h('a', { class: 'tag ok', href: href(S.detail.name, 'thread', { mail: c.sent_n }), title: 'This comment is in your mail #' + c.sent_n }, 'sent in mail #' + c.sent_n)
      : h('span', { class: 'tag ok', title: 'You marked it as sent' }, 'sent');
  }
  return c.draft_id ? h('span', { class: 'tag', title: 'In mail draft #' + c.draft_id + ', not seen on the list yet' }, 'in draft') : null;
}

function commentEl(c) {
  const agent = c.author_kind === 'agent';
  return h('div', { class: 'comment' },
    h('div', { class: 'who' },
      h('span', { class: 'avatar' + (agent ? ' agent' : '') }, agent ? 'AI' : (c.author[0] || '?').toUpperCase()),
      h('b', null, c.author),
      agent ? h('span', { class: 'tag agent' }, 'agent' + (c.model ? ' · ' + c.model : '')) : null,
      sentTag(c),
      h('span', { class: 'dim', title: new Date(c.created_at * 1000).toLocaleString() }, ago(c.created_at))),
    md(c.body));
}

function threadBox(t, opts) {
  opts = opts || {};
  const closed = t.resolved && !S.openThreads.has(t.id);
  const el = h('div', {
    class: 'thread' + (t.resolved ? ' resolved' : '') + (closed ? ' closed' : ''), id: 'thread-' + t.id,
  });
  const first = t.comments[0];
  const head = h('div', { class: 'thread-head' },
    t.resolved ? h('span', { class: 'tag ok' }, 'resolved' + (t.resolved_by ? ' by ' + t.resolved_by : ''))
      : h('span', { class: 'tag warn' }, 'open'),
    opts.note ? h('span', { class: 'tag' }, opts.note) : null,
    opts.where || null,
    t.resolved && first ? h('span', { class: 'snippet' }, first.author + ': ' + first.body.slice(0, 100)) : null,
    h('span', { class: 'grow' }), h('span', null, '#' + t.id));
  if (t.resolved) {
    head.style.cursor = 'pointer';
    head.addEventListener('click', e => {
      if (e.target.closest('a')) return;
      el.classList.toggle('closed');
      if (el.classList.contains('closed')) S.openThreads.delete(t.id); else S.openThreads.add(t.id);
    });
  }
  const ta = h('textarea', { placeholder: 'Reply…' });
  ta.addEventListener('input', () => ta.classList.toggle('has', !!ta.value));
  const send = () => run(async () => {
    if (!ta.value.trim()) { ta.focus(); return; }
    await api('/api/threads/reply', { thread_id: t.id, body: ta.value });
    ta.value = '';
    await afterWrite();
  });
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send(); });
  const foot = h('div', { class: 'thread-foot' }, ta,
    h('button', { onclick: send }, 'Reply'),
    h('button', { title: t.resolved ? '' : 'Settled here. A resolved comment is not picked for a mail by default.', onclick: () => run(async () => {
      await api('/api/threads/resolve', { thread_id: t.id, resolved: !t.resolved });
      if (t.resolved) S.openThreads.add(t.id);
      await afterWrite();
    }) }, t.resolved ? 'Reopen' : 'Resolve'));
  put(el, head, h('div', { class: 'thread-body' }, t.comments.map(commentEl), foot));
  return el;
}

// Decide where each comment thread shows up in the files of a patch set.
function placeThreads(blocks, setId) {
  const out = { general: [], orphans: [] };
  for (const b of blocks) b.placed = { rows: new Map(), filelevel: [], outdated: [], count: 0 };
  for (const t of S.act.threads) {
    if (t.set_id === MAIL_SET || !t.set_id) continue;
    const same = t.set_id === setId;
    if (!t.file) { if (same) out.general.push(t); continue; }
    if (!same && t.resolved) continue;
    let cands = blocks.filter(b => b.path === t.file && (!same || b.patch === t.patch));
    if (!cands.length && same) cands = blocks.filter(b => b.path === t.file);
    const from = same ? null : 'from ' + t.set_id;
    if (!cands.length) { out.orphans.push(t); continue; }
    if (t.line == null) { cands[0].placed.filelevel.push({ t, note: from }); cands[0].placed.count++; continue; }
    const key = t.side + ':' + t.line;
    let hit = cands.find(b => b.idx.get(key) === t.line_text), hitKey = key, moved = false;
    if (!hit && (t.line_text || '').trim().length > 2) {
      let best = Infinity;
      for (const b of cands) {
        for (const [k, text] of b.idx) {
          if (text !== t.line_text || !k.startsWith(t.side + ':')) continue;
          const dist = Math.abs(+k.slice(t.side.length + 1) - t.line);
          if (dist < best) { best = dist; hit = b; hitKey = k; moved = true; }
        }
      }
    }
    if (!hit) { cands[0].placed.outdated.push({ t, note: from }); cands[0].placed.count++; continue; }
    const arr = hit.placed.rows.get(hitKey) || [];
    arr.push({ t, note: from || (moved ? 'line moved' : null) });
    hit.placed.rows.set(hitKey, arr);
    hit.placed.count++;
  }
  return out;
}

function indexFile(f) {
  const idx = new Map();
  for (const hk of f.hunks) {
    for (const [t, o, n, s] of hk.lines) {
      if (t === '\\') continue;
      if (t !== '-' && n != null) idx.set('new:' + n, s);
      if (t !== '+' && o != null) idx.set('old:' + o, s);
    }
  }
  return idx;
}

// ---------------------------------------------------------- file block

function fileBlock(f, o) {
  const isMsg = f.path === COMMIT_MSG;
  const one = f.status === 'message';
  const pl = o.placed || { rows: new Map(), filelevel: [], outdated: [], count: 0 };
  const el = h('div', { class: 'file', id: o.id });
  const tbody = h('tbody');
  const extra = h('div');

  const post = (anchor, body) => o.onComment(anchor, body);
  const openForm = (tr, side, line) => {
    let after = tr;
    while (after.nextSibling && after.nextSibling.classList.contains('trow')) after = after.nextSibling;
    if (after.nextSibling && after.nextSibling.classList.contains('frow')) {
      after.nextSibling.querySelector('textarea').focus();
      return;
    }
    const row = h('tr', { class: 'frow' }, h('td', { colspan: 3 }, commentForm({
      onsubmit: body => post({ side, line }, body), oncancel: () => row.remove(),
    })));
    after.after(row);
    row.querySelector('textarea').focus();
  };
  const openFileForm = () => {
    el.classList.remove('closed');
    if (extra.querySelector('.cform')) { extra.querySelector('textarea').focus(); return; }
    const box = h('div', { class: 'file-extra' }, commentForm({
      placeholder: 'Comment on the whole file.',
      onsubmit: body => post({ side: 'new', line: null }, body), oncancel: () => box.remove(),
    }));
    put(extra, box);
    box.querySelector('textarea').focus();
  };

  // One line of the diff, or of the file around it, with its comments.
  // Only lines of the patch can take a comment: a reply quotes the patch.
  const addLine = (t, on, nn, s, inPatch) => {
    if (t === '\\') {
      put(tbody, h('tr', { class: 'l nonl' }, h('td', { class: 'no o' }), h('td', { class: 'no' }),
        h('td', { class: 'code' }, s)));
      return;
    }
    const side = t === '-' ? 'old' : 'new';
    const line = t === '-' ? on : nn;
    const can = inPatch && !!o.onComment && line != null;
    const tr = h('tr', { class: 'l ' + (t === '+' ? 'add' : t === '-' ? 'del' : 'ctx') + (can ? ' can' : '') + (inPatch ? '' : ' around') },
      h('td', { class: 'no o' }, on == null ? '' : on), h('td', { class: 'no' }, nn == null ? '' : nn),
      h('td', { class: 'code' },
        can ? h('button', { class: 'addc', title: 'Comment on this line', onclick: () => openForm(tr, side, line) }, '+') : null,
        h('span', { class: 'sign' }, t === ' ' ? '' : t), s === '' ? '​' : s));
    put(tbody, tr);
    if (!inPatch) return;
    const keys = t === ' ' ? ['new:' + nn, 'old:' + on] : [side + ':' + line];
    for (const k of keys) {
      for (const item of pl.rows.get(k) || []) {
        tr.classList.add('hl');
        put(tbody, h('tr', { class: 'trow' }, h('td', { colspan: 3 }, threadBox(item.t, { note: item.note }))));
      }
    }
  };

  const build = () => {
    tbody.replaceChildren();
    for (const hk of f.hunks) {
      if (hk.header) put(tbody, h('tr', { class: 'hunk' }, h('td', { colspan: 3 }, hk.header)));
      else if (o.mode === 'cmp') put(tbody, h('tr', { class: 'hunk' }, h('td', { colspan: 3 }, '···')));
      for (const [t, on, nn, s] of hk.lines) addLine(t, on, nn, s, true);
    }
  };

  // The whole file, once it was asked for: the hunks in their place, the
  // rest folded away until it is opened up.
  let full = null, shown = null;
  const moreNote = h('span', { class: 'dim morenote' });
  const buildFull = () => {
    tbody.replaceChildren();
    const L = full.lines;
    for (let i = 0; i < L.length;) {
      if (!shown.has(i)) {
        let j = i;
        while (j < L.length && !shown.has(j)) j++;
        const a = i, b = j;
        const open = (from, to) => {
          for (let k = Math.max(a, from); k < Math.min(b, to); k++) shown.add(k);
          buildFull();
        };
        put(tbody, h('tr', { class: 'gap' }, h('td', { colspan: 3 },
          h('span', null, (b - a) + (b - a === 1 ? ' line' : ' lines') + ' not shown'),
          a > 0 && b - a > 30 ? h('button', { class: 'link', onclick: () => open(a, a + 30) }, '↓ next 30') : null,
          b < L.length && b - a > 30 ? h('button', { class: 'link', onclick: () => open(b - 30, b) }, '↑ 30 before') : null,
          h('button', { class: 'link', onclick: () => open(a, b) }, 'show all'))));
        i = j;
        continue;
      }
      const [t, on, nn, s, inPatch] = L[i++];
      if (t === '@') put(tbody, h('tr', { class: 'hunk' }, h('td', { colspan: 3 }, s)));
      else addLine(t, on, nn, s, !!inPatch);
    }
  };
  const more = btn => run(async () => {
    if (full) {                 // back to the changes alone
      full = null;
      btn.textContent = 'More of this file';
      moreNote.textContent = '';
      build();
      return;
    }
    btn.disabled = true;
    try {
      const out = await o.more();
      if (!out.lines) {
        fileDialog(out.path, out.ref, out.plain, 'The patch no longer fits this file as it is on master, ' +
          'so the changes cannot be shown in place. This is the file as it is there.');
        return;
      }
      full = out;
      shown = new Set();
      out.lines.forEach((r, k) => { if (r[4]) for (let d = -10; d <= 10; d++) if (k + d >= 0 && k + d < out.lines.length) shown.add(k + d); });
      btn.textContent = 'Only the changes';
      moreNote.textContent = !out.exact ? 'file as on master; the author may have had another version'
        : out.which === 'new' ? 'this change is in the tree already' : '';
      el.classList.remove('closed');
      buildFull();
    } finally { btn.disabled = false; }
  });

  const total = f.hunks.reduce((a, hk) => a + hk.lines.length, 0);
  if (total > BIG_DIFF && !pl.rows.size) {
    put(tbody, h('tr', null, h('td', { colspan: 3, style: 'padding:12px' },
      h('button', { onclick: build }, 'Load ' + total + ' lines'))));
  } else build();

  for (const item of pl.filelevel) put(extra, h('div', { class: 'file-extra' }, threadBox(item.t, { note: item.note || 'whole file' })));
  if (pl.outdated.length) {
    put(extra, h('div', { class: 'file-extra' },
      h('div', { class: 'cap' }, 'Outdated: the line these comments were on is not in this version.'),
      pl.outdated.map(item => threadBox(item.t, {
        note: item.note || 'outdated',
        where: h('span', { class: 'snippet' }, (item.t.line || '') + ': ' + (item.t.line_text || '')),
      }))));
  }

  const head = h('div', { class: 'file-head', onclick: e => {
    if (e.target.closest('button, a')) return;
    el.classList.toggle('closed');
  } },
  h('span', { class: 'caret' }, '▾'),
  h('span', { class: 'path' }, isMsg ? 'Commit message' : f.path,
    f.status === 'renamed' ? h('span', { class: 'dim' }, '  (from ' + f.old_path + ')') : null),
  pl.count ? h('span', { class: 'badge open', title: 'comment threads' }, pl.count) : null,
  !one && f.status ? h('span', { class: 'st' }, f.status) : null,
  !one ? h('span', { class: 'mono' }, h('span', { class: 'plus' }, '+' + f.additions), ' ',
    h('span', { class: 'minus' }, '−' + f.deletions)) : null,
  moreNote,
  o.more ? h('button', { class: 'link', title: 'Show the code around the changes, from the PostgreSQL tree', onclick: e => more(e.target) }, 'More of this file') : null,
  o.onComment ? h('button', { class: 'link', onclick: openFileForm }, 'Comment on file') : null);

  put(el, head, h('div', { class: 'file-body' }, extra,
    f.binary ? h('div', { class: 'file-extra dim' }, 'Binary file, no text diff.') : null,
    h('table', { class: 'diff' + (one ? ' one' : '') + (C_FILE.test(f.path) ? ' syms' : '') },
      h('colgroup', null, h('col', { style: 'width:' + (one ? 0 : 52) + 'px' }), h('col', { style: 'width:52px' }), h('col')),
      tbody)));
  return el;
}

// ------------------------------------------------------------- patches

async function getPS(topic, setId) {
  const key = topic + '\n' + setId;
  if (!S.ps.has(key)) S.ps.set(key, await api('/api/patchset?topic=' + enc(topic) + '&set=' + enc(setId)));
  return S.ps.get(key);
}

async function tabPatches(body) {
  const d = S.detail, r = S.route, topic = d.name;
  if (!d.sets.length) {
    put(body, h('div', { class: 'empty' }, 'Nobody has posted a patch in this thread yet. ' +
      'An agent can propose one with the submit_patch tool; it then shows up here for review.'));
    return;
  }
  const has = id => d.sets.some(s => s.id === id);
  const setId = has(r.params.get('set')) ? r.params.get('set') : d.default_set;
  const cmp = has(r.params.get('cmp')) && r.params.get('cmp') !== setId ? r.params.get('cmp') : '';
  const setSel = h('select', { onchange: e => go(topic, 'patches', { set: e.target.value }) },
    d.sets.map(s => h('option', { value: s.id }, (s.label || s.id) + '  (' + s.files.length + (s.files.length === 1 ? ' patch)' : ' patches)'))));
  setSel.value = setId;
  const bar = h('div', { class: 'bar' }, h('label', null, 'Patch set', setSel));
  if (d.sets.length > 1) {
    const cmpSel = h('select', { onchange: e => go(topic, 'patches', { set: setId, cmp: e.target.value }) },
      h('option', { value: '' }, 'nothing'),
      d.sets.filter(s => s.id !== setId).map(s => h('option', { value: s.id }, s.label || s.id)));
    cmpSel.value = cmp;
    put(bar, h('label', null, 'Changes since', cmpSel));
  }
  put(body, bar);

  if (cmp) {
    const c = await api('/api/compare?topic=' + enc(topic) + '&a=' + enc(cmp) + '&b=' + enc(setId));
    put(body, h('div', { class: 'banner' },
      'Patch text of ', h('b', null, cmp), ' against ', h('b', null, setId), '. Red lines are only in ' + cmp +
      ', green lines only in ' + setId + '. Every line keeps its own +/- marker from the patch. ' +
      c.unchanged + ' file(s) are the same in both. Comments are off in this view.'));
    if (!c.files.length) put(body, h('div', { class: 'empty' }, 'The two sets have the same patch text.'));
    for (const f of c.files) put(body, fileBlock(f, { mode: 'cmp' }));
    return;
  }

  const ps = await getPS(topic, setId);
  const cur = ps.set;
  if (cur.origin === 'local') {
    put(body, h('div', { class: 'banner local' },
      h('b', null, 'Local patch, not on the mailing list.'), ' Submitted to pgthreads by ', h('b', null, cur.author),
      cur.author_kind === 'agent' ? [' ', h('span', { class: 'tag agent' }, 'agent' + (cur.model ? ' · ' + cur.model : ''))] : null,
      ' ' + ago(cur.mtime) + '. It is stored on this machine only.',
      cur.note ? md(cur.note) : null));
  } else {
    put(body, h('div', { class: 'banner' }, 'Posted to the list by ', h('b', null, cur.author), ' on ' + cur.date + ', ',
      h('a', { href: href(topic, 'thread', { mail: cur.msg }) }, 'mail #' + cur.msg + ' of the thread'), '.'));
  }
  const blocks = [];
  for (const p of ps.patches) {
    for (const f of p.files) blocks.push({ patch: p.name, path: f.path, file: f, idx: indexFile(f) });
  }
  const placed = placeThreads(blocks, setId);
  let adds = 0, dels = 0, nfiles = 0;
  for (const b of blocks) {
    if (b.path === COMMIT_MSG) continue;
    nfiles++;
    adds += b.file.additions;
    dels += b.file.deletions;
  }
  const unsent = S.act.threads.reduce((n, t) => n + t.comments.filter(c => c.sent_at == null).length, 0);
  put(bar,
    h('span', { class: 'dim' }, nfiles + (nfiles === 1 ? ' file' : ' files')),
    h('span', { class: 'mono' }, h('span', { class: 'plus' }, '+' + adds), ' ', h('span', { class: 'minus' }, '−' + dels)),
    h('span', { class: 'grow' }),
    h('button', { onclick: () => sandboxDialog(topic, setId), title: 'Apply this patch set in a Docker container, build it and start a server you can psql into' }, 'Sandbox'),
    h('button', { onclick: () => openFileDialog(), title: 'Look at any file of the PostgreSQL tree, also one this patch does not touch' }, 'Open a file'),
    h('button', { onclick: () => promptDialog(setId), title: 'A prompt that asks your agent to review this patch set' }, 'Copy prompt for agent'),
    h('button', { class: 'primary', onclick: () => go(topic, 'thread', { compose: '1' }),
      title: 'Open the reply editor at the bottom of the Thread tab and import your patch comments there' },
    'Reply in Thread', unsent ? h('span', { class: 'badge' }, unsent) : null));

  const post = (patch, path) => async (anchor, text) => {
    await api('/api/threads', {
      topic, set: setId, patch, file: path, side: anchor.side, line: anchor.line, body: text,
    });
    await afterWrite();
  };

  const nav = h('div', { class: 'filenav' });
  const col = h('div');
  const general = h('div', { class: 'general' }, placed.general.map(t => threadBox(t)));
  const addGeneral = h('button', { class: 'link', onclick: () => {
    if (general.querySelector('.cform')) { general.querySelector('.cform textarea').focus(); return; }
    const form = commentForm({
      placeholder: 'What you think of ' + setId + ' as a whole. In a mail this goes first.',
      onsubmit: async text => {
        await api('/api/threads', { topic, set: setId, body: text });
        await afterWrite();
      },
      oncancel: () => form.remove(),
    });
    put(general, form);
    form.querySelector('textarea').focus();
  } }, 'Add a comment on ' + setId + ' as a whole');
  put(col, general, h('div', { class: 'general-add' }, addGeneral));
  if (placed.orphans.length) {
    put(col, h('div', { class: 'section-title' }, 'Open comments on files that are not in ' + setId),
      placed.orphans.map(t => threadBox(t, {
        note: t.set_id === setId ? null : 'from ' + t.set_id,
        where: h('span', { class: 'snippet' }, t.file + (t.line ? ':' + t.line : '')),
      })));
  }
  let n = 0;
  ps.patches.forEach((p, k) => {
    put(nav, h('div', { class: 'p' }, (k + 1) + '/' + ps.patches.length + ' ' + (p.meta.subject || p.name)));
    put(col, h('div', { class: 'commit' },
      h('div', { class: 't' }, (ps.patches.length > 1 ? (k + 1) + '/' + ps.patches.length + '  ' : '') + (p.meta.subject || p.name)),
      h('div', { class: 'dim mono' }, p.name + (p.meta.from ? ' · ' + p.meta.from : '') + (p.meta.date ? ' · ' + p.meta.date : ''))));
    if (p.error) put(col, h('div', { class: 'error' }, p.error));
    for (const f of p.files) {
      const b = blocks[n++];
      const id = 'f' + n;
      put(nav, h('a', { href: '#', onclick: e => {
        e.preventDefault();
        const el = document.getElementById(id);
        el.classList.remove('closed');
        el.scrollIntoView({ block: 'start' });
        window.scrollBy(0, -52);
      } },
      h('span', { class: 'fn', title: f.path }, '‎' + (f.path === COMMIT_MSG ? 'Commit message' : f.path)),
      b.placed.count ? h('span', { class: 'badge open' }, b.placed.count) : null));
      put(col, fileBlock(f, {
        id, placed: b.placed, onComment: post(p.name, f.path),
        more: f.path === COMMIT_MSG || f.binary ? null : () => api('/api/source?topic=' + enc(topic) +
          '&set=' + enc(setId) + '&patch=' + enc(p.name) + '&file=' + enc(f.path)),
      }));
    }
  });
  put(body, h('div', { class: 'review-grid' }, nav, col));
}

const TABS = { thread: tabThread, patches: tabPatches };

// ------------------------------------------------------------- dialogs

// buttons: [label, handler, primary, opts].  A handler that returns true keeps
// the dialog open; one that throws shows the error.
function showDialog(title, rows, buttons, wide) {
  const dlg = $('#dlg');
  dlg.className = wide ? 'wide' : '';
  dlg.onclick = null;
  const err = h('span', { class: 'minus grow' });
  dlg.replaceChildren(h('h3', null, title), ...rows.flat(Infinity).filter(Boolean),
    h('div', { class: 'actions' }, err, h('button', { onclick: () => dlg.close() }, 'Close'),
      (buttons || []).map(([label, fn, primary, opts]) => {
        const isDisabled = () => opts && (typeof opts.disabled === 'function' ? !!opts.disabled() : !!opts.disabled);
        const b = h('button', { class: primary ? 'primary' : '', disabled: isDisabled() }, label);
        if (opts && opts.ref) opts.ref(b);
        b.addEventListener('click', async () => {
          b.disabled = true;
          err.textContent = '';
          try {
            if (!await fn()) dlg.close();
          } catch (e) {
            err.textContent = String(e.message || e);
          }
          b.disabled = isDisabled();
        });
        return b;
      })));
  if (!dlg.open) dlg.showModal();
  return dlg;
}

// A file of the tree, read only, with line numbers.  In C the names can be
// clicked (see "code context" below).
function sourceTable(lines, mark, path) {
  const tbody = h('tbody');
  lines.forEach((text, k) => put(tbody, h('tr', { class: 'l ctx' + (k + 1 === mark ? ' hl' : ''), id: k + 1 === mark ? 'src-mark' : null },
    h('td', { class: 'no o' }), h('td', { class: 'no' }, k + 1), h('td', { class: 'code' }, text === '' ? '\u200b' : text))));
  return h('table', { class: 'diff one' + (C_FILE.test(path || '') ? ' syms' : '') },
    h('colgroup', null, h('col', { style: 'width:0' }), h('col', { style: 'width:52px' }), h('col')), tbody);
}

function fileDialog(path, ref, lines, note) {
  showDialog(path + (ref ? ' at ' + ref : ''), [
    note ? h('div', { class: 'banner local' }, note) : null,
    h('div', { class: 'srcbox' }, sourceTable(lines, null, path)),
  ], [], true);
}

// near: { word, end } opens at the first line from `line` to `end` that
// calls `word`, or at least names it: a caller, shown where it calls.
function openFileDialog(path, ref, line, near) {
  const p = h('input', { type: 'text', value: path || '', placeholder: 'src/backend/access/gist/gist.c', style: 'flex:1' });
  const r = h('input', { type: 'text', value: ref || 'master', title: 'Branch, tag or commit', style: 'width:150px' });
  const view = h('div', { class: 'srcbox' });
  const load = async () => {
    if (!p.value.trim()) { p.focus(); return; }
    view.replaceChildren(h('div', { class: 'dim', style: 'padding:10px' }, 'Loading…'));
    try {
      const out = await api('/api/source/file?path=' + enc(p.value.trim()) + '&ref=' + enc(r.value.trim()));
      let mark = line;
      if (near && line) {
        const to = Math.min(near.end || line, out.lines.length);
        for (const re of [new RegExp('\\b' + near.word + '\\s*\\('), new RegExp('\\b' + near.word + '\\b')]) {
          let k = line;
          while (k <= to && !re.test(out.lines[k - 1])) k++;
          if (k <= to) { mark = k; break; }
        }
      }
      line = near = null;       // the next file typed into the box has no such line
      view.replaceChildren(sourceTable(out.lines, mark, out.path));
      const at = view.querySelector('#src-mark');
      if (at) at.scrollIntoView({ block: 'center' });
    } catch (e) {
      view.replaceChildren(h('div', { class: 'error' }, String(e.message || e)));
    }
  };
  for (const box of [p, r]) box.addEventListener('keydown', e => { if (e.key === 'Enter') load(); });
  showDialog('Open a file of the PostgreSQL tree', [
    h('div', { class: 'row name-row' }, p, r, h('button', { class: 'primary', onclick: load }, 'Open')),
    h('div', { class: 'row dim' }, 'The path as patches write it. On the right a branch such as REL_18_STABLE, a tag or a commit.'),
    view,
  ], [], true);
  if (path) load(); else p.focus();
}

function promptDialog(setId) {
  const topic = S.detail.name;
  const text = 'Review patch set "' + setId + '" of ' + topic + ' in pgthreads (MCP server: ' + mcpUrl() + ').\n' +
    'Call get_topic to read the thread and get_patch to read the patch. Then call post_review once, with a ' +
    'summary and your inline comments. Point at real problems; say so when the patch looks right.';
  const note = h('span', { class: 'dim' });
  showDialog('Ask an agent to review ' + setId, [
    h('div', { class: 'row' }, 'Give this to your agent. Its comments show up on this page by themselves.'),
    h('pre', null, text),
    h('div', { class: 'row' }, h('button', { onclick: () => copyText(text, note) }, 'Copy'), note),
    h('div', { class: 'row dim' }, 'Connect the agent once:'),
    h('pre', null, 'claude mcp add --transport http pgthreads ' + mcpUrl()),
  ]);
}

function pickRow(r, picked, update, redo) {
  const box = h('input', { type: 'checkbox', checked: picked.has(r.comment_id), onchange: e => {
    if (e.target.checked) picked.add(r.comment_id); else picked.delete(r.comment_id);
    update();
  } });
  const agent = r.author_kind === 'agent';
  return h('label', { class: 'pick' }, box, h('div', { class: 'grow' },
    h('div', { class: 'pick-head' },
      h('span', { class: 'mono' }, r.where),
      h('span', { class: 'dim' }, r.author),
      agent ? h('span', { class: 'tag agent' }, 'agent') : null,
      r.why && r.why !== 'agent comment' ? h('span', { class: 'tag warn' }, r.why) : null,
      r.draft_id ? h('span', { class: 'tag' }, 'in draft #' + r.draft_id) : null,
      h('span', { class: 'grow' }),
      h('button', { class: 'link', title: 'You already sent this one', onclick: e => {
        e.preventDefault();
        run(async () => { await api('/api/email/mark', { comment_ids: [r.comment_id] }); await redo(); });
      } }, 'Mark as sent')),
    r.snippet != null ? h('div', { class: 'snippet' }, r.snippet.trim() || ' ') : null,
    h('div', { class: 'pick-body' }, r.body)));
}

async function importCommentsDialog(topic, setId, onInsert) {
  const e = await api('/api/email?topic=' + enc(topic) + (setId ? '&set=' + enc(setId) : ''));
  const redo = async () => { await afterWrite(); await importCommentsDialog(topic, setId, onInsert); };
  const picked = new Set(e.unsent.filter(r => r.checked).map(r => r.comment_id));
  const count = h('span', { class: 'dim' });
  let insertBtn = null;
  const update = () => {
    count.textContent = picked.size + ' of ' + e.unsent.length + ' picked';
    if (insertBtn) insertBtn.disabled = picked.size === 0;
  };
  update();
  showDialog('Import patch comments (' + e.set + ')', [
    h('div', { class: 'row dim' }, 'Pick the diff comments to insert into your reply at the bottom of the thread. They will be marked as sent once you send the email.'),
    h('div', { class: 'picks' }, e.unsent.length
      ? e.unsent.map(r => pickRow(r, picked, update, redo))
      : h('div', { class: 'empty' }, 'No unsent patch comments yet. Comment on lines in the Patches tab first.')),
    e.sent.length ? h('details', { class: 'sent-list' },
      h('summary', null, 'Already sent (' + e.sent.length + ')'),
      e.sent.map(r => h('div', { class: 'pick' }, h('div', { class: 'grow' },
        h('div', { class: 'pick-head' }, h('span', { class: 'mono' }, r.where),
          h('span', { class: 'tag ok' }, r.sent_n ? 'sent in mail #' + r.sent_n : 'marked sent'),
          h('span', { class: 'grow' }),
          h('button', { class: 'link', onclick: () => run(async () => {
            await api('/api/email/mark', { comment_ids: [r.comment_id], sent: false });
            await redo();
          }) }, 'Not sent')),
        h('div', { class: 'pick-body' }, r.body))))) : null,
    h('div', { class: 'row' }, count),
  ], [['Insert into reply', async () => {
    if (!picked.size) throw new Error('Pick at least one comment.');
    const out = await api('/api/email/snippet', { topic, set: e.set, comment_ids: [...picked] });
    onInsert(out.text, out.comment_ids, out.reply_n);
  }, true, { disabled: () => picked.size === 0, ref: b => { insertBtn = b; } }]], true);
}

function confirmSendDialog(topic, d, dr, onSent) {
  const m = mail();
  const providerLabel = m.provider_label || m.provider || 'connected email';
  const longLines = countLongProseLines(dr.body, 78);
  const replyMail = d.messages.find(msg => msg.n === dr.replyN);
  showDialog('Confirm & send email', [
    h('div', { class: 'banner local' },
      'This will send a real plain-text email via ' + providerLabel + '. Messages sent to public PostgreSQL mailing lists cannot be recalled.'),
    longLines ? h('div', { class: 'banner' },
      longLines + (longLines === 1 ? ' line exceeds' : ' lines exceed') + ' 78 characters. You can still send as-is, or close and adjust wrapping.') : null,
    h('div', { class: 'meta' },
      h('div', { class: 'k' }, 'From'), h('div', { class: 'mono' }, (me().name || m.name ? (me().name || m.name) + ' <' + m.email + '>' : m.email) + ' (' + providerLabel + ')'),
      h('div', { class: 'k' }, 'To'), h('div', { class: 'mono' }, dr.to || '(none)'),
      dr.cc ? h('div', { class: 'k' }, 'Cc') : null, dr.cc ? h('div', { class: 'mono' }, dr.cc) : null,
      h('div', { class: 'k' }, 'Subject'), h('div', { class: 'mono' }, dr.subject),
      dr.inReplyTo ? h('div', { class: 'k' }, 'In-Reply-To') : null,
      dr.inReplyTo ? h('div', { class: 'mono' }, '<' + dr.inReplyTo + '>' + (replyMail ? ' (mail #' + replyMail.n + ')' : '')) : null,
      dr.commentIds.size ? h('div', { class: 'k' }, 'Patch comments') : null,
      dr.commentIds.size ? h('div', null, dr.commentIds.size + ' comment(s) will be marked as sent') : null,
      dr.attachments && dr.attachments.length ? h('div', { class: 'k' }, 'Attachments') : null,
      dr.attachments && dr.attachments.length ? h('div', { class: 'mono' },
        dr.attachments.map(a => a.name + ' (' + fmtBytes(a.size) + ')').join(', ')) : null),
    h('pre', { class: 'draft' }, dr.body),
  ], [['Confirm & Send', async () => {
    const res = await api('/api/mail/send', {
      topic,
      to: dr.to,
      cc: dr.cc,
      subject: dr.subject,
      body: dr.body,
      in_reply_to: dr.inReplyTo,
      references: dr.references,
      comment_ids: [...dr.commentIds],
      attachments: (dr.attachments || []).map(a => ({
        filename: a.name,
        content_type: a.type,
        data_b64: a.data_b64,
      })),
    });
    await onSent(res);
    toast('Email sent via ' + (res.provider_label || providerLabel) + ' (' + res.from + ').');
  }, true]], true);
}

// -------------------------------------------------------- code context

// A name in C code can be clicked: where master defines it, what calls it
// and what it calls.  pg.ddx.io is asked at the click, never before.
const C_FILE = /\.(c|h|y|l|cpp|pgc)$/;
// the lines of a diff or a file, and the "@@ ... @@ function(" line above a hunk
const SYM_CELLS = 'table.syms tr.l > td.code, table.syms tr.hunk > td';
const C_WORDS = new Set(('if else for while do switch case default return sizeof goto break continue typedef struct union enum ' +
  'static extern const volatile inline register void char short int long float double signed unsigned bool defined').split(' '));

// Worth a click: what is called, and names shaped like PostgreSQL's own
// (heap_insert, HeapTuple).  Plain words are left alone, comments are full
// of them; the box at the top of the panel takes any name.
function symbolish(w, called) {
  return w.length > 1 && !C_WORDS.has(w) && (called || /[A-Za-z0-9]_[A-Za-z0-9]|[a-z][A-Z]/.test(w));
}

// The names of a line become spans the first time the pointer is over it,
// so a long diff stays plain text.
function markNames(td) {
  if (td.dataset.sym) return;
  td.dataset.sym = '1';
  for (const node of [...td.childNodes]) {
    if (node.nodeType !== 3) continue;
    const text = node.nodeValue, parts = [];
    let last = 0;
    for (const m of text.matchAll(/[A-Za-z_][A-Za-z0-9_]*/g)) {
      const end = m.index + m[0].length;
      if (m.index && /[0-9]/.test(text[m.index - 1])) continue;       // the x1F of 0x1F
      if (!symbolish(m[0], /^\s{0,3}\(/.test(text.slice(end, end + 4)))) continue;
      parts.push(text.slice(last, m.index), h('span', { class: 'sym', title: 'Where it is defined, what calls it, what it calls' }, m[0]));
      last = end;
    }
    if (parts.length) node.replaceWith(...parts.concat(text.slice(last)).filter(x => x !== ''));
  }
}

let symBox = null, symSeq = 0, symWait = 0;

function closeSymbol() {
  symSeq++;
  if (symBox) symBox.remove();
  symBox = null;
}

// at: the rectangle of the name that was clicked.
function symbolPanel(name, at) {
  closeSymbol();
  const box = symBox = h('div', { class: 'sympanel' });
  const vw = document.documentElement.clientWidth, vh = window.innerHeight;
  const below = vh - at.bottom - 12, above = at.top - 12;
  box.style.left = Math.max(8, Math.min(at.left, vw - Math.min(520, vw - 16) - 8)) + 'px';
  if (below >= 260 || below >= above) {
    box.style.top = (at.bottom + 4) + 'px';
    box.style.maxHeight = Math.max(160, Math.min(below, 480)) + 'px';
  } else {
    box.style.bottom = (vh - at.top + 4) + 'px';
    box.style.maxHeight = Math.max(160, Math.min(above, 480)) + 'px';
  }
  // inside an open dialog, or the dialog's top layer would cover it
  (document.querySelector('dialog[open]') || document.body).append(box);

  // trail: the names looked at before this one, to go back to
  const load = async (name, trail) => {
    const seq = ++symSeq;
    const inp = h('input', { type: 'text', value: name, spellcheck: 'false', title: 'Any function, macro or type: type its name and press Enter' });
    inp.addEventListener('keydown', e => {
      const want = inp.value.trim();
      if (e.key === 'Enter' && want && want !== name) load(want, trail.concat(name));
    });
    const kind = h('span', { class: 'sym-kind', hidden: true });
    const body = h('div', { class: 'dim sym-wait' }, 'Asking pg.ddx.io…');
    box.replaceChildren(h('div', { class: 'sym-head' },
      trail.length ? h('button', { class: 'link', title: 'Back to ' + trail[trail.length - 1], onclick: () => load(trail[trail.length - 1], trail.slice(0, -1)) }, '←') : null,
      inp, kind, h('button', { class: 'link sym-x', title: 'Close', onclick: closeSymbol }, '×')), body);
    let d;
    try {
      d = await api('/api/source/symbol?name=' + enc(name));
    } catch (e) {
      if (seq === symSeq) body.replaceWith(h('div', { class: 'sym-err' }, String(e.message || e)));
      return;
    }
    if (seq !== symSeq) return;
    kind.textContent = d.kind;
    kind.hidden = !d.kind;
    const open = (w, near) => { closeSymbol(); openFileDialog(w.file, d.ref, w.start_line, near); };
    const row = (w, near, text, note) => h('button', { class: 'sym-row', title: 'Open ' + w.file + ' at line ' + w.start_line, onclick: () => open(w, near) },
      h('span', { class: 'sym-name' }, text || w.name), h('span', { class: 'dim' }, note || w.file + ':' + w.start_line));
    const called = d.kind === 'function' || d.kind === 'prototype' || d.kind === 'macro';
    const placed = d.callees.filter(w => w.file), bare = d.callees.filter(w => !w.file);
    const callerRows = list => list.map(w => row(w, { word: d.name, end: w.end_line }));
    const callersCap = (n, open) => (called ? 'Called by' : 'Used by') + ' · ' + n + (open ? '+' : '');
    const cap = h('div', { class: 'sym-cap' }, callersCap(d.callers.length, d.callers_more));
    const users = h('div', null, d.callers.length ? callerRows(d.callers) : h('div', { class: 'dim sym-none' }, 'Nothing in the index.'));
    const rest = d.callers_more ? h('div', { class: 'dim sym-none' }, 'Reading the rest of the list…') : null;
    body.replaceWith(h('div', null,
      h('div', { class: 'sym-cap' }, 'Defined'),
      row(d, null, d.file, d.end_line > d.start_line ? 'lines ' + d.start_line + ' to ' + d.end_line : 'line ' + d.start_line),
      d.signature ? h('pre', { class: 'sym-sig' }, d.signature) : null,
      d.doc ? h('div', { class: 'sym-doc dim' }, d.doc) : null,
      cap, users, rest,
      called || d.callees.length ? [
        h('div', { class: 'sym-cap' }, 'Calls · ' + d.callees.length),
        placed.map(w => row(w)),
        bare.length ? h('div', { class: 'sym-more' }, bare.map(w =>
          h('button', { class: 'link', title: 'Look up ' + w.name, onclick: () => load(w.name, trail.concat(name)) }, w.name))) : null,
        d.callees.length ? null : h('div', { class: 'dim sym-none' }, 'Nothing.'),
      ] : null,
      h('div', { class: 'sym-foot' }, 'From the index of master at pg.ddx.io. A comment that names ' +
        d.name + ' counts as a caller. The calls are read from its own code.')));
    // the answer stops at 8 callers: when it has that many, the whole list is one more question
    if (!d.callers_more) return;
    try {
      const full = await api('/api/source/callers?name=' + enc(d.name));
      if (seq !== symSeq) return;
      cap.textContent = callersCap(full.callers.length, full.more);
      users.replaceChildren(...callerRows(full.callers));
      if (full.more) rest.textContent = 'pg.ddx.io lists ' + full.callers.length + ' at most. There may be more.';
      else rest.remove();
    } catch (e) {
      if (seq === symSeq) rest.textContent = 'These are the first ' + d.callers.length + '. The rest could not be read: ' + String(e.message || e);
    }
  };
  load(name, []);
}

document.addEventListener('mouseover', e => {
  if (S.sync && S.sync.offline) return;
  const td = e.target.closest && e.target.closest(SYM_CELLS);
  if (td) markNames(td);
});

document.addEventListener('click', e => {
  const inside = symBox && e.composedPath().includes(symBox);
  if (symBox && !inside) closeSymbol();
  clearTimeout(symWait);
  // a second click selects the word, and a click with a key held is the browser's
  if (inside || e.button || e.detail > 1 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  if ((S.sync && S.sync.offline) || !e.target.closest) return;
  let s = e.target.closest('.sym');
  if (!s) {                     // a tap: no pointer was over the line before it
    const td = e.target.closest(SYM_CELLS);
    if (!td || td.dataset.sym) return;
    markNames(td);
    const hit = document.elementFromPoint(e.clientX, e.clientY);
    s = hit && hit.closest('.sym');
    if (!s) return;
  }
  const word = s.textContent, at = s.getBoundingClientRect();
  // wait for the second click of a double click; dragged-over text is a selection, not a question
  symWait = setTimeout(() => { if (!String(window.getSelection())) symbolPanel(word, at); }, 250);
});

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' || !symBox) return;
  e.preventDefault();           // Esc closes the panel, not the dialog under it
  e.stopPropagation();
  closeSymbol();
}, true);

// ---------------------------------------------------------------- init

let pollTimer = null;
let polling = false;
let pollAgain = false;

function pollDelay() {
  const mailSyncing = Object.values(S.syncAll || {}).some(st => st && st.state === 'syncing');
  return mailSyncing ? 1000 : 4000;
}

function schedulePoll(ms) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(runPoll, ms == null ? pollDelay() : ms);
}

async function runPoll() {
  if (polling) { pollAgain = true; return; }
  polling = true;
  try {
    await poll();
  } finally {
    polling = false;
    if (pollAgain) {
      pollAgain = false;
      schedulePoll(0);
    } else {
      schedulePoll(pollDelay());
    }
  }
}

function showAuthScreen(authInfo, onSuccess) {
  const regMode = authInfo.registration_mode || (authInfo.has_users ? 'closed' : 'open');
  const canRegister = regMode === 'open' || regMode === 'invite';
  let mode = (authInfo.has_users || !canRegister) ? 'login' : 'register';
  const screen = $('#auth-screen');
  $('#top').hidden = true;
  $('#layout').hidden = true;
  screen.hidden = false;

  const render = () => {
    if (!canRegister) mode = 'login';
    const uInp = h('input', { type: 'text', placeholder: 'Username (e.g. alice)', autocomplete: 'username' });
    const pInp = h('input', { type: 'password', placeholder: mode === 'register' ? 'Password (at least 10 characters)' : 'Password', autocomplete: mode === 'register' ? 'new-password' : 'current-password' });
    const p2Inp = mode === 'register' ? h('input', { type: 'password', placeholder: 'Confirm password', autocomplete: 'new-password' }) : null;
    const invInp = (mode === 'register' && regMode === 'invite')
      ? h('input', { type: 'password', placeholder: 'Invite code', autocomplete: 'off' })
      : null;
    const errEl = h('div', { class: 'auth-err' });
    const submitBtn = h('button', { class: 'primary auth-submit', type: 'submit' },
      mode === 'register' ? 'Create account' : 'Sign in');

    const form = h('form', {
      onsubmit: async e => {
        e.preventDefault();
        errEl.textContent = '';
        const username = uInp.value.trim();
        const password = pInp.value;
        if (!username || !password) { errEl.textContent = 'Enter username and password.'; return; }
        if (mode === 'register' && password !== p2Inp.value) { errEl.textContent = 'Passwords do not match.'; return; }
        if (invInp && !invInp.value.trim()) { errEl.textContent = 'Enter invite code.'; return; }
        submitBtn.disabled = true;
        try {
          const payload = { username, password };
          if (invInp) payload.invite_code = invInp.value.trim();
          await api(mode === 'register' ? '/api/auth/register' : '/api/auth/login', payload);
          screen.hidden = true;
          $('#top').hidden = false;
          $('#layout').hidden = false;
          await onSuccess();
        } catch (err) {
          errEl.textContent = String(err.message || err);
        } finally {
          submitBtn.disabled = false;
        }
      },
    },
      h('label', null, 'Username'), uInp,
      h('label', null, 'Password'), pInp,
      p2Inp ? h('label', null, 'Confirm password') : null, p2Inp,
      invInp ? h('label', null, 'Invite code') : null, invInp,
      submitBtn,
      errEl);

    screen.replaceChildren(
      h('div', { class: 'auth-card' },
        h('h2', null, 'pgthreads'),
        h('p', { class: 'auth-sub' },
          mode === 'register'
            ? (regMode === 'invite' ? 'Create an account with your invite code.' : 'Create your account.')
            : 'Sign in to continue.'),
        canRegister ? h('div', { class: 'auth-tabs' },
          h('button', { class: mode === 'login' ? 'active' : '', type: 'button', onclick: () => { mode = 'login'; render(); } }, 'Sign in'),
          h('button', { class: mode === 'register' ? 'active' : '', type: 'button', onclick: () => { mode = 'register'; render(); } }, 'Create account')) : null,
        form));
    uInp.focus();
  };
  render();
}

async function init() {
  try {
    const auth = await api('/api/auth/me');
    if (auth.auth_required && !auth.authenticated) {
      showAuthScreen(auth, () => bootApp());
      return;
    }
  } catch (e) {
    $('#main').replaceChildren(h('div', { class: 'error' }, String(e.message || e)));
    return;
  }
  await bootApp();
}

async function bootApp() {
  try {
    S.cfg = await api('/api/config');
    const want = ls.get('pgthreads.list');
    S.list = S.cfg.lists.concat(YOU).includes(want) ? want : S.cfg.lists[0];
    const r = await api('/api/rev');
    S.rev = r.rev;
    S.cfRev = r.cf_rev != null ? r.cf_rev : -1;
    takeStatus(r);
  } catch (e) {
    $('#main').replaceChildren(h('div', { class: 'error' }, String(e.message || e)));
    return;
  }
  renderMe();
  renderLists();
  renderSync();
  $('#me').addEventListener('click', () => meDialog());
  $('#q').addEventListener('input', e => {
    const raw = e.target.value.trim();
    S.filter = raw.toLowerCase();
    if (useRemoteFeed()) scheduleFeed(350);
    else { resetFeed(); renderSidebar(); }
  });
  $('#q').addEventListener('keydown', e => {
    if (e.key !== 'Enter') return;
    const raw = e.target.value.trim();
    if (!raw) return;
    const { num, isRef } = parseArchiveRef(raw);
    if (isRef) {
      e.preventDefault();
      const local = num ? S.topics.find(t => t.bug === +num[1]) : null;
      if (local) {
        if (local.pending) readNow(local.ref, null, local.list);
        else go(local.name);
        return;
      }
      run(() => openArchiveRef(raw, num));
      return;
    }
    if (useRemoteFeed()) {
      e.preventDefault();
      loadFeed(true);
    }
  });
  for (const id of ['only-noreply', 'only-patches', 'only-mine', 'only-new', 'only-aside']) {
    $('#' + id).addEventListener('change', () => {
      if (useRemoteFeed()) loadFeed(true);
      else { resetFeed(); renderSidebar(); }
    });
  }
  $('#side').addEventListener('scroll', e => {
    const el = e.currentTarget;
    const reachedMid = el.scrollTop + el.clientHeight >= el.scrollHeight * 0.5;
    const nearBottom = el.scrollHeight - (el.scrollTop + el.clientHeight) < 800;
    if ((reachedMid || nearBottom) &&
        useRemoteFeed() && S.feed.hasMore && !S.feed.loading) {
      loadFeed(false);
    }
  });
  $('#refresh-pill').addEventListener('click', () => run(async () => {
    const ok = await afterWrite();
    if (ok) S.topicDirty = null;
    if (S.pendingCfRev != null) { S.cfRev = S.pendingCfRev; S.pendingCfRev = null; }
  }));
  window.addEventListener('hashchange', route);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) runPoll(); });
  document.addEventListener('mouseup', () => setTimeout(updateQuotePop, 10));
  document.addEventListener('keyup', () => setTimeout(updateQuotePop, 10));
  document.addEventListener('scroll', hideQuotePop, true);
  document.addEventListener('keydown', e => {
    if (e.key !== 'r' || e.metaKey || e.ctrlKey || e.altKey) return;
    if (document.querySelector('dialog[open]')) return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    const hit = selectedMailQuote();
    if (!hit || !activeComposer) return;
    e.preventDefault();
    hideQuotePop();
    quoteIntoComposer(hit.mail, hit.text);
    const sel = window.getSelection();
    if (sel) sel.removeAllRanges();
  });
  window.addEventListener('message', e => {
    if (e.origin !== location.origin || !e.data ||
        (e.data.type !== 'pgthreads-mail-auth' && e.data.type !== 'pgthreads-outlook-auth')) return;
    if (e.data.ok) {
      run(async () => {
        await refreshAccountState();
        const dlg = $('#dlg');
        if (dlg && dlg.open) dlg.close();
        toast(e.data.message || 'Email connected.');
      });
    } else {
      toast(e.data.message || 'Email sign-in failed.', true);
    }
  });
  await loadTopics();
  if (useRemoteFeed()) loadFeed(true);
  await route();
  schedulePoll();
}

init();
