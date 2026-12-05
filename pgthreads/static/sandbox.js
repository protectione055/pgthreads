'use strict';
// The Sandbox dialog: a Docker container with a patch set applied, built and
// a server running.  Uses h, put, api, showDialog and copyText from app.js.

let sbPoll = 0;     // bumped on every open, so an old poll loop stops

const SB_STATE = { ok: 'ok', failed: 'failed', running: 'running…', pending: '', skipped: 'skipped', retried: 'retried' };

function sbCommand(label, text) {
  const note = h('span', { class: 'dim' });
  return h('div', { class: 'sb-cmd' },
    h('span', { class: 'sb-cmd-label dim' }, label),
    h('code', { class: 'mono' }, text),
    h('button', { onclick: () => copyText(text, note) }, 'Copy'), note);
}

function sbBox(st, redo) {
  const failed = st.steps.find(s => s.state === 'failed');
  const head = h('div', { class: 'sb-head' },
    h('b', { class: 'mono' }, st.name), ' ',
    h('span', { class: 'sb-state sb-' + st.state }, st.state),
    st.set ? h('span', { class: 'dim' }, ' patch set ' + st.set) : null,
    st.ready_seconds ? h('span', { class: 'dim' }, ', ready in ' + st.ready_seconds + 's') : null,
    h('span', { class: 'grow' }),
    h('button', { title: 'Stop and remove the container', onclick: () => run(async () => {
      await api('/api/sandbox/destroy', { name: st.name });
      await redo();
    }) }, 'Destroy'));
  const steps = h('div', { class: 'sb-steps mono' }, st.steps.map(s =>
    h('span', { class: 'sb-step sb-' + s.state, title: s.state },
      s.name, s.seconds != null ? ' ' + s.seconds + 's' : '', SB_STATE[s.state] && s.state !== 'ok' ? ' ' + SB_STATE[s.state] : '')));
  const skipped = (st.skipped || []).length ? h('div', { class: 'dim' },
    'Left out: ' + st.skipped.map(x => x.patch + ' (' + x.why + ')').join(', ')) : null;
  const applied = (st.applied || []).length ? h('div', { class: 'dim' },
    'On master ' + (st.base || '').slice(0, 12) + ' (' + (st.base_date || '?') + '): ' +
    st.applied.map(a => a.patch + ' with ' + a.how).join(', ')) : null;
  const retried = st.steps.find(s => s.state === 'retried');
  const moved = retried && !failed ? h('div', { class: 'dim' },
    'It did not apply to the image\'s master' + (st.refreshed_from ? ' ' + st.refreshed_from.slice(0, 12) : '') +
    ', so the sandbox moved to the newest master and applied it there. The build takes longer then; ' +
    '"pgthreads sandbox image build --pull" makes the image current again.') : null;
  const why = failed ? [
    h('pre', { class: 'sb-why' }, failed.summary || st.error || (failed.name + ' failed')),
    h('details', null, h('summary', null, 'End of the ' + failed.name + ' log'), h('pre', { class: 'sb-log' }, failed.log || '')),
  ] : st.error && st.state !== 'creating' ? h('pre', { class: 'sb-why' }, st.error) : null;
  const cmds = st.state === 'ready' || (failed && failed.name !== 'start') ? [
    sbCommand('psql', st.commands.psql),
    sbCommand('shell', st.commands.shell),
    st.state === 'ready' ? sbCommand('tests', st.commands.regress) : null,
  ] : null;
  return h('div', { class: 'sb-box' }, head, steps, skipped, applied, moved, why, cmds);
}

async function sandboxDialog(topic, setId) {
  const mine = ++sbPoll;
  const redo = async () => {
    if (mine !== sbPoll) return;
    const o = await api('/api/sandbox?topic=' + encodeURIComponent(topic));
    render(o);
  };
  const render = o => {
    const rows = [h('div', { class: 'row dim' },
      'A Docker container where this patch set is applied to PostgreSQL master, built with assertions and ' +
      'debug info, and a server is started. The patch runs only in there: the container has no network, ' +
      'no access to your files, and limits on memory, CPU and processes.')];
    const buttons = [];
    let busy = false;
    if (!o.docker.ok) {
      rows.push(h('div', { class: 'error' }, o.docker.error + '\n' + o.docker.hint));
    } else if (!o.image.present) {
      const b = o.image.build;
      busy = b && b.state === 'running';
      rows.push(h('div', { class: 'row' }, 'The sandbox image ' + o.image.name + ' is not built yet. Building it ' +
        'downloads Debian and the PostgreSQL source and compiles master once: a few minutes and about 1.3 GB. ' +
        'Or run: pgthreads sandbox image build'));
      if (b) {
        rows.push(h('div', { class: 'row' }, 'Image build: ' + b.state + (b.seconds ? ' after ' + b.seconds + 's' : '')));
        if (b.error) rows.push(h('pre', { class: 'sb-why' }, b.error));
        if (b.log) rows.push(h('details', { open: busy }, h('summary', null, 'Build log'), h('pre', { class: 'sb-log' }, b.log)));
      }
      if (!busy) buttons.push(['Build image', async () => { await api('/api/sandbox/image', {}); await redo(); return true; }, true]);
    } else {
      const list = o.sandboxes;
      busy = list.some(s => s.state === 'creating');
      if (!list.length) rows.push(h('div', { class: 'row dim' }, 'No sandbox for this thread yet.'));
      rows.push(list.map(s => sbBox(s, redo)));
      rows.push(h('div', { class: 'row dim' },
        'Agents connected over MCP can do the same with sandbox_create and sandbox_exec. ' +
        'At most ' + o.limits.max + ' sandboxes at a time; each gets ' + o.limits.memory + ' of memory and ' +
        o.limits.cpus + ' CPUs.'));
      buttons.push(['Create sandbox for ' + setId, async () => {
        await api('/api/sandbox/create', { topic, set: setId });
        await redo();
        return true;
      }, true]);
    }
    showDialog('Sandbox for ' + topic, rows, buttons, true);
    if (busy) setTimeout(() => { if ($('#dlg').open) redo().catch(e => toast(String(e.message || e), true)); }, 1500);
  };
  await run(redo);
}
