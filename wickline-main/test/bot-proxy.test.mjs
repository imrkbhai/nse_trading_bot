// The bot proxy is restricted to the chart and Pine APIs and same-origin browser requests.
import assert from 'node:assert/strict';
import http from 'node:http';

const requests = [];
const upstream = http.createServer(async (req, res) => {
  let body = '';
  for await (const chunk of req) body += chunk;
  requests.push({ method: req.method, url: req.url, body });
  res.writeHead(200, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ ok: true }));
});
await new Promise((resolve) => upstream.listen(0, '127.0.0.1', resolve));
const upstreamPort = upstream.address().port;
process.env.WICKLINE_BOT_API = `http://127.0.0.1:${upstreamPort}`;

const { startServer } = await import(`../server.mjs?bot-proxy-test=${Date.now()}`);
const { server, port } = await startServer({ port: 0, host: '127.0.0.1' });
const base = `http://127.0.0.1:${port}`;
let failed = 0;
const test = async (name, fn) => {
  try { await fn(); console.log(`  ok   ${name}`); } catch (e) { failed++; console.log(`  FAIL ${name}\n       ${e.message}`); }
};

await test('health advertises the configured bot chart APIs', async () => {
  const r = await fetch(`${base}/api/health`);
  const body = await r.json();
  assert.ok(body.features.includes('bot-api'));
  assert.ok(body.features.includes('fyers'));
  assert.ok(body.features.includes('pine'));
});

await test('forwards allowlisted chart requests and query strings', async () => {
  const r = await fetch(`${base}/api/bot/chart/bars?provider=fyers&ticker=NSE%3ANIFTY&tf=5m`);
  assert.equal(r.status, 200);
  assert.equal((await r.json()).ok, true);
  assert.equal(requests[0].url.startsWith('/api/chart/bars?'), true);
  const query = new URLSearchParams(requests[0].url.split('?')[1]);
  assert.equal(query.get('ticker'), 'NSE:NIFTY');
});

await test('forwards Pine writes only from the same origin', async () => {
  const r = await fetch(`${base}/api/bot/pine/scripts/test-script`, {
    method: 'PUT',
    headers: { Origin: base, 'Content-Type': 'application/json' },
    body: JSON.stringify({ source: '//@version=6' }),
  });
  assert.equal(r.status, 200);
  assert.equal(requests[1].method, 'PUT');
  assert.equal(JSON.parse(requests[1].body).source, '//@version=6');
  const blocked = await fetch(`${base}/api/bot/pine/manifest`, { headers: { Origin: 'https://attacker.example' } });
  assert.equal(blocked.status, 403);
  assert.equal(requests.length, 2);
});

await test('forwards shared watchlist reads and writes only through the allowlist', async () => {
  const read = await fetch(`${base}/api/bot/watchlist`);
  assert.equal(read.status, 200, 'watchlist GET should be proxied');
  assert.equal(requests[2].url, '/api/watchlist');

  const add = await fetch(`${base}/api/bot/watchlist`, {
    method: 'POST',
    headers: { Origin: base, 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol: 'NSE:RELIANCE' }),
  });
  const addBody = await add.text();
  assert.equal(add.status, 200, `watchlist POST should be proxied: ${addBody}`);
  assert.equal(requests[3].method, 'POST');
  assert.equal(JSON.parse(requests[3].body).symbol, 'NSE:RELIANCE');

  const remove = await fetch(`${base}/api/bot/watchlist`, {
    method: 'DELETE',
    headers: { Origin: base, 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol: 'NSE:RELIANCE' }),
  });
  assert.equal(remove.status, 200, 'watchlist DELETE should be proxied');
  assert.equal(requests[4].method, 'DELETE');
  assert.equal(JSON.parse(requests[4].body).symbol, 'NSE:RELIANCE');
  assert.equal((await fetch(`${base}/api/bot/account`)).status, 404);
});

await test('does not expose arbitrary bot routes', async () => {
  assert.equal((await fetch(`${base}/api/bot/account`)).status, 404);
});

await new Promise((resolve) => server.close(resolve));
await new Promise((resolve) => upstream.close(resolve));
console.log(failed ? `\n${failed} failed` : '\nall passed');
process.exitCode = failed ? 1 : 0;
