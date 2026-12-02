let failed = 0;
const check = (name, condition, detail = '') => {
  if (condition) console.log(`  ok   ${name}`);
  else { failed++; console.log(`  FAIL ${name} ${detail}`); }
};

globalThis.window = { addEventListener() {} };
const values = new Map();
globalThis.localStorage = {
  getItem: (key) => values.get(key) || null,
  setItem: (key, value) => values.set(key, value),
};

const source = '//@version=5\nindicator("EMA")\nplot(close)\n';
const backend = new Map([['ema', source]]);
const requests = [];
const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});
globalThis.fetch = async (input, options = {}) => {
  const url = new URL(input, 'http://wickline.local');
  const method = options.method || 'GET';
  requests.push({ path: url.pathname, method });
  if (url.pathname === '/api/bot/pine/manifest') {
    return json([...backend].map(([id, script]) => ({ id, name: /indicator\("([^"]+)/.exec(script)?.[1] || id, script, language: 'pine' })));
  }
  if (url.pathname === '/api/bot/pine/scripts' && method === 'GET') {
    return json([...backend.keys()].map((id) => ({ id, title: id })));
  }
  if (url.pathname === '/api/bot/pine/slug') {
    return json({ id: url.searchParams.get('name').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') });
  }
  const match = /^\/api\/bot\/pine\/scripts\/([a-z0-9_-]+)$/.exec(url.pathname);
  if (!match) return json({ error: 'Unexpected test route' }, 404);
  const id = match[1];
  if (method === 'PUT') {
    const body = JSON.parse(options.body);
    backend.set(id, body.source);
    return json({ id, title: /indicator\("([^"]+)/.exec(body.source)?.[1] || id });
  }
  if (method === 'DELETE') {
    if (!backend.delete(id)) return json({ error: 'Missing script' }, 404);
    return json({ ok: true });
  }
  return json({ error: 'Unexpected method' }, 405);
};

const { scriptStore, syncPineScripts, savePineScript, deletePineScript } = await import('../public/js/scripts.js');

console.log('Pine store synchronization');
{
  const count = await syncPineScripts();
  const cached = scriptStore.get('pine:ema');
  check('manifest scripts load into the shared script store', count === 1 && cached?.language === 'pine'
    && cached.remoteId === 'ema' && cached.code === source);
}

console.log('Pine saves and deletes');
{
  const saved = await savePineScript({
    id: 'offline-pine', name: 'EMA', code: '//@version=5\nindicator("EMA copy")\nplot(close)\n',
  });
  check('a new script with a duplicate name gets a distinct remote slug', saved.id === 'offline-pine'
    && saved.remoteId === 'ema-2' && backend.has('ema') && backend.has('ema-2'));
  check('the local script retains its identity when it syncs', scriptStore.get('offline-pine')?.remoteId === 'ema-2');

  await savePineScript({
    id: 'pine:ema', remoteId: 'ema', name: 'EMA', code: '//@version=5\nindicator("EMA updated")\nplot(close)\n',
  });
  check('existing remote scripts update their own id', backend.get('ema').includes('EMA updated')
    && requests.some((request) => request.path.endsWith('/ema') && request.method === 'PUT'));

  await deletePineScript(scriptStore.get('pine:ema'));
  check('delete removes the remote script and its local cache', !backend.has('ema') && !scriptStore.get('pine:ema'));
}

console.log('offline Pine drafts');
{
  scriptStore.save({ id: 'offline-draft', name: 'Draft', code: source, language: 'pine', syncPending: true });
  await syncPineScripts();
  const draft = scriptStore.get('offline-draft');
  check('pending local drafts sync on the next successful manifest load', draft?.remoteId === 'draft'
    && draft.syncPending === false && backend.has('draft'));
}

console.log(failed ? `\n${failed} FAILED` : '\nall passed');
process.exit(failed ? 1 : 0);
