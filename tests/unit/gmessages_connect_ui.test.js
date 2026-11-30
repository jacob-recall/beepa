import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../../shared/ui/connections.js', import.meta.url), 'utf8');
const helpers = fs.readFileSync(new URL('../../shared/ui/el.js', import.meta.url), 'utf8');
const sanitizerSource = helpers.slice(helpers.indexOf('function sanitize(s)'), helpers.indexOf('const txn ='));
const start = source.indexOf('async function runGmessagesConnect(');
const end = source.indexOf('// ---- one-click Instagram', start);
function element(tag, cls, text = '') {
  return { tag, text, children: [], style: {}, listeners: {}, value: '',
    classList: { add() {}, remove() {} },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    setAttribute() {}, addEventListener(event, cb) { this.listeners[event] = cb; }, focus() {} };
}
function fixture(replies) {
  const requests = [], statuses = [];
  const ctx = vm.createContext({ el: element, TypeError,
    updateCardStatus(logins, pill) { statuses.push({ logins, pill }); },
    GMSG_CONNECT_BASE: 'http://127.0.0.1:8020',
    GMSG_CONNECT_HEADERS: { 'Content-Type': 'application/json', 'X-Beepa-Connect': '1' },
    window: { open() { throw Error('Unexpected browser window'); } },
    sendCmd() { throw Error('Unexpected Matrix command'); },
    fetch: async (url, args) => {
      requests.push({ url, args });
      const next = url.endsWith('/status') ? { body: { logins: [{ name: 'fixture', state: 'CONNECTED' }] } } : replies.shift();
      assert(next, 'Unexpected request');
      return { ok: next.ok !== false, json: async () => next.body };
    },
  });
  vm.runInContext(sanitizerSource, ctx);
  vm.runInContext(source.slice(start, end), ctx);
  const btn = element('button'), out = element('div'), fallback = element('p');
  return { requests, statuses, btn, out, fallback, run: (session = null) => ctx.runGmessagesConnect(btn, out, fallback, session) };
}
{
  const f = fixture([{ body: { status: 'waiting', emoji: '🧢' } }, { body: { status: 'complete', account: 'fixture@example.test' } }]);
  await f.run();
  assert.equal(f.requests.length, 3);
  assert.equal(f.statuses[0].logins[0].state, 'CONNECTED');
  assert(f.requests[1].url.endsWith('/wait'));
  assert.match(f.out.children[0].text, /Connected as fixture@example.test/);
  assert.equal(f.btn.disabled, false);
}
{
  const f = fixture([{ body: { status: 'complete', account: 'fixture' } }]);
  await f.run();
  assert.equal(f.requests.length, 2, 'Complete login only needs a read-only status check');
  assert(f.requests[1].url.endsWith('/status'));
}
{
  const f = fixture([{ body: { status: 'session_required' } }, { body: { status: 'complete', account: 'fixture' } }]);
  await f.run();
  assert.equal(f.requests.length, 1);
  const input = f.out.children.find(x => x.tag === 'textarea');
  const submit = f.out.children.find(x => x.tag === 'button' && x.text === 'Continue connection');
  assert(input && submit);
  input.value = '["20261124","config response"]';
  submit.listeners.click();
  assert.equal(f.requests.length, 1, 'Page JSON must be rejected locally with instructions');
  assert(f.out.children.some(x => x.textContent?.includes('page response')));
  input.value = 'synthetic-private-request';
  submit.listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(input.value, '', 'Submitted credentials must leave the form');
  assert(f.requests[1].url.endsWith('/session'));
  assert.equal(JSON.parse(f.requests[1].args.body).session, 'synthetic-private-request');
  assert(!JSON.stringify(f.out).includes('synthetic-private-request'));
}
{
  const f = fixture([{ body: { status: 'waiting', emoji: '🧢' } },
    { ok: false, body: { status: 'failed', error: 'The phone received a different emoji. Start again and tap the emoji shown here in Beepa.' } }]);
  await f.run();
  assert.equal(f.out.children[0].text, 'The phone received a different emoji. Start again and tap the emoji shown here in Beepa.');
  assert.equal(f.btn.disabled, false);
}
console.log('Google Messages UI: saved-session, fresh-session, completion and failure checks passed.');
