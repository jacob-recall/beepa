// Relocated verbatim from hub/site/app.js (PLAN-MASTER-SYNC-IMPL P1.2).
// Shared ES module. Logic unchanged; only import/export + shared-state (S) access added.

import { nativeOnly, helperBase } from '../installation.js';
import { $, el, sanitize, sanitizeLine } from './el.js';
import { ROOMID_RE, api } from '../matrix/client.js';
import { GMSG, IG, IMSG, LI, PLANNED_SOURCES, SOURCES, TW, WA, clearQR, groupsFor, redactMgmtEvent, sendCmd, sendSecretToMgmt, sendStatusRefresh } from './sources.js';
import { S, runtime } from '../state.js';
import { discordCard } from './discord.js';

// ---- console ----
function logConsole(who, text, srcId) {
  const c = $('console');
  if (!c) return;
  const entry = el('div', 'entry');
  const label = who === 'you' ? 'you' : who === 'error' ? 'error' : (srcId || 'bridge');
  entry.appendChild(el('span', 'who' + (who === 'you' ? ' you' : ''), label + '  '));
  entry.appendChild(el('span', who === 'error' ? 'error' : '', text));
  c.appendChild(entry);
  while (c.childElementCount > 200) c.removeChild(c.firstElementChild);
  c.scrollTop = c.scrollHeight;
}

// ---- pasted-session credential cleanup -----------------------------------
// A pasted Instagram/LinkedIn/X session is a bearer credential. It is sent
// through the C-1 mgmt guard, then the leaked message event is redacted in-app
// with the user's own token (redactMgmtEvent). If that auto-redaction fails, we
// do NOT tell the user to go delete it "in Element" — Element is no longer on
// the daily path — but instead offer a one-click IN-APP retry that re-issues the
// redaction. Only if THAT also fails do we point at the opt-in Element escape
// hatch as a last resort. No credential is retained here: the `secret` is nulled
// by the caller; this only carries the room+event id of the message to delete.
const ESCAPE_HINT = 'Bring up the opt-in Element escape hatch ' +
  '(docker compose --profile escape up -d element) and delete your pasted message there.';

// Remove any in-app redaction-retry UI previously appended after `warnEl`
// (called when a submit handler resets its warning area).
function clearRedactRetry(warnEl) {
  const box = warnEl && warnEl.nextElementSibling;
  if (box && box.classList.contains('redact-retry')) box.remove();
}

// Show the in-app "Delete it now" retry for a credential event that was sent but
// whose auto-redaction did not confirm. On success it clears the warning and
// calls onCleared (e.g. to hide the paste UI); on a failed retry it reveals the
// escape-hatch last resort. Reuses a single sibling container so repeated
// failures never stack buttons. All nodes are el()/textContent — no innerHTML.
function showRedactFailure(warnEl, roomId, eventId, onCleared) {
  const host = warnEl && warnEl.parentNode;
  if (!host) return;
  warnEl.textContent = 'Your pasted session was sent but has not yet been deleted from the bridge room.';
  warnEl.classList.remove('hidden');
  let box = warnEl.nextElementSibling;
  if (!box || !box.classList.contains('redact-retry')) {
    box = el('div', 'redact-retry');
    host.insertBefore(box, warnEl.nextSibling);
  }
  box.replaceChildren();
  const btn = el('button', 'primary', 'Delete it now');
  btn.type = 'button';
  btn.style.width = 'auto';
  const last = el('p', 'muted hidden', 'Still not deleted. ' + ESCAPE_HINT);
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      await redactMgmtEvent(roomId, eventId);
      warnEl.textContent = 'Deleted. Your pasted session is no longer stored in the bridge room.';
      warnEl.classList.remove('hidden');
      box.remove();
      if (typeof onCleared === 'function') onCleared();
    } catch (e) {
      last.classList.remove('hidden');
      btn.disabled = false;
    }
  });
  box.appendChild(btn);
  box.appendChild(last);
}

function setButtonsDisabled(v) {
  for (const b of document.querySelectorAll('#command-groups button, .bridge-actions button, .startable')) {
    b.disabled = v;                                 // capability-disabled controls are excluded
  }
}
function setLoginFlow(active) {
  S.loginFlowActive = active;
  const btn = $('btn-cancel-login');
  if (btn) btn.classList.toggle('hidden', !active);
  const gmBtn = $('btn-gmsg-cancel-login');
  if (gmBtn) gmBtn.classList.toggle('hidden', !active);
  if (!active) clearQR();
}

// ---- WhatsApp / Google Messages Connections card status ----
let platformRailHook = null;
function setPlatformRailHook(fn) { platformRailHook = typeof fn === 'function' ? fn : null; }
function notifyPlatformRail() { if (platformRailHook) platformRailHook(); }

const PILL_SOURCE = {
  'wa-status': 'whatsapp', 'gmsg-status': 'gmessages', 'ig-status': 'instagram',
  'li-status': 'linkedin', 'tw-status': 'twitter',
};

// #3: a transient per-source UI phase so the connect action gives immediate,
// legible feedback — "Connecting…" while it runs, then "importing conversations"
// after it succeeds — that a mid-flight list-logins refresh won't clobber.
// Phases auto-clear so a pill never sticks: 'connecting' after 30s, 'importing'
// after 60s, each then restoring the real login status via list-logins.
const SOURCE_PILL = { whatsapp: 'wa-status', gmessages: 'gmsg-status', instagram: 'ig-status', linkedin: 'li-status', twitter: 'tw-status' };
const sourcePhase = {};
const sourcePhaseTimer = {};
function renderSourcePill(sourceId) {
  const pill = $(SOURCE_PILL[sourceId] || '');
  if (!pill) return;
  const phase = sourcePhase[sourceId];
  if (phase !== 'connecting' && phase !== 'importing') return;
  pill.classList.remove('ok', 'stale');
  pill.classList.add('busy');
  pill.textContent = phase === 'connecting' ? 'Connecting…' : 'Connected — importing conversations…';
}
function setSourcePhase(sourceId, phase) {
  if (!sourceId) return;
  if (sourcePhaseTimer[sourceId]) { clearTimeout(sourcePhaseTimer[sourceId]); sourcePhaseTimer[sourceId] = null; }
  sourcePhase[sourceId] = (phase === 'connecting' || phase === 'importing') ? phase : undefined;
  if (sourcePhase[sourceId]) {
    renderSourcePill(sourceId);
    sourcePhaseTimer[sourceId] = setTimeout(() => {
      sourcePhase[sourceId] = undefined; sourcePhaseTimer[sourceId] = null;
      sendCmd(sourceId, 'list-logins');            // restore the real login status
    }, phase === 'importing' ? 60000 : 30000);
  } else {
    sendCmd(sourceId, 'list-logins');
  }
}

// A bridge login is only healthily connected when the bridge reports CONNECTED.
// BAD_CREDENTIALS / LOGGED_OUT mean the stored session is dead and the user must
// re-pair (reset the sync) — surfaced distinctly so a stale login never reads as
// "Connected". Other non-connected states (CONNECTING / TRANSIENT_DISCONNECT /
// UNKNOWN_ERROR) are transient and shown as "reconnecting", not a reset prompt.
const NEEDS_RESET = new Set(['BAD_CREDENTIALS', 'LOGGED_OUT']);
function updateCardStatus(logins, pillId, discId) {
  const sourceId = PILL_SOURCE[pillId || 'wa-status'];
  // With more than one login for an account (e.g. a fresh re-connect left the
  // previous dead session behind), report the HEALTHIEST: a CONNECTED login
  // wins over a transient one, which wins over a BAD_CREDENTIALS/LOGGED_OUT one
  // — otherwise a stale leftover would mask a working new session.
  const login = logins.find(l => l.state === 'CONNECTED')
             || logins.find(l => !NEEDS_RESET.has(l.state))
             || (logins.length ? logins[0] : null);
  const state = login ? login.state : null;
  const healthy = state === 'CONNECTED';
  if (sourceId && runtime[sourceId]) {
    runtime[sourceId].connected = healthy;
    // #4: per-conversation reconnect flag reads this — a dead login (needs
    // re-pair) marks every conversation from this source as needing reconnect.
    runtime[sourceId].needsReconnect = !!(login && NEEDS_RESET.has(state));
  }
  const pill = $(pillId || 'wa-status');
  const disc = discId ? $(discId) : null;
  const phase = sourceId ? sourcePhase[sourceId] : undefined;   // #3: transient connect/import phase
  if (pill) {
    pill.classList.remove('ok', 'stale', 'busy');
    if (phase === 'connecting') {
      pill.textContent = 'Connecting…';
      pill.classList.add('busy');
    } else if (phase === 'importing') {
      pill.textContent = 'Connected — importing conversations…';
      pill.classList.add('busy');
    } else if (healthy) {
      pill.textContent = 'Connected: ' + login.name;
      pill.classList.add('ok');
    } else if (login && NEEDS_RESET.has(state)) {
      pill.textContent = 'Sync stale — reset needed (' + state + ')';
      pill.classList.add('stale');           // re-pair via the steps in this card
    } else if (login) {
      pill.textContent = 'Reconnecting… (' + state + ')';
      pill.classList.add('stale');
    } else {
      pill.textContent = 'Not connected';
    }
    if (disc) {
      if (login) { disc.classList.remove('hidden'); disc.dataset.loginId = login.id; }
      else disc.classList.add('hidden');
    }
  }
  notifyPlatformRail();
}

// ---- iMessage Connections card (Phase 2 B2 / P2.5) ----
// Renders the bot's plain-text checklist reply via sanitize + textContent.
// F0: the daemon's `status` reply ends with "Delivery journal: {json}". Turn
// that into one readable health line (counts + relative times only). Pure;
// returns null when the line is not the journal or is malformed.
function imsgHealthLine(line, now) {
  if (typeof line !== 'string' || line.indexOf('Delivery journal:') !== 0) return null;
  let j;
  try { j = JSON.parse(line.slice('Delivery journal:'.length).trim()); } catch (e) { return null; }
  return imsgHealthSummary(j, now);
}
// Freshness + one-line summary for the daemon's com.jkali.imessage_health
// room state (F0). Pure. null when the content is not an object.
function imsgHealthFromState(content, now) {
  if (!content || typeof content !== 'object') return null;
  const age = typeof content.updated_at === 'number' ? Math.max(0, now / 1000 - content.updated_at) : null;
  const fresh = age !== null && age < 180;
  const head = age === null ? 'Daemon has not reported yet'
    : fresh ? 'Daemon reporting (' + Math.round(age) + 's ago)'
    : 'Daemon NOT reporting for ' + (age < 3600 ? Math.round(age / 60) + 'm' : Math.round(age / 3600) + 'h') + ' — is it running?';
  const poll = content.poll_ok === false ? ' · last Messages poll failed (' + sanitizeLine(String(content.poll_error || 'error')) + ')' : '';
  const summary = imsgHealthSummary(content, now);
  return { text: head + poll + (summary ? ' · ' + summary : ''), fresh, pollOk: content.poll_ok !== false };
}
function imsgHealthSummary(j, now) {
  if (!j || typeof j !== 'object') return null;
  const out = (j.outbound && typeof j.outbound === 'object') ? j.outbound : {};
  const n = (k) => (typeof out[k] === 'number' ? out[k] : 0);
  const rel = (ts) => {
    if (typeof ts !== 'number' || !ts) return 'never';
    const d = Math.max(0, now / 1000 - ts);
    return d < 60 ? Math.round(d) + 's ago' : d < 3600 ? Math.round(d / 60) + 'm ago' : d < 86400 ? Math.round(d / 3600) + 'h ago' : Math.round(d / 86400) + 'd ago';
  };
  const parts = ['Sends: ' + n('confirmed') + ' confirmed'];
  if (n('refused')) parts.push(n('refused') + ' refused');
  if (n('retryable')) parts.push(n('retryable') + ' retrying');
  if (n('ambiguous')) parts.push(n('ambiguous') + ' uncertain');
  parts.push('last send ' + rel(j.last_outbound_ts));
  parts.push('last inbound ' + rel(j.last_inbound_ts));
  if (typeof j.chats_mapped === 'number') parts.push(j.chats_mapped + ' chats');
  const count = v => Number.isSafeInteger(v) && v >= 0 ? v : null;
  const inbound = j.inbound && typeof j.inbound === 'object' ? j.inbound : null;
  const total = count(j.inbound_pending) ?? (inbound ? Object.values(inbound).reduce((sum, v) => sum + (count(v) ?? 0), 0) : null);
  const unavailable = count(j.inbound_source_unavailable) ?? (inbound ? count(inbound.source_unavailable) ?? 0 : null);
  const retryable = count(j.inbound_retryable) ?? (total !== null && unavailable !== null ? total - unavailable : null);
  if (total > 0 && retryable !== null && unavailable !== null && retryable + unavailable === total) {
    if (retryable > 0) parts.push(retryable + ' imports waiting to retry');
    if (unavailable > 0) parts.push(unavailable + ' source messages unavailable');
  } else if (total > 0) parts.push(total + ' unresolved imports (reason unavailable)');
  if (count(j.inbound_refused_components) > 0) parts.push(j.inbound_refused_components + ' attachment components skipped (not retrying)');
  if (count(j.poll_failed_chats) > 0) parts.push(j.poll_failed_chats + ' conversation scans failed');
  return parts.join(' · ');
}

// Read the daemon's health STATE from its verified management room (the room
// resolveImsgMgmt already pinned), render it, and keep it fresh every 30s
// while the card exists. Read-only GET through api(); the daemon's loopback
// /health is outside the CSP on purpose, so this is the one path.
let imsgHealthTimer = null;
async function refreshImsgHealth() {
  const node = $('imsg-health');
  if (!node) return;
  const mid = runtime.imessage.mgmtRoomId;
  if (!mid || !ROOMID_RE.test(mid)) { node.textContent = 'Daemon health: management room not set up yet.'; return; }
  let content = null;
  try {
    content = await api('GET', '/_matrix/client/v3/rooms/' + encodeURIComponent(mid) + '/state/com.jkali.imessage_health/');
  } catch (e) {
    const code = e && typeof e.status === 'number' ? e.status : 0;
    node.textContent = code === 404 ? 'Daemon health: no report yet (daemon older than this app, or not running).' : 'Daemon health: could not read.';
    node.classList.add('warn');
    return;
  }
  const h = imsgHealthFromState(content, Date.now());
  if (!h) { node.textContent = 'Daemon health: unreadable report.'; node.classList.add('warn'); return; }
  node.textContent = 'Daemon health: ' + h.text;
  node.classList.toggle('warn', !h.fresh || !h.pollOk);
}
function startImsgHealthLoop() {
  refreshImsgHealth().catch(() => {});
  if (imsgHealthTimer) return;
  imsgHealthTimer = setInterval(() => { if ($('imsg-health')) refreshImsgHealth().catch(() => {}); }, 30000);
}

function updateImsgCard(rawBody) {
  const ul = $('imsg-checklist');
  if (!ul) return;
  ul.replaceChildren();
  const clean = sanitize(rawBody);                 // keeps \n; strips controls/bidi
  const lines = clean.split('\n').map(l => l.trim()).filter(Boolean);
  for (const line of lines) {
    const health = imsgHealthLine(line, Date.now());
    ul.appendChild(el('li', health ? 'imsg-health' : '', health || sanitize(line)));
  }
  const pill = $('imsg-status');
  if (pill) {
    // The daemon marks each permission [ok] / [--] (definitely missing) / [??]
    // (can't probe). Full Disk Access is the one that must be [ok] for the
    // bridge to read Messages; Accessibility/Automation are unprobeable ([??])
    // and only matter for SENDING, so "unknown" is NOT "not set up". Ready =
    // at least one [ok] and no definite [--] failure. (The daemon emits these
    // markers, never the ✓/✗ this used to look for — hence the pill never lit.)
    const hasStatus = /\[(ok|--|\?\?)\]/.test(clean);
    const failed = /\[--\]/.test(clean);
    const ok = /\[ok\]/.test(clean) && !failed;
    pill.textContent = !hasStatus ? 'No status yet' : (ok ? 'Ready' : 'Setup needed');
    pill.classList.toggle('ok', ok);
    runtime.imessage.connected = ok;
    notifyPlatformRail();
  }
}

// Confirmation modal; type-to-confirm for the most destructive actions.
// `typed`: falsy = no typing; a STRING = the exact word that must be typed
// (case-sensitive); `true` = the legacy word 'delete'. The word is shown in
// the input's placeholder so the confirm never depends on the caller having
// spelled it out in `text` as well.
function confirmModal(title, text, typed) {
  const word = (typeof typed === 'string' && typed) ? typed : (typed ? 'delete' : null);
  return new Promise((resolve) => {
    $('modal-title').textContent = title;
    $('modal-text').textContent = text;
    const input = $('modal-input');
    input.value = '';
    input.placeholder = word ? 'type ' + word : '';
    input.classList.toggle('hidden', !word);
    $('modal-backdrop').classList.remove('hidden');
    const done = (ok) => {
      $('modal-backdrop').classList.add('hidden');
      $('modal-ok').onclick = null; $('modal-cancel').onclick = null;
      resolve(ok);
    };
    $('modal-ok').onclick = () => {
      if (word && input.value !== word) return;
      done(true);
    };
    $('modal-cancel').onclick = () => done(false);
  });
}

// ---- one-click Google Messages connect (loopback helper on :8020) ----------
// The helper is a local-only service that reuses saved sessions + drives the
// bridge login on the browser's behalf. We reach it with fetch() (NOT api(),
// which targets the Matrix homeserver). The custom X-Beepa-Connect header +
// application/json content-type force a CORS preflight, and the helper only
// echoes this app's origin — so only this local app can drive a connect.
const GMSG_CONNECT_BASE = helperBase('gmessages');
const GMSG_CONNECT_HEADERS = { 'Content-Type': 'application/json', 'X-Beepa-Connect': '1' };

async function runGmessagesConnect(btn, out, fallback, session = null) {
  btn.disabled = true;
  fallback.classList.add('hidden');
  out.replaceChildren();
  out.appendChild(el('p', 'muted', 'Checking your Google Messages connection…'));
  const request = async (step, body) => {
    const response = await fetch(GMSG_CONNECT_BASE + '/connect/gmessages/' + step,
      { method: 'POST', headers: GMSG_CONNECT_HEADERS, body: JSON.stringify(body) });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(sanitize(String(result.error || 'Google Messages connection failed.')));
    return result;
  };
  try {
    let result = await request(session === null ? 'start' : 'session',
      session === null ? {} : { session });
    session = null;
    out.replaceChildren();
    if (result.status === 'session_required') {
      out.appendChild(el('p', 'muted',
        'Google needs a fresh sign-in. Open a private Firefox window, sign into one Google account using the link below, and stay on that page.'));
      const signInURL = 'https://accounts.google.com/AccountChooser?continue=https://messages.google.com/web/config';
      const address = el('input', '');
      address.type = 'text';
      address.readOnly = true;
      address.value = signInURL;
      address.setAttribute('aria-label', 'Google sign-in URL for a private window');
      address.style.width = '100%';
      out.appendChild(address);
      const copyLink = el('button', '', 'Copy sign-in link');
      copyLink.addEventListener('click', async () => {
        try { await navigator.clipboard.writeText(signInURL); copyLink.textContent = 'Link copied'; }
        catch { address.focus(); address.select(); }
      });
      out.appendChild(copyLink);
      out.appendChild(el('p', 'muted',
        'A page of JSON is expected after sign-in. Keep that page open. If it lists multiple accounts, use a fresh private session signed into only the account you want to connect.'));
      out.appendChild(el('p', 'muted',
        'Open Developer Tools → Network, reload, then right-click the config request and choose Copy → Copy as cURL (bash). Paste the copied request below, not the JSON displayed on the page. Beepa uses it only to connect; it is not a chat message.'));
      const input = el('textarea', '');
      input.setAttribute('aria-label', 'Private Google session request');
      input.setAttribute('autocomplete', 'off');
      input.spellcheck = false;
      input.maxLength = 60000;
      input.rows = 3;
      out.appendChild(input);
      const inputError = el('p', 'error');
      out.appendChild(inputError);
      const submit = el('button', 'primary', 'Continue connection');
      submit.addEventListener('click', () => {
        const value = input.value.trim();
        if (!value) { input.focus(); return; }
        if (value.startsWith('[')) {
          inputError.textContent = 'That is the page response. Copy the config request from the Network panel as cURL; the copied text should start with curl.';
          input.value = '';
          input.focus();
          return;
        }
        input.value = '';
        runGmessagesConnect(btn, out, fallback, value);
      });
      out.appendChild(submit);
      return;
    }
    if (result.status === 'waiting' && result.emoji) {
      out.appendChild(el('p', 'muted', 'On your phone, open Google Messages and tap this emoji:'));
      const emoji = el('div', 'gmsg-emoji', sanitizeLine(String(result.emoji)));
      emoji.style.cssText = 'font-size:32px;line-height:1.2;margin:6px 0;';
      out.appendChild(emoji);
      out.appendChild(el('p', 'muted', 'Waiting for confirmation on your phone…'));
      result = await request('wait', {});
    }
    out.replaceChildren();
    if (result.status !== 'complete') throw new Error('Google Messages did not finish connecting. Try again.');
    const account = result.account ? ' as ' + sanitizeLine(String(result.account)) : '';
    out.appendChild(el('p', '', 'Connected' + account + '. Your chats will sync shortly.'));
    await refreshGmessagesStatus();
  } catch (error) {
    out.replaceChildren();
    if (error instanceof TypeError) {
      out.appendChild(el('p', 'error', 'Could not reach the connection helper. Check that Beepa is running.'));
      fallback.classList.remove('hidden');
    } else {
      out.appendChild(el('p', 'error', sanitize(error.message) || 'Google Messages connection failed.'));
    }
  } finally {
    session = null;
    btn.disabled = false;
  }
}

async function refreshGmessagesStatus() {
  try {
    const response = await fetch(GMSG_CONNECT_BASE + '/connect/gmessages/status',
      { method: 'POST', headers: GMSG_CONNECT_HEADERS, body: '{}' });
    const data = await response.json();
    if (!response.ok || !Array.isArray(data.logins)) throw new Error('status unavailable');
    updateCardStatus(data.logins, 'gmsg-status');
  } catch {
    updateCardStatus([{ name: '', state: 'UNKNOWN_ERROR' }], 'gmsg-status');
  }
}

// ---- one-click Instagram / LinkedIn / X connect (loopback helper on :8021) --
// twitter/linkedin complete SERVER-SIDE in the helper — the session never
// reaches the browser. instagram has no bridge provisioning login, so the
// helper returns its cookie blob for us to submit through the SAME guarded
// management-room path the paste box uses (sendSecretToMgmt + immediate
// redact). If the helper is unreachable, we reveal the paste box as fallback.
// The connect helper binds 127.0.0.1:8021, falling back to 8022-8025 if that
// port is held by another process; it publishes its chosen loopback base in
// apps/user/connect.local.json (fetched same-origin via CSP 'self'). Discover +
// cache it; a missing/invalid file falls back to the default so the normal case
// is unchanged. The CSP whitelists the whole range so any chosen port is allowed.
let _sessionConnectBase = null;
async function sessionConnectBase() {
  if (_sessionConnectBase) return _sessionConnectBase;
  try {
    const r = await fetch('connect.local.json', { cache: 'no-store' });
    if (r.ok) {
      const j = await r.json();
      if (j && typeof j.base === 'string' && /^http:\/\/127\.0\.0\.1:\d+$/.test(j.base)) {
        _sessionConnectBase = j.base; return _sessionConnectBase;
      }
    }
  } catch (e) { /* fall back to the default below */ }
  _sessionConnectBase = helperBase('session');
  return _sessionConnectBase;
}
const SESSION_CONNECT_HEADERS = { 'Content-Type': 'application/json', 'X-Beepa-Connect': '1' };

// Degrade to the paste flow: arm the bot's login mode FIRST (the mgmt-room
// login command must precede the pasted cookies, or the bot ignores them),
// then reveal the paste fallback and show `msg`. Shared by both failure
// paths below — an unreachable helper (catch) and a helper-side HTTP error
// (!r.ok) — so a paste afterward is never silently ignored in either case.
async function revealPasteFallback(net, pasteEl, loginCmd, warnEl, msg) {
  if (loginCmd) { try { await sendCmd(net, loginCmd); } catch (_) {} }
  pasteEl.classList.remove('hidden');
  warnEl.textContent = msg;
  warnEl.classList.remove('hidden');
}

async function runSessionConnect(net, siteUrl, warnEl, pasteEl, onDone, loginCmd) {
  if (S.busy) return;
  setSourcePhase(net, 'connecting');               // #3: immediate "Connecting…" feedback
  warnEl.classList.add('hidden'); warnEl.textContent = '';
  clearRedactRetry(warnEl);
  // Open the site first so the session cookies exist for the helper to read.
  window.open(siteUrl, '_blank', 'noopener');
  let start;
  try {
    const r = await fetch((await sessionConnectBase()) + '/connect/' + net + '/start',
      { method: 'POST', headers: SESSION_CONNECT_HEADERS, body: '{}' });
    start = await r.json().catch(() => ({}));
    if (!r.ok) {
      // Helper responded with an error — degrade to the paste flow exactly
      // like an unreachable helper does, so a subsequently pasted session
      // isn't silently ignored (the bot must be armed for login first).
      const msg = /session not found/i.test(String(start && start.error || ''))
        ? 'Finish signing in on the tab that opened, then click Connect again — or paste your session below.'
        : (sanitizeLine(String(start && start.error || '')) || 'Could not connect — paste your session below instead.');
      await revealPasteFallback(net, pasteEl, loginCmd, warnEl, msg);
      setSourcePhase(net, null);
      return;
    }
  } catch (e) {
    // Helper not running / unreachable — same degrade-to-paste path.
    await revealPasteFallback(net, pasteEl, loginCmd, warnEl,
      'One-click helper not reachable — paste your session below instead.');
    setSourcePhase(net, null);
    return;
  }

  if (start && start.status === 'complete') {
    // twitter / linkedin: done server-side; the session never touched the browser.
    if (typeof onDone === 'function') onDone();
    setSourcePhase(net, 'importing');              // #3: show "importing conversations…"
    sendCmd(net, 'list-logins');
    return;
  }

  if (start && start.status === 'input_required') {
    // The login needs one more interactive value the cookies can't supply
    // (X's XChat passcode). Ask for it in the card and submit via /input —
    // the value rides browser -> loopback -> bridge only, never a Matrix room.
    promptSessionInput(net, start, warnEl, onDone);
    return;
  }

  if (start && start.status === 'cookies' && start.cookies) {
    // instagram: submit the returned blob through the guarded mgmt path, then
    // redact it — identical handling to the paste box. The value lives only in
    // this scope and is nulled after the send.
    S.busy = true; setButtonsDisabled(true);
    let secret = String(start.cookies);
    try {
      if (loginCmd) await sendCmd(net, loginCmd);   // put the bot in login mode
      const sent = await sendSecretToMgmt(net, secret);
      secret = null;
      if (!sent || !sent.eventId) {
        warnEl.textContent = 'Sent, but the bridge did not return a message id, so it cannot be auto-deleted. ' + ESCAPE_HINT;
        warnEl.classList.remove('hidden');
      } else {
        try { await redactMgmtEvent(sent.roomId, sent.eventId); if (typeof onDone === 'function') onDone(); setSourcePhase(net, 'importing'); }
        catch (e) { showRedactFailure(warnEl, sent.roomId, sent.eventId, onDone); }
      }
    } catch (e) {
      secret = null;
      warnEl.textContent = 'Could not send the session: ' + String(e.message || e);
      warnEl.classList.remove('hidden');
      setSourcePhase(net, null);
    } finally {
      S.busy = false; setButtonsDisabled(false);
      sendCmd(net, 'list-logins');
    }
    return;
  }

  // status: failed
  warnEl.textContent = 'Could not connect (the session may be stale — sign in again and retry).';
  warnEl.classList.remove('hidden');
  sendCmd(net, 'list-logins');
}

// Render the interactive step the bridge asked for (e.g. X's XChat passcode)
// as fields inside the bridge card, and submit them to the helper's /input
// endpoint. Mounts on the card (not the hidden paste box) so it is always
// visible. Values are treated like passwords: never echoed back, cleared from
// the inputs before the network call, and dropped after. textContent/el() only.
function promptSessionInput(net, start, warnEl, onDone) {
  const mount = (warnEl.closest && warnEl.closest('.bridge-card')) || warnEl.parentNode;
  const prev = mount.querySelector('.sc-input');   // one prompt at a time
  if (prev) prev.remove();

  const box = el('div', 'sc-input');
  box.style.cssText = 'margin-top:10px;';
  if (start.instructions) box.appendChild(el('p', 'muted', sanitize(String(start.instructions))));

  const inputs = [];
  const fields = Array.isArray(start.fields) ? start.fields : [];
  for (const f of fields) {
    if (!f || !f.id) continue;
    const label = el('label', 'muted', sanitizeLine(String(f.name || f.id)));
    label.style.cssText = 'display:block;margin-top:6px;';
    const inp = el('input');
    const kind = (String(f.type || '') + ' ' + String(f.id || '')).toLowerCase();
    // Every field in a bridge login step is a credential, so mask by default;
    // only obviously-plain identifiers get a visible text box.
    const isPlain = /^(text|email|username|user|phone|tel|url|name)$/.test(String(f.type || '').toLowerCase());
    inp.type = isPlain ? 'text' : 'password';
    inp.autocomplete = 'off';
    inp.spellcheck = false;
    if (/code|pin|otp|2fa/.test(kind)) inp.inputMode = 'numeric';
    inp.style.cssText = 'width:100%;box-sizing:border-box;margin-top:4px;';
    label.appendChild(inp);
    box.appendChild(label);
    inputs.push([String(f.id), inp]);
  }

  const warn = el('p', 'error hidden');
  warn.style.cssText = 'margin:6px 0 0;';
  const submit = el('button', 'primary', 'Submit');
  submit.style.width = 'auto';
  const row = el('div', 'bridge-actions');
  row.appendChild(submit);
  box.appendChild(row);
  box.appendChild(warn);
  mount.appendChild(box);
  if (inputs.length) inputs[0][1].focus();

  submit.addEventListener('click', async () => {
    if (S.busy) return;
    warn.classList.add('hidden'); warn.textContent = '';
    const values = {};
    for (const [id, inp] of inputs) values[id] = inp.value;
    for (const [, inp] of inputs) inp.value = '';   // clear the credential immediately
    S.busy = true; setButtonsDisabled(true); submit.disabled = true;
    try {
      const r = await fetch((await sessionConnectBase()) + '/connect/' + net + '/input',
        { method: 'POST', headers: SESSION_CONNECT_HEADERS,
          body: JSON.stringify({ login_id: start.login_id, step_id: start.step_id, values }) });
      const res = await r.json().catch(() => ({}));
      if (res && res.status === 'complete') {
        box.remove();
        if (typeof onDone === 'function') onDone();
      } else if (res && res.status === 'input_required') {
        box.remove();
        promptSessionInput(net, res, warnEl, onDone);   // bridge wants another step
      } else {
        warn.textContent = 'That didn’t work — check the value and try again.';
        warn.classList.remove('hidden');
      }
    } catch (e) {
      warn.textContent = 'Could not submit — the one-click helper may have stopped.';
      warn.classList.remove('hidden');
    } finally {
      S.busy = false; setButtonsDisabled(false); submit.disabled = false;
      sendCmd(net, 'list-logins');
    }
  });
}

let connectionsBuilt = false;

function ensureConnections() {
  if (!connectionsBuilt) buildConnections();
}

// ---- Connections view ----
function buildConnections() {
  const holder = $('bridge-cards');
  if (!holder) return;
  holder.replaceChildren();
  holder.appendChild(discordCard(sessionConnectBase, confirmModal));

  // WhatsApp card
  const wa = el('div', 'bridge-card settings-bridge');
  wa.id = 'bridge-card-whatsapp';
  const waHead = el('div', 'bridge-head');
  waHead.appendChild(el('span', 'bridge-name', WA.label));
  const waPill = el('span', 'status-pill', 'Checking…');
  waPill.id = 'wa-status';
  waHead.appendChild(waPill);
  wa.appendChild(waHead);
  wa.appendChild(el('p', 'muted', WA.blurb));

  const waActions = el('div', 'bridge-actions');
  const connect = el('button', 'primary', 'Connect (scan QR)');
  connect.style.width = 'auto';
  connect.addEventListener('click', () => sendCmd('whatsapp', 'login qr'));
  waActions.appendChild(connect);

  const cancel = el('button', '', 'Cancel login');
  cancel.id = 'btn-cancel-login';
  cancel.classList.add('hidden');
  cancel.addEventListener('click', () => sendCmd('whatsapp', 'cancel'));
  waActions.appendChild(cancel);

  const disc = el('button', 'danger', 'Disconnect');
  disc.id = 'btn-disconnect';
  disc.classList.add('hidden');
  disc.addEventListener('click', async () => {
    const id = disc.dataset.loginId;
    if (!id) return;
    if (await confirmModal('Disconnect WhatsApp?',
      'This unlinks the bridge from your WhatsApp account. Bridged rooms stay until deleted.', false)) {
      await sendCmd('whatsapp', 'logout ' + id);
      sendStatusRefresh();
    }
  });
  waActions.appendChild(disc);

  const refresh = el('button', '', 'Refresh status');
  refresh.addEventListener('click', sendStatusRefresh);
  waActions.appendChild(refresh);
  wa.appendChild(waActions);

  const qrBox = el('div', 'qr-box hidden');
  qrBox.id = 'qr-box';
  wa.appendChild(qrBox);
  holder.appendChild(wa);

  // iMessage card (B2 hub-side)
  const im = el('div', 'bridge-card settings-bridge');
  im.id = 'bridge-card-imessage';
  const imHead = el('div', 'bridge-head');
  imHead.appendChild(el('span', 'bridge-name', IMSG.label));
  const imPill = el('span', 'status-pill', 'Checking…');
  imPill.id = 'imsg-status';
  imHead.appendChild(imPill);
  im.appendChild(imHead);
  im.appendChild(el('p', 'muted', IMSG.blurb));

  const imActions = el('div', 'bridge-actions');
  const setup = el('button', 'primary', 'Set up iMessage');
  setup.style.width = 'auto';
  setup.addEventListener('click', () => sendCmd('imessage', 'setup'));
  imActions.appendChild(setup);

  const imStatus = el('button', '', 'Check status');
  imStatus.addEventListener('click', () => sendCmd('imessage', 'status'));
  imActions.appendChild(imStatus);
  im.appendChild(imActions);

  const health = el('p', 'muted imsg-health-line');
  health.id = 'imsg-health';
  health.textContent = 'Daemon health: waiting for its first report…';
  im.appendChild(health);
  const checklist = el('ul', 'checklist');
  checklist.id = 'imsg-checklist';
  im.appendChild(checklist);
  holder.appendChild(im);
  startImsgHealthLoop();

  if (nativeOnly()) {
    wa.remove();
    connectionsBuilt = true;
    return;
  }

  // Google Messages uses the existing bridge session first. A fresh session,
  // if needed, goes only to the guarded loopback helper, never a Matrix room.
  // All output uses el()/textContent/sanitizeLine, never innerHTML.
  const gm = el('div', 'bridge-card settings-bridge');
  gm.id = 'bridge-card-gmessages';
  const gmHead = el('div', 'bridge-head');
  gmHead.appendChild(el('span', 'bridge-name', GMSG.label));
  const gmPill = el('span', 'status-pill', 'Checking…');
  gmPill.id = 'gmsg-status';
  gmHead.appendChild(gmPill);
  gm.appendChild(gmHead);
  gm.appendChild(el('p', 'muted', GMSG.blurb));

  const gmActions = el('div', 'bridge-actions');
  const gmConnect = el('button', 'primary', 'Connect / reconnect');
  gmConnect.style.width = 'auto';
  gmActions.appendChild(gmConnect);

  const gmRefresh = el('button', '', 'Refresh status');
  gmRefresh.addEventListener('click', refreshGmessagesStatus);
  gmActions.appendChild(gmRefresh);
  gm.appendChild(gmActions);

  // Live output region (emoji prompt / result). textContent-only.
  const gmOut = el('div', 'gmsg-connect-out');
  gmOut.style.cssText = 'margin:10px 0 0;';
  gm.appendChild(gmOut);

  // Muted fallback, revealed only if the loopback helper is unreachable.
  const gmFallback = el('p', 'muted hidden', 'Or run: python3 gmessages-connect/connect.py');
  gmFallback.style.cssText = 'margin:8px 0 0;';
  gm.appendChild(gmFallback);

  gmConnect.addEventListener('click', () => runGmessagesConnect(gmConnect, gmOut, gmFallback));
  refreshGmessagesStatus();
  holder.appendChild(gm);

  // Instagram card (mirrors the gmessages card, but with a session PASTE flow
  // instead of a QR — SPEC §5/§6). The pasted value is a bearer credential:
  // it is sent through the C-1 mgmt guard, redacted immediately, and never
  // logged, sanitize-rendered, persisted, or turned into a URL.
  const ig = el('div', 'bridge-card settings-bridge');
  ig.id = 'bridge-card-instagram';
  const igHead = el('div', 'bridge-head');
  igHead.appendChild(el('span', 'bridge-name', IG.label));
  const igPill = el('span', 'status-pill', 'Checking…');
  igPill.id = 'ig-status';
  igHead.appendChild(igPill);
  ig.appendChild(igHead);
  ig.appendChild(el('p', 'muted', IG.blurb));

  // Paste UI (built up front, revealed by Connect). textContent-only; no
  // innerHTML. The textarea value is treated like a password: never echoed.
  const igPaste = el('div', 'ig-paste hidden');
  igPaste.style.cssText = 'margin-top:10px;';
  igPaste.appendChild(el('p', 'muted',
    'Fallback (the one-click helper is not running): sign in on Instagram, then paste a Copy-as-cURL or the cookies JSON below and Submit.'));
  const igArea = el('textarea');
  igArea.placeholder = 'Paste your Instagram session here (the connect helper puts it on your clipboard)';
  igArea.rows = 4;
  igArea.autocomplete = 'off';
  igArea.spellcheck = false;
  igArea.style.cssText = 'width:100%;box-sizing:border-box;font-family:monospace;resize:vertical;';
  igPaste.appendChild(igArea);
  const igWarn = el('p', 'error hidden');           // visible warnings (never the secret)
  igWarn.style.cssText = 'margin:6px 0 0;';
  const igSubmit = el('button', 'primary', 'Submit session');
  igSubmit.style.width = 'auto';
  const igSubmitRow = el('div', 'bridge-actions');
  igSubmitRow.appendChild(igSubmit);
  igPaste.appendChild(igSubmitRow);
  igPaste.appendChild(igWarn);

  const igActions = el('div', 'bridge-actions');
  const igConnect = el('button', 'primary', 'Connect Instagram');
  igConnect.style.width = 'auto';
  igConnect.addEventListener('click', () => runSessionConnect(
    'instagram', 'https://www.instagram.com/', igWarn, igPaste,
    () => igPaste.classList.add('hidden'), 'login instagram'));
  igActions.appendChild(igConnect);

  const igDisc = el('button', 'danger', 'Disconnect');
  igDisc.id = 'btn-ig-disconnect';
  igDisc.classList.add('hidden');
  igDisc.addEventListener('click', async () => {
    const id = igDisc.dataset.loginId;
    if (!id) return;
    if (await confirmModal('Disconnect Instagram?',
      'This unlinks the bridge from your Instagram account. Bridged rooms stay until deleted.', false)) {
      await sendCmd('instagram', 'logout ' + id);
      sendCmd('instagram', 'list-logins');
    }
  });
  igActions.appendChild(igDisc);

  const igRefresh = el('button', '', 'Refresh status');
  igRefresh.addEventListener('click', () => sendCmd('instagram', 'list-logins'));
  igActions.appendChild(igRefresh);
  ig.appendChild(igActions);

  // Submit: send the pasted secret through the C-1 guard, capture the event_id,
  // and redact it immediately. The value lives ONLY in this handler's scope; the
  // textarea is cleared before the network call and the value is dropped after.
  igSubmit.addEventListener('click', async () => {
    if (S.busy) return;
    igWarn.classList.add('hidden');
    igWarn.textContent = '';
    clearRedactRetry(igWarn);
    let secret = igArea.value;                       // read once; never logged
    igArea.value = '';                               // clear the field immediately
    if (!secret || !secret.trim()) {
      secret = null;
      igWarn.textContent = 'Paste your Instagram session before submitting.';
      igWarn.classList.remove('hidden');
      return;
    }
    S.busy = true; setButtonsDisabled(true); igSubmit.disabled = true;
    try {
      const sent = await sendSecretToMgmt('instagram', secret);
      secret = null;                                 // drop the credential from memory
      if (!sent || !sent.eventId) {
        igWarn.textContent = 'Sent, but the bridge did not return a message id, so it cannot be auto-deleted. ' + ESCAPE_HINT;
        igWarn.classList.remove('hidden');
      } else {
        try {
          await redactMgmtEvent(sent.roomId, sent.eventId);
          igPaste.classList.add('hidden');           // hide the paste UI on success
        } catch (e) {
          showRedactFailure(igWarn, sent.roomId, sent.eventId, () => igPaste.classList.add('hidden'));
        }
      }
    } catch (e) {
      secret = null;                                 // never surface the secret in errors
      igWarn.textContent = 'Could not send the session: ' + String(e.message || e);
      igWarn.classList.remove('hidden');
    } finally {
      S.busy = false; setButtonsDisabled(false); igSubmit.disabled = false;
      sendCmd('instagram', 'list-logins');           // refresh the pill
    }
  });

  ig.appendChild(igPaste);
  holder.appendChild(ig);

  // LinkedIn card (mirrors the Instagram card exactly: a session PASTE flow,
  // not a QR — the "Copy as cURL" carries the X-LI-Track / X-LI-Page-Instance
  // headers as well as the cookies). The pasted value is a bearer credential:
  // it is sent through the C-1 mgmt guard, redacted immediately, and never
  // logged, sanitize-rendered, persisted, or turned into a URL.
  const li = el('div', 'bridge-card settings-bridge');
  li.id = 'bridge-card-linkedin';
  const liHead = el('div', 'bridge-head');
  liHead.appendChild(el('span', 'bridge-name', LI.label));
  const liPill = el('span', 'status-pill', 'Checking…');
  liPill.id = 'li-status';
  liHead.appendChild(liPill);
  li.appendChild(liHead);
  li.appendChild(el('p', 'muted', LI.blurb));

  // Paste UI (built up front, revealed by Connect). textContent-only; no
  // innerHTML. The textarea value is treated like a password: never echoed.
  const liPaste = el('div', 'li-paste hidden');
  liPaste.style.cssText = 'margin-top:10px;';
  liPaste.appendChild(el('p', 'muted',
    'Fallback (the one-click helper is not running): sign in on LinkedIn, then DevTools → Network → a voyager request → Copy as cURL, and paste below.'));
  const liArea = el('textarea');
  liArea.placeholder = 'Fallback only — paste a Copy-as-cURL here if the helper cannot connect';
  liArea.rows = 4;
  liArea.autocomplete = 'off';
  liArea.spellcheck = false;
  liArea.style.cssText = 'width:100%;box-sizing:border-box;font-family:monospace;resize:vertical;';
  liPaste.appendChild(liArea);
  const liWarn = el('p', 'error hidden');           // visible warnings (never the secret)
  liWarn.style.cssText = 'margin:6px 0 0;';
  const liSubmit = el('button', 'primary', 'Submit session');
  liSubmit.style.width = 'auto';
  const liSubmitRow = el('div', 'bridge-actions');
  liSubmitRow.appendChild(liSubmit);
  liPaste.appendChild(liSubmitRow);
  liPaste.appendChild(liWarn);

  const liActions = el('div', 'bridge-actions');
  const liConnect = el('button', 'primary', 'Connect LinkedIn');
  liConnect.style.width = 'auto';
  liConnect.addEventListener('click', () => runSessionConnect(
    'linkedin', 'https://www.linkedin.com/', liWarn, liPaste,
    () => liPaste.classList.add('hidden'), 'login cookies'));
  liActions.appendChild(liConnect);

  const liDisc = el('button', 'danger', 'Disconnect');
  liDisc.id = 'btn-li-disconnect';
  liDisc.classList.add('hidden');
  liDisc.addEventListener('click', async () => {
    const id = liDisc.dataset.loginId;
    if (!id) return;
    if (await confirmModal('Disconnect LinkedIn?',
      'This unlinks the bridge from your LinkedIn account. Bridged rooms stay until deleted.', false)) {
      await sendCmd('linkedin', 'logout ' + id);
      sendCmd('linkedin', 'list-logins');
    }
  });
  liActions.appendChild(liDisc);

  const liRefresh = el('button', '', 'Refresh status');
  liRefresh.addEventListener('click', () => sendCmd('linkedin', 'list-logins'));
  liActions.appendChild(liRefresh);
  li.appendChild(liActions);

  // Submit: send the pasted secret through the C-1 guard, capture the event_id,
  // and redact it immediately. The value lives ONLY in this handler's scope; the
  // textarea is cleared before the network call and the value is dropped after.
  liSubmit.addEventListener('click', async () => {
    if (S.busy) return;
    liWarn.classList.add('hidden');
    liWarn.textContent = '';
    clearRedactRetry(liWarn);
    let secret = liArea.value;                       // read once; never logged
    liArea.value = '';                               // clear the field immediately
    if (!secret || !secret.trim()) {
      secret = null;
      liWarn.textContent = 'Paste your LinkedIn session before submitting.';
      liWarn.classList.remove('hidden');
      return;
    }
    S.busy = true; setButtonsDisabled(true); liSubmit.disabled = true;
    try {
      const sent = await sendSecretToMgmt('linkedin', secret);
      secret = null;                                 // drop the credential from memory
      if (!sent || !sent.eventId) {
        liWarn.textContent = 'Sent, but the bridge did not return a message id, so it cannot be auto-deleted. ' + ESCAPE_HINT;
        liWarn.classList.remove('hidden');
      } else {
        try {
          await redactMgmtEvent(sent.roomId, sent.eventId);
          liPaste.classList.add('hidden');           // hide the paste UI on success
        } catch (e) {
          showRedactFailure(liWarn, sent.roomId, sent.eventId, () => liPaste.classList.add('hidden'));
        }
      }
    } catch (e) {
      secret = null;                                 // never surface the secret in errors
      liWarn.textContent = 'Could not send the session: ' + String(e.message || e);
      liWarn.classList.remove('hidden');
    } finally {
      S.busy = false; setButtonsDisabled(false); liSubmit.disabled = false;
      sendCmd('linkedin', 'list-logins');            // refresh the pill
    }
  });

  li.appendChild(liPaste);
  holder.appendChild(li);

  // X (Twitter) card (mirrors the LinkedIn card exactly: a session PASTE flow,
  // not a QR. The pasted value is a bearer credential: sent through the C-1 mgmt
  // guard, redacted immediately, and never logged, sanitize-rendered, persisted,
  // or turned into a URL.)
  const tw = el('div', 'bridge-card settings-bridge');
  tw.id = 'bridge-card-twitter';
  const twHead = el('div', 'bridge-head');
  twHead.appendChild(el('span', 'bridge-name', TW.label));
  const twPill = el('span', 'status-pill', 'Checking\u2026');
  twPill.id = 'tw-status';
  twHead.appendChild(twPill);
  tw.appendChild(twHead);
  tw.appendChild(el('p', 'muted', TW.blurb));

  const twPaste = el('div', 'tw-paste hidden');
  twPaste.style.cssText = 'margin-top:10px;';
  twPaste.appendChild(el('p', 'muted',
    'Fallback (the one-click helper is not running): sign in on X, then DevTools \u2192 Network \u2192 a request \u2192 Copy as cURL, and paste below.'));
  const twArea = el('textarea');
  twArea.placeholder = 'Fallback only — paste a Copy-as-cURL here if the helper cannot connect';
  twArea.rows = 4;
  twArea.autocomplete = 'off';
  twArea.spellcheck = false;
  twArea.style.cssText = 'width:100%;box-sizing:border-box;font-family:monospace;resize:vertical;';
  twPaste.appendChild(twArea);
  const twWarn = el('p', 'error hidden');
  twWarn.style.cssText = 'margin:6px 0 0;';
  const twSubmit = el('button', 'primary', 'Submit session');
  twSubmit.style.width = 'auto';
  const twSubmitRow = el('div', 'bridge-actions');
  twSubmitRow.appendChild(twSubmit);
  twPaste.appendChild(twSubmitRow);
  twPaste.appendChild(twWarn);

  const twActions = el('div', 'bridge-actions');
  const twConnect = el('button', 'primary', 'Connect X');
  twConnect.style.width = 'auto';
  twConnect.addEventListener('click', () => runSessionConnect(
    'twitter', 'https://x.com/', twWarn, twPaste,
    () => twPaste.classList.add('hidden'), 'login cookies'));
  twActions.appendChild(twConnect);

  const twDisc = el('button', 'danger', 'Disconnect');
  twDisc.id = 'btn-tw-disconnect';
  twDisc.classList.add('hidden');
  twDisc.addEventListener('click', async () => {
    const id = twDisc.dataset.loginId;
    if (!id) return;
    if (await confirmModal('Disconnect X?',
      'This unlinks the bridge from your X account. Bridged rooms stay until deleted.', false)) {
      await sendCmd('twitter', 'logout ' + id);
      sendCmd('twitter', 'list-logins');
    }
  });
  twActions.appendChild(twDisc);

  const twRefresh = el('button', '', 'Refresh status');
  twRefresh.addEventListener('click', () => sendCmd('twitter', 'list-logins'));
  twActions.appendChild(twRefresh);
  tw.appendChild(twActions);

  twSubmit.addEventListener('click', async () => {
    if (S.busy) return;
    twWarn.classList.add('hidden');
    twWarn.textContent = '';
    clearRedactRetry(twWarn);
    let secret = twArea.value;                       // read once; never logged
    twArea.value = '';                               // clear the field immediately
    if (!secret || !secret.trim()) {
      secret = null;
      twWarn.textContent = 'Paste your X session before submitting.';
      twWarn.classList.remove('hidden');
      return;
    }
    S.busy = true; setButtonsDisabled(true); twSubmit.disabled = true;
    try {
      const sent = await sendSecretToMgmt('twitter', secret);
      secret = null;                                 // drop the credential from memory
      if (!sent || !sent.eventId) {
        twWarn.textContent = 'Sent, but the bridge did not return a message id, so it cannot be auto-deleted. ' + ESCAPE_HINT;
        twWarn.classList.remove('hidden');
      } else {
        try {
          await redactMgmtEvent(sent.roomId, sent.eventId);
          twPaste.classList.add('hidden');           // hide the paste UI on success
        } catch (e) {
          showRedactFailure(twWarn, sent.roomId, sent.eventId, () => twPaste.classList.add('hidden'));
        }
      }
    } catch (e) {
      secret = null;                                 // never surface the secret in errors
      twWarn.textContent = 'Could not send the session: ' + String(e.message || e);
      twWarn.classList.remove('hidden');
    } finally {
      S.busy = false; setButtonsDisabled(false); twSubmit.disabled = false;
      sendCmd('twitter', 'list-logins');             // refresh the pill
    }
  });

  tw.appendChild(twPaste);
  holder.appendChild(tw);

  // Planned sources (inert placeholders).
  const more = el('div', 'card src-placeholder');
  more.appendChild(el('h3', '', 'More sources'));
  more.appendChild(el('p', 'muted',
    'This hub is built to bridge every messaging account into one place. Each source below becomes a card like WhatsApp once its bridge is deployed on this stack.'));
  for (const name of PLANNED_SOURCES) {
    const row = el('div', 'cmd');
    const info = el('div', 'info');
    info.appendChild(el('div', 'name', name));
    info.appendChild(el('div', 'desc', 'Not connected — bridge not deployed yet.'));
    row.appendChild(info);
    more.appendChild(row);
  }
  holder.appendChild(more);
  connectionsBuilt = true;
}

let settingsBuilt = false;

function ensureSettings() {
  if (!settingsBuilt) buildSettings();
}

// ---- Settings view (per-source command surface) ----
function buildSettings() {
  const tabs = $('settings-source-tabs');
  if (!tabs) return;
  tabs.replaceChildren();
  for (const s of SOURCES) {
    if (s.kind === 'all' || !s.botMxid) continue;
    const b = el('button', 'settings-src-tab');
    b.type = 'button';
    b.dataset.src = s.id;
    b.textContent = s.label;
    b.addEventListener('click', () => {
      S.activeSettingsSource = s.id;
      renderSettingsTabs();
      renderCommandGroups(s.id);
    });
    tabs.appendChild(b);
  }
  renderSettingsTabs();
  renderCommandGroups(S.activeSettingsSource);
  settingsBuilt = true;
}
function renderSettingsTabs() {
  const tabs = $('settings-source-tabs');
  if (!tabs) return;
  for (const b of tabs.children) {
    b.classList.toggle('active', b.dataset.src === S.activeSettingsSource);
  }
}
function renderCommandGroups(sourceId) {
  const holder = $('command-groups');
  if (!holder) return;
  holder.replaceChildren();
  for (const g of groupsFor(sourceId)) {
    const groupEl = el('div', 'settings-cmd-group');
    groupEl.appendChild(el('h3', '', g.title));
    for (const c of g.cmds) {
      const row = el('div', 'cmd');
      const info = el('div', 'info');
      info.appendChild(el('div', 'name', c.label));
      info.appendChild(el('div', 'desc', c.desc));
      row.appendChild(info);
      let argInput = null;
      if (c.arg) {
        argInput = el('input');
        argInput.placeholder = c.arg;
        row.appendChild(argInput);
      }
      const btn = el('button', c.confirm === 'type' ? 'danger' : '', 'Run');
      btn.addEventListener('click', async () => {
        let text = c.cmd;
        if (argInput) {
          const v = argInput.value.trim();
          if (!v) { logConsole('error', c.label + ': an argument is required (' + c.arg + ').'); return; }
          text += ' ' + v;
        }
        if (c.confirm === 'type') {
          if (!(await confirmModal(c.label, 'This is irreversible on the Matrix side. Type "delete" to confirm.', true))) return;
        } else if (c.confirm === 'click') {
          if (!(await confirmModal(c.label, c.desc + ' Continue?', false))) return;
        }
        await sendCmd(sourceId, text);
        if (argInput) argInput.value = '';
      });
      row.appendChild(btn);
      groupEl.appendChild(row);
    }
    holder.appendChild(groupEl);
  }
}

export {
  logConsole, setButtonsDisabled, setLoginFlow, updateCardStatus, updateImsgCard, confirmModal,
  buildConnections, buildSettings, ensureConnections, ensureSettings,
  renderSettingsTabs, renderCommandGroups, setPlatformRailHook, imsgHealthLine, imsgHealthFromState, imsgHealthSummary, refreshImsgHealth };
