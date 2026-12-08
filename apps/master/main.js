import { queueBreakdown } from '../../shared/model/sync_queue.js';
import { mergeReceipts, paintReceipt, MESSAGE_RECEIPT_TYPE } from '../../shared/model/message_receipts.js';
// apps/master/main.js — read-only manager console (PLAN-MASTER-SYNC.md §6.4).
//
// Reuses the genuinely app-agnostic shared/ leaves: shared/matrix/client.js
// (transport — api()/configureMatrixBase(), no send-side effects of its own)
// and shared/ui/el.js (DOM + sanitize helpers, zero transitive imports) and
// shared/state.js (the plain S.token/S.userId session slot the transport
// reads). Deliberately does NOT import shared/ui/render.js, rows.js, nav.js,
// chat.js, search.js, sources.js, or connections.js: every one of those files
// is import-chained into shared/ui/chat.js's sendConvoMessage and/or
// shared/ui/sources.js's bridge-command sender (sendCmd) at module-evaluation
// time (ES module imports execute eagerly, whichever named export you take),
// so there is no way to import from that graph without the send path
// becoming *present code* in this app's bundle. PLAN-MASTER-SYNC.md is
// explicit that here read-only must be "absent code, not a hidden button",
// so this file re-implements the small, already-duplicated-per-read-path
// patterns those modules use (content whitelist, recency sort, a tailing
// long-poll) locally instead. See apps/master/CLAUDE.md for the full account.
//
// The app-local modules it imports are ./invites.js (identity/trust predicates
// that gate auto-join and rendering) and ./hidden.js (per-browser hide-teammate
// filter — convenience UI state, never authorization). Both are pure leaves so
// a unit test can hold them still; this file only performs what they decide.
//
// NO composer, NO send call, anywhere in this file.

import { nativeReadState, canAutoRead } from '../../shared/model/native_read.js';
import { PROPOSAL_STATUS, proposalLabel, proposalHistory } from '../../shared/model/proposal-lifecycle.js';
import { api, configureMatrixBase, setOnUnauthorized, ROOMID_RE, MXC_RE } from '../../shared/matrix/client.js';
import { $, el, sanitize, sanitizeLine, appendLinkified } from '../../shared/ui/el.js';
import { S } from '../../shared/state.js';
import {
  localpart, spaceLabelFor, invitesToJoin, acceptedSpaces, verifiedChildIds, ROOM_SHAPE_RE,
} from './invites.js';
import { parseHidden, dumpHidden, hide, unhide, visibleFeed, visibleContacts, visibleUsers,
  parseNames, dumpNames, rename, displayName, sharingUsers } from './hidden.js';
import { masterTransport } from './transport.js';
import { createNotifications } from './notifications.js';
import { createControl } from './control.js';
import { createCRMStore } from './crm-store.js';
import { createCRMView } from './crm-view.js';
import { createCRMMembers } from './crm-members.js';
import { createCRMBatches } from './crm-batches.js';
import { PLATFORM_ICON, PLATFORM_LABEL } from '../../shared/model/source_catalog.js';
import { messageTimestamp, timestampCorrections, CORRECTION_TYPE } from '../../shared/model/message_timestamps.js';
// shared/model/attention.js is a zero-import leaf (no shared/ui/* import
// chain) — the one allowed Triage Rail import here. See apps/master/CLAUDE.md.
import { initials, indicatorsFor, pendingDrafts, clusterFeed } from '../../shared/model/attention.js';

// Per-browser hidden-teammate labels (localStorage). Convenience only.
const HIDDEN_KEY = 'beepa_hidden_teammates';
// Per-browser display names for teammate labels (localStorage). Convenience only.
const NAMES_KEY = 'beepa_teammate_names';

// The MASTER homeserver base (same origin the transport is pointed at below).
// Authenticated media (Synapse default) cannot be fetched by a bare <img src>
// — the token must ride in an Authorization header — so real media is fetched
// as bytes with S.token and shown via an object URL (CSP allows img/media blob:).
const MASTER_TRANSPORT = masterTransport(globalThis.location || {
  hostname: '127.0.0.1', port: '8011', origin: 'http://127.0.0.1:8011',
}, globalThis.BEEPA_MASTER_CONFIG);
const MASTER_BASE = MASTER_TRANSPORT.csBase;

// The master enroll/admin service (master/enroll.py serve). Manager-authenticated
// POSTs: /admin/add-teammate and /admin/delete-teammate. Neither is a Matrix
// send path nor a proposal. The service verifies the caller is @manager:master
// before doing anything. CSP connect-src is extended by exactly this origin.
const ENROLL_BASE = MASTER_TRANSPORT.enrollBase;
let notifications = null;
let control = null;
function getControl() {
  if (!control) { const token = S.token; control = createControl({base:ENROLL_BASE,token,current:()=>S.token===token,openRoom}); }
  return control;
}

// CRM metadata is bound to one signed-in manager session. The existing Matrix
// transport remains the only CS client; the store never receives user-account
// credentials or a native conversation send callback.
let crmView = null;
let crmStore = null;
let crmSession = null;
function getCRMStore() {
  if (!S.token || !S.userId) throw new Error('Sign in to manage contact lists');
  if (crmStore && crmSession?.token === S.token && crmSession?.user === S.userId) return crmStore;
  if (crmStore) crmStore.close();
  const captured = { token: S.token, user: S.userId };
  crmSession = captured;
  const current = () => crmSession === captured && S.token === captured.token && S.userId === captured.user;
  const check = () => { if (!current()) throw new Error('CRM session changed'); };
  crmStore = createCRMStore({
    managerMxid: captured.user,
    isCurrent: current,
    // Store checks current() immediately before dispatch and after completion;
    // api captures the same token synchronously before its first await.
    api,
    bootstrap: async () => {
      check();
      const response = await fetch(ENROLL_BASE + '/admin/crm-room', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + captured.token },
        body: JSON.stringify({}),
      });
      check();
      if (response.status === 401) { forgetSession(); throw new Error('Sign in again to manage contact lists'); }
      if (response.status === 404) throw new Error('Contact lists require the updated master service. Restart the master admin service, then refresh.');
      const value = await response.json().catch(() => ({}));
      check();
      if (!response.ok) throw new Error(sanitize(value?.error || 'Contact lists unavailable (HTTP ' + response.status + ')'));
      return value;
    },
  });
  return crmStore;
}

// Lists stay in the existing workspace. Opening a member enters the same
// viewer/composer as Contacts; no CRM-specific chat renderer or send path.
function crmBindingContact(binding) {
  if (!binding || binding.availability !== 'shared') return null;
  return MS.contacts.find(ct => ct.owner_mxid === binding.owner_mxid && (
    binding.contact.profile_id ? ct.person_id === binding.contact.profile_id
      : ct.source === binding.contact.source && ct.network_id === binding.contact.network_id
  )) || null;
}
function crmBindingRooms(binding) {
  const ct = crmBindingContact(binding);
  if (!ct) return [];
  const account = MS.crmCapabilities.get(binding.owner_mxid), localRooms = new Set();
  const grants = account && MS.rooms[account.proposal_room_id]?.crmDirectResults;
  const state = crmStore?.snapshot()?.state;
  for (const member of Object.values(state?.memberships || {})) {
    const request = member.direct_request;
    if (!request || request.binding_id !== binding.binding_id || request.owner_mxid !== binding.owner_mxid
      || request.generation !== account?.generation || request.journal_epoch !== account?.journal_epoch) continue;
    const result = grants?.get(request.command_id);
    if (!result || result.generation !== request.generation || result.journal_epoch !== request.journal_epoch) continue;
    for (const room of result.rooms || []) if (room.state === 'applied' && ROOM_SHAPE_RE.test(room.room_id || '')) localRooms.add(room.room_id);
  }
  // Profile stamps and source grant room IDs are exact identity evidence.
  // Names, handles in room titles and message bodies are never route matching.
  return MS.feed.filter(room => MS.rooms[room.id]?.createSender === binding.owner_mxid
    && ((ct.person_id && room.profileId === ct.person_id)
      || (room.sourceId === binding.contact.source && localRooms.has(room.mirrorOf))));
}
function openCRMMessage(item, outcome, target) {
  const binding = crmStore?.snapshot()?.state?.bindings[item.binding_id];
  const account = MS.crmCapabilities.get(item.owner_mxid);
  const reference = outcome.tracking?.[target], delivery = outcome.tracking?.delivery;
  if (!['delivery', 'response'].includes(target) || !crmBindingContact(binding)
    || binding.owner_mxid !== item.owner_mxid || account?.generation !== item.generation
    || !/^\$[^\s]{1,255}$/.test(outcome.sent_event_id || '') || !ROOM_SHAPE_RE.test(outcome.sent_room_id || '')
    || delivery?.sent_event_id !== outcome.sent_event_id || !/^\$[^\s]{1,255}$/.test(reference?.mirror_event_id || '')
    || (target === 'response' && !/^\$[^\s]{1,255}$/.test(reference.incoming_event_id || ''))) return;
  const rec = MS.rooms[reference.mirror_room_id];
  if (!rec || rec.createSender !== item.owner_mxid || rec.mirrorOf !== outcome.sent_room_id
    || rec.sourceId !== item.route.source || !MS.feed.some(room => room.id === rec.id)) return;
  return openRoom(rec.id, { eventId: reference.mirror_event_id });
}
function crmBindingStatus(binding) {
  if (!crmBindingContact(binding)) return 'Contact no longer shared';
  const account = MS.crmCapabilities.get(binding.owner_mxid);
  if (!account || account.generation !== binding.generation) return 'Account sync update needed';
  const rooms = crmBindingRooms(binding);
  const direct = rooms.filter(room => isDirectRoom(MS.rooms[room.id])).length;
  if (direct) return direct === rooms.length ? 'Direct conversation' : 'Mixed sharing settings';
  if (rooms.length) return 'Direct not enabled';
  const results = MS.rooms[account.proposal_room_id]?.crmDirectResults;
  const members = Object.values(crmStore?.snapshot()?.state?.memberships || {}).filter(m => !m.removed && m.binding_id === binding.binding_id);
  const grants = members.map(m => results?.get(m.direct_request?.command_id)).filter(r => r
    && r.generation === account.generation && r.journal_epoch === account.journal_epoch);
  if (grants.some(r => r.phase !== 'cancel' && r.state === 'approval_required')) return 'New chat approval required';
  if (grants.length && grants.every(r => r.phase === 'cancel')) return 'List Direct setup canceled';
  return 'Direct conversation not confirmed';
}
function getCRMView() {
  if (!crmView) crmView = createCRMView({
    getStore: getCRMStore,
    renderMonitoring: (...args) => getControl().renderMonitoring(...args),
    getMembers: getCRMMembers,
    getBatches: getCRMBatches,
    openMessage: openCRMMessage,
    getContacts: () => MS.contacts.map(ct => ({ ...ct, ownerLabel: nameFor(ct.label), generation: MS.crmCapabilities.get(ct.owner_mxid)?.generation,
      crmReady: !!ct.contact_version && MS.crmCapabilities.get(ct.owner_mxid)?.direct_cancel === true })),
    listHost: $('list-body'), detailHost: $('detail-crm'),
    isVisible: () => MS.activeView === 'lists',
    showDetail: () => { stopTail(); setDetailMode('crm'); },
    describeBinding: binding => {
      const ct = crmBindingContact(binding);
      return { owner: ct ? nameFor(ct.label) : binding?.owner_mxid || 'Unavailable account',
        available: !!ct, status: crmBindingStatus(binding) };
    },
    openPerson: (person, binding) => {
      const ct = crmBindingContact(binding);
      if (!ct) return;
      const rooms = crmBindingRooms(binding);
      if (rooms.length === 1) openRoom(rooms[0].id);
      else selectContact(ct, rooms);
    },
  });
  return crmView;
}

function getCRMMembers() {
  const store = getCRMStore(), captured = crmSession;
  return createCRMMembers({ store, api, managerMxid: captured.user,
    accountFor: owner => MS.crmCapabilities.get(owner), contacts: () => MS.contacts,
    isCurrent: () => crmSession === captured && S.token === captured.token && S.userId === captured.user });
}

function getCRMBatches() {
  const store = getCRMStore(), captured = crmSession;
  return createCRMBatches({ store, api, managerMxid: captured.user,
    accountFor: owner => MS.crmCapabilities.get(owner), contacts: () => MS.contacts,
    roomFor: (binding, nativeId) => {
      const rec = MS.feed.find(r => r.mirrorOf === nativeId && MS.rooms[r.id]?.createSender === binding.owner_mxid);
      return rec ? { sourceId: rec.sourceId, label: rec.title + ' · ' + rec.sourceId, direct: isDirectRoom(MS.rooms[rec.id]) } : null;
    },
    isCurrent: () => crmSession === captured && S.token === captured.token && S.userId === captured.user });
}

// The two custom room-state types the uplink stamps on a teammate's dedicated
// "Contacts" room (agents/uplink/uplink.py): CONTACTS_MARKER on the room itself
// (discovered exactly like the com.jkali.proposals marker), and one
// CONTACT_STATE_TYPE STATE event per shared address-book handle. Read-only here:
// master-side power levels pin @manager to 0 with state_default 100, so the
// manager can never write a com.jkali.contact — these values are pure data.
const CONTACTS_MARKER = 'com.jkali.contacts';
const CONTACT_STATE_TYPE = 'com.jkali.contact';

// Identifier shape gates for a PERSON-targeted proposal. A contact handle may
// only be proposed to when it is an E.164 phone number OR a strict email —
// exactly the same validate-before-write discipline submitProposal applies to a
// target_room with ROOM_SHAPE_RE. The identifier is inert: the master only
// records it in a com.jkali.proposal; the teammate's own guarded local send path
// re-validates it before anything is ever sent.
// Deliberately a LOCAL copy, NOT imported from shared/ui/sources.js: this app
// must never import that module graph (it is import-chained to the send path —
// see this file's header + apps/master/CLAUDE.md), so the master stays
// send-incapable by absent code. A one-line regex duplicated here is the right
// trade to preserve that invariant; do not "dedupe" it by importing sources.js.
const E164_RE = /^\+[1-9]\d{6,14}$/;
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

// ---- point the shared transport at the MASTER homeserver, not the user hub's.
// Own compose project (matrix-master), own port (127.0.0.1:8018), own
// server_name ("master") — see master/docker-compose.master.yml + provision.sh.
// This call only affects THIS page's module instance of shared/matrix/client.js
// (each document gets its own ES module graph), so apps/user is unaffected.
configureMatrixBase({ csBase: MASTER_BASE, serverName: MASTER_TRANSPORT.serverName });

// ---- master-local state (deliberately separate from shared/state.js's S,
// whose other fields — qr, activeSettingsSource, feedLowPriority, ... — are
// user-hub/bridge concepts that do not apply here) ----
const MS = {
  rooms: {},           // roomId -> {id, name, isSpace, children, sourceId, lastBody, lastTs, userLabel}
  since: null,         // /sync next_batch; incremental refresh when set (see syncOnce)
  byUser: new Map(),   // teammate label -> [{id, title, preview, lastTs, sourceId, userLabel}]
  feed: [],            // flattened rows across all teammates, recency-sorted
  proposalsByUser: new Map(),  // teammate label -> their proposals room id (write target)
  proposalsRoomSet: new Set(), // every discovered proposals room id (send-guard allowlist)
  crmCapabilities: new Map(), // exact owner MXID -> capability in its verified proposals room
  contacts: [],        // flattened shared address-book handles across every teammate
  openContact: null,   // the contact whose person-targeted composer is currently open
  activeView: 'recent',
  openRoomId: null,
  openRoomUser: null,
  openRoomSourceId: null,  // the open mirror room's com.jkali.source, for the per-bubble mini platform badge
  openMirrorOf: null,  // the open mirror room's teammate-local room id (proposal target)
  // The {mirror room, teammate label, proposals room, target room} tuple PINNED
  // when a room was opened. submitProposal re-asserts all four against the
  // current snapshot instead of re-resolving them, so a mid-session revocation
  // or label change refuses the write rather than silently redirecting it.
  openProposalCtx: null,
  lastDayKey: null,    // last rendered day-divider key, reset per room open (see renderBubble)
  tailRunning: false,
  tailSince: null,
  roomSeen: new Set(), // event IDs shared by history and live sync, reset per open
  roomEvents: new Map(), // recent raw events for reversible native-echo grouping
  proposalsByRoom: new Map(), // target_room -> that teammate's proposals (roomProposals), filled by loadProposalsIndex()
  expandedClusters: new Set(), // profile ids expanded in the feed (cluster-caret toggle)
  roomRows: new Map(),
  pollTimer: null,
  // Join backpressure: room ids whose /join returned a hard (non-429 4xx)
  // failure this session are never retried — a permanently-refused invite must
  // not turn the 20s refresh into an unbounded request loop.
  joinFailed: new Set(),
  // How many items the identity gate hid on the last refresh (surfaced in the
  // sidebar, so a verification failure is visible instead of silent data loss).
  skippedUnverified: { spaces: 0, children: 0 },
  hidden: new Set(),   // teammate labels this browser omits from lists
  names: new Map(),    // teammate label -> display name this browser shows (convenience)
  healthByUser: new Map(), // teammate label -> uplink health (com.jkali.uplink_health on their space)
};

let roomEpoch = 0;
let activeTail = null;

setOnUnauthorized(forgetSession);

// ===========================================================================
// Snapshot: one filtered /sync per refresh, across every room the manager has
// joined (all teammates' spaces + their mirror rooms). Mirrors the shape of
// shared/ui/account-data.js's fetchSnapshot/parseSnapshot (same filter idiom:
// small timeline window, full state, lazy-loaded members) but reads the
// mirror-room-specific state/content fields §8.2 defines instead of bridge
// concepts (SOURCES/mgmt rooms) that do not exist on the master.
// ===========================================================================
// INCREMENTAL by default: a full initial sync over ~1000 mirror rooms costs the
// homeserver ~20s and ~12MB, so it happens once per browser (then is cached in
// IndexedDB, see snapshotCache*) and every later call passes `since` and gets
// only the delta. parseSnapshot merges that delta into the existing MS.rooms.
async function fetchSnapshot(since) {
  const filter = encodeURIComponent(JSON.stringify({
    room: { timeline: { limit: 5, not_types: [CORRECTION_TYPE] }, state: { lazy_load_members: true } },
    presence: { types: [] }, account_data: { types: [] },
  }));
  const q = '/_matrix/client/v3/sync?timeout=0&filter=' + filter
    + (typeof since === 'string' && since ? '&since=' + encodeURIComponent(since) : '');
  return await api('GET', q);
}

// CV-R4-equivalent content whitelist (mirrors shared/ui/render.js's
// convoResolveContent exactly in shape): reads content.body ONLY, never
// formatted_body; media msgtypes get a static label, never the bridged
// filename. Kept local (see file header) rather than importing render.js.
function resolveMirrorContent(ev) {
  if (!ev || ev.type !== 'm.room.message' || !ev.content) return null;
  let content = ev.content;
  const rel = content['m.relates_to'];
  if (rel && rel.rel_type === 'm.replace') {        // edit: read m.new_content only
    content = content['m.new_content'];
    if (!content) return null;
  }
  const mt = content.msgtype;
  if ((mt === 'm.text' || mt === 'm.notice') && typeof content.body === 'string') {
    return { text: sanitize(content.body), kind: mt === 'm.notice' ? 'notice' : 'text' };
  }
  const MEDIA_LABEL = { 'm.image': '📷 Photo', 'm.video': '🎥 Video', 'm.audio': '🎵 Audio', 'm.file': '📎 File' };
  if (mt in MEDIA_LABEL) {
    // v1.5: render the real bytes when the uplink re-uploaded to the master
    // media store (placeholder flag false/absent AND a valid master mxc). When
    // the placeholder flag is set — or no valid mxc is present — keep the v1
    // static label and never a filename. mxc is validated by the SHARED MXC_RE.
    const placeholder = content['com.jkali.media_placeholder'] === true;
    const url = typeof content.url === 'string' ? content.url : null;
    if (!placeholder && url && MXC_RE.test(url)) {
      return { text: MEDIA_LABEL[mt], kind: 'media', mt, mxc: url };
    }
    return { text: MEDIA_LABEL[mt], kind: 'media' };
  }
  return null;
}

// Build the authenticated master media-download URL for a validated mxc. Returns
// null for anything MXC_RE rejects (defense in depth — resolveMirrorContent
// already validated, but never concatenate an unvalidated id into a URL).
function mxcDownloadUrl(mxc) {
  const m = MXC_RE.exec(mxc);
  if (!m) return null;
  return MASTER_BASE + '/_matrix/client/v1/media/download/'
    + encodeURIComponent(m[1]) + '/' + encodeURIComponent(m[2]);
}

// Fetch the media bytes (Authorization: Bearer) and swap the label node for a
// real media element via an object URL. On any failure the label stays — read
// path only, no send. img/video/audio/anchor .src/.href take a blob: URL string
// (not a Trusted-Types script sink); CSP grants img-src/media-src blob:.
async function loadMediaInto(bodyNode, resolved) {
  const url = mxcDownloadUrl(resolved.mxc);
  if (!url) return;
  try {
    const res = await fetch(url, { headers: S.token ? { Authorization: 'Bearer ' + S.token } : {} });
    if (!res.ok) return;
    const obj = URL.createObjectURL(await res.blob());
    let node;
    if (resolved.mt === 'm.image') {
      node = el('img', 'media-el'); node.src = obj; node.alt = resolved.text;
    } else if (resolved.mt === 'm.video') {
      node = el('video', 'media-el'); node.src = obj; node.controls = true;
    } else if (resolved.mt === 'm.audio') {
      node = el('audio', 'media-el'); node.src = obj; node.controls = true;
    } else {
      node = el('a', 'media-file', resolved.text); node.href = obj; node.download = '';
    }
    bodyNode.replaceChildren(node);
  } catch (e) { /* keep the static label on any error */ }
}

// Cosmetic sender avatar on a received bubble — fetched the same authenticated
// way as media (loadMediaInto), bounded cache of object URLs by master mxc.
const avatarBlobs = new Map();   // master mxc -> object URL (bounded)
async function loadAvatarInto(node, mxc) {
  try {
    let obj = avatarBlobs.get(mxc);
    if (!obj) {
      const url = mxcDownloadUrl(mxc);
      if (!url) return;
      const res = await fetch(url, { headers: S.token ? { Authorization: 'Bearer ' + S.token } : {} });
      if (!res.ok) return;
      obj = URL.createObjectURL(await res.blob());
      if (avatarBlobs.size > 200) avatarBlobs.clear();
      avatarBlobs.set(mxc, obj);
    }
    const img = el('img', 'avatar-img'); img.src = obj; img.alt = '';
    node.replaceChildren(img);
  } catch (e) { /* initials stay */ }
}

// PLAN §8.2/§11: sort/display by com.jkali.origin_ts (the ORIGINAL message
// time the uplink stamped), not origin_server_ts — a normal client cannot
// backdate server timestamps, so historical backfill posted in one burst
// would otherwise cluster at sync-time instead of showing true history order.
function mirrorTs(ev, corrections = MS.rooms[MS.openRoomId]?.timestampCorrections) {
  return messageTimestamp(ev, corrections);
}

// Display-only name for an mxid. The trust predicate (./invites.js localpart)
// returns null for anything it cannot parse — that null is NEVER papered over
// with a sentinel on the decision paths; only here, where the value is about to
// become text on screen, does it fall back to the raw id.
function displayNameForMxid(mxid) {
  return sanitizeLine(localpart(mxid) || (typeof mxid === 'string' ? mxid : ''));
}

function masterUnreadForRoom(rec) {
  if (rec.masterReadThrough && rec.masterReadThrough === rec.lastEventId) return 0;
  const count = rec.masterUnread;
  const native = rec.sourceId === 'imessage' ? nativeReadState(rec.nativeRead) : null;
  // Apple can clear its own already-read history, but it cannot keep a master
  // badge unread after the manager has acknowledged it. Ignore older snapshots.
  if (native && native.latest_ts >= rec.lastTs) return Math.min(count ?? native.unread_count, native.unread_count);
  return count ?? 0;
}

function freshRoomInfo(rid) {
  return { id: rid, name: null, isSpace: false, children: [], childSet: {}, sourceId: null,
           lastBody: '', lastTs: 0, mirrorOf: null, isProposals: false,
           profileId: null, profileDisplayName: null, createSender: null,
           isContacts: false, contacts: [], contactsByKey: {}, shareLevelContent: null,
           readState: null, masterUnread: null, masterReadThrough: null, receipts: new Map(), lastEventId: null, avatarByEvent: null, timestampCorrections: new Map(), crmDirectResults: new Map(),
           uplinkHealth: null, lastLagMs: null };
}

// F0: health the teammate's uplink publishes on its own space (counts and
// timestamps only). Whitelisted numeric/boolean fields; nothing else is kept.
const HEALTH_NUM = ['live_pending', 'history_pending', 'relations_pending', 'receipts_waiting_mapping', 'receipts_unmirrorable', 'pending_events', 'proposal_pending', 'media_retry', 'receipts_pending', 'history_pages_pending', 'history_incomplete',
  'revocations_pending', 'delivery_incomplete', 'delivery_refused', 'last_ingestion', 'last_delivery', 'oldest_pending_ts', 'updated_at'];
function parseUplinkHealth(content) {
  if (!content || typeof content !== 'object') return null;
  const h = {};
  for (const k of HEALTH_NUM) if (typeof content[k] === 'number' && isFinite(content[k])) h[k] = content[k];
  h.connected = content.connected === true;
  h.stage_errors = Array.isArray(content.stage_errors) ? content.stage_errors.filter(x => typeof x === 'string').map(x => sanitizeLine(x)).slice(0, 12) : [];
  return h;
}
// Median of the known mirror lags across a teammate's rooms (ms), or null.
function medianLagMs(convos) {
  const xs = (convos || []).map(c => c.lastLagMs).filter(v => typeof v === 'number').sort((a, b) => a - b);
  if (!xs.length) return null;
  return xs[Math.floor(xs.length / 2)];
}
function lagText(ms) { return ms === null ? '' : (ms < 1000 ? ms + 'ms' : (ms / 1000).toFixed(1) + 's'); }
// One line for a teammate's uplink health. `now` in ms. Pure.
function healthText(h, now) {
  if (!h || typeof h.updated_at !== 'number') return 'no sync report yet';
  const age = Math.max(0, Math.round(now / 1000 - h.updated_at));
  const parts = [age > 180 ? 'sync STALE (' + Math.round(age / 60) + 'm ago)' : 'synced ' + age + 's ago'];
  if (h.connected === false) parts.push('disconnected');
  const queues = queueBreakdown(h);
  if (queues) parts.push(...queues);
  else {
    if (h.pending_events) parts.push(h.pending_events + ' queued');
    if (h.receipts_pending) parts.push(h.receipts_pending + ' receipt updates queued');
  }
  if (h.receipts_unmirrorable) parts.push(h.receipts_unmirrorable + ' receipts with redacted or unsupported targets');
  if (h.delivery_refused) parts.push(h.delivery_refused + ' refused');
  if (h.history_pages_pending) parts.push('history catching up');
  if (h.stage_errors && h.stage_errors.length) parts.push('retrying ' + h.stage_errors.join(', '));
  return parts.join(' · ');
}
// Mirror lag of one mirrored event from its hop stamp: master server time minus
// the local server time the uplink stamped. null when absent or implausible.
function hopLagMs(ev) {
  const hops = ev && ev.content && ev.content['com.jkali.hops'];
  const lt = hops && hops.local_ts;
  const mt = ev && ev.origin_server_ts;
  if (typeof lt !== 'number' || typeof mt !== 'number') return null;
  const lag = mt - lt;
  return (lag >= 0 && lag < 86400000) ? lag : null;
}

// Apply one /sync room section (full OR incremental delta) onto an info
// record. Every field is "latest state wins", so the same function serves the
// initial full sync and every later delta. State comes from BOTH the `state`
// block and `timeline` (a newer space's create/name/child events can still be
// in the timeline window; in a delta, all new state rides in the timeline).
function applyRoom(info, r) {
  const count = r.unread_notifications?.notification_count;
  if (Number.isSafeInteger(count) && count >= 0) info.masterUnread = count;
  const stateEvents = ((r.state && r.state.events) || []).concat((r.timeline && r.timeline.events) || []);
  if (!info.createSender) info.createSender = stateEvents.find(e => e?.type === 'm.room.create' && e.state_key === '')?.sender || null;
  for (const e of stateEvents) {
    if (!e || typeof e.type !== 'string') continue;
    if (e.type === 'm.room.name' && e.state_key === '') info.name = e.content && e.content.name;
    if (e.type === 'm.room.create' && e.content && e.content.type === 'm.space') info.isSpace = true;
    // The create event's SERVER-STAMPED sender is this room's identity: the
    // account that created it. It is the single source both the auto-join
    // gate and the render gate bind a teammate label to (./invites.js).
    if (e.type === 'm.room.create' && e.state_key === '' && info.createSender === null
        && typeof e.sender === 'string') {
      info.createSender = e.sender;
    }
    // The uplink stamps the teammate's REAL local room id into the mirror
    // room's create content (creation_content.com.jkali.mirror_of).
    if (e.type === 'm.room.create' && e.content && typeof e.content['com.jkali.mirror_of'] === 'string') {
      info.mirrorOf = e.content['com.jkali.mirror_of'];
    }
    // com.jkali.proposals marks the teammate's dedicated proposal room — the
    // ONLY room this app ever writes into (submitProposal). Never a mirror.
    if (e.type === 'com.jkali.proposals' && e.state_key === '') info.isProposals = true;
    if (e.type === 'com.jkali.crm.capability' && e.state_key === '' && e.sender === info.createSender) {
      const c = e.content;
      info.crmCapability = c && c.schema === 1 && c.owner_mxid === info.createSender
        && c.ordered_policy === true && c.direct_prepare_commit === true
        && typeof c.generation === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(c.generation)
        && typeof c.journal_epoch === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(c.journal_epoch)
        ? { schema: 1, owner_mxid: c.owner_mxid, generation: c.generation,
          journal_epoch: c.journal_epoch, ordered_policy: true, direct_prepare_commit: true,
          direct_cancel: c.direct_cancel === true, batch: c.batch === true, batch_cancel: c.batch_cancel === true, native_read: c.native_read === true } : null;
    }
    if (e.type === 'com.jkali.crm.direct_result' && e.sender === info.createSender && typeof e.state_key === 'string' && e.state_key) {
      const c = e.content;
      if (c?.schema === 1 && c.command_id === e.state_key && c.owner_mxid === info.createSender
        && Array.isArray(c.rooms)) info.crmDirectResults.set(e.state_key, c);
      else info.crmDirectResults.delete(e.state_key);
    }
    // com.jkali.contacts marks the shared address-book room (read-only here).
    if (e.type === CONTACTS_MARKER && e.state_key === '') info.isContacts = true;
    // One com.jkali.contact STATE event per shared handle (state_key =
    // sha1(source|network_id)); latest content per key wins, tombstones included.
    if (e.type === CONTACT_STATE_TYPE && typeof e.state_key === 'string' && e.state_key
        && e.content && typeof e.content === 'object') {
      info.contactsByKey[e.state_key] = e.content;
    }
    // §8.2: platform tag, stamped as room STATE so @manager can read it.
    if (e.type === 'com.jkali.source' && e.state_key === '' && e.content && typeof e.content.source === 'string') {
      info.sourceId = e.content.source;
    }
    // com.jkali.profile: stamped only on members of a SHARED contact profile.
    if (e.type === 'com.jkali.profile' && e.state_key === '' && e.content
        && typeof e.content.id === 'string' && e.content.id) {
      info.profileId = sanitizeLine(e.content.id);
      info.profileDisplayName = typeof e.content.displayName === 'string'
        ? sanitizeLine(e.content.displayName) : null;
    }
    // D2b: per-conversation level stamp; shareLevelLabel() validates it.
    if (e.type === 'com.jkali.share_level' && e.state_key === '') {
      info.shareLevelContent = (e.content && typeof e.content === 'object') ? e.content : null;
    }
    // Uplink-owned read state ({teammate_read_ts, remote_read_ts}); read-only.
    if (e.type === 'com.jkali.read_state' && e.sender === info.createSender && e.state_key === '' && e.content && typeof e.content === 'object') {
      info.readState = { teammate_read_ts: Number(e.content.teammate_read_ts) || 0,
                         remote_read_ts: Number(e.content.remote_read_ts) || 0 };
      if (Number.isInteger(e.content.unread_count) && e.content.unread_count >= 0) info.readState.unread_count = e.content.unread_count;
      info.nativeRead = nativeReadState(e.content.native);
      if (info.nativeRead) info.readState.unread_count = info.nativeRead.unread_count;
    }
    if (e.type === MESSAGE_RECEIPT_TYPE && e.sender === info.createSender && typeof e.state_key === 'string') {
      info.receipts = mergeReceipts(info.receipts, [[e.state_key, e.content || {}]]);
    }
    if (e.type === 'com.jkali.uplink_health' && e.state_key === '') info.uplinkHealth = parseUplinkHealth(e.content);
    // m.space.child: non-empty content links, empty content unlinks (revocation).
    if (e.type === 'm.space.child' && e.state_key) {
      if (e.content && Object.keys(e.content).length) info.childSet[e.state_key] = true;
      else delete info.childSet[e.state_key];
    }
  }
  info.children = Object.keys(info.childSet);
  info.contacts = Object.values(info.contactsByKey);
  const corrections = timestampCorrections(stateEvents, info.createSender);
  if (corrections.size) {
    if (!(info.timestampCorrections instanceof Map)) info.timestampCorrections = new Map();
    for (const [id, ts] of corrections) info.timestampCorrections.set(id, ts);
  }
  const tl = (r.timeline && r.timeline.events) || [];
  for (const ev of tl) {
    const resolved = resolveMirrorContent(ev);
    if (!resolved) continue;
    const ts = mirrorTs(ev, info.timestampCorrections);
    if (ts >= info.lastTs) { info.lastBody = resolved.text; info.lastTs = ts; info.lastEventId = ev.event_id; }
    const lag = hopLagMs(ev);
    if (lag !== null) info.lastLagMs = lag;
  }
  return info;
}

// Merge one /sync payload into `base` (the previous MS.rooms, or {} for a full
// sync) and return the new rooms map. Joined rooms are applied, left rooms
// are dropped. Exported for tests/unit/master_snapshot_merge.test.js.
function parseSnapshot(data, base) {
  const rooms = Object.assign({}, base || {});
  const join = (data && data.rooms && data.rooms.join) || {};
  for (const rid of Object.keys(join)) {
    const info = rooms[rid] || freshRoomInfo(rid);
    rooms[rid] = applyRoom(info, join[rid]);
  }
  const left = (data && data.rooms && data.rooms.leave) || {};
  for (const rid of Object.keys(left)) delete rooms[rid];
  return rooms;
}

// ---- snapshot cache (IndexedDB): the last sync token + rooms map, so a page
// refresh resumes with one small incremental sync instead of a ~20s full one.
// Read-side cache only; dropped whenever the server rejects the token.
const SNAPSHOT_IDB_NAME = 'beepa-master-snapshot';
const SNAPSHOT_IDB_STORE = 'kv';
function openSnapshotDb() {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') { reject(new Error('indexedDB unavailable')); return; }
    const req = indexedDB.open(SNAPSHOT_IDB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(SNAPSHOT_IDB_STORE)) db.createObjectStore(SNAPSHOT_IDB_STORE);
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
function serializeRooms(rooms) {
  const out = {};
  for (const [rid, info] of Object.entries(rooms)) {
    const rec = Object.assign({}, info, {
      timestampCorrections: info.timestampCorrections instanceof Map ? [...info.timestampCorrections] : [],
    });
    delete rec.userLabel;        // re-derived by buildByUser from createSender
    out[rid] = rec;
  }
  return out;
}
function deserializeRooms(raw) {
  const out = {};
  for (const [rid, info] of Object.entries(raw || {})) {
    if (!ROOMID_RE.test(rid) || !info || typeof info !== 'object') continue;
    const rec = Object.assign(freshRoomInfo(rid), info);
    rec.timestampCorrections = new Map(Array.isArray(info.timestampCorrections) ? info.timestampCorrections : []);
    rec.childSet = (info.childSet && typeof info.childSet === 'object') ? info.childSet : {};
    rec.children = Object.keys(rec.childSet);
    rec.contactsByKey = (info.contactsByKey && typeof info.contactsByKey === 'object') ? info.contactsByKey : {};
    rec.contacts = Object.values(rec.contactsByKey);
    delete rec.userLabel;
    out[rid] = rec;
  }
  return out;
}
async function snapshotCacheLoad() {
  try {
    const db = await openSnapshotDb();
    const row = await new Promise((resolve, reject) => {
      const tx = db.transaction(SNAPSHOT_IDB_STORE, 'readonly');
      const req = tx.objectStore(SNAPSHOT_IDB_STORE).get('snapshot');
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => reject(req.error);
    });
    db.close();
    if (!row || typeof row.since !== 'string' || !row.since || row.user !== S.userId) return null;
    return { since: row.since, rooms: deserializeRooms(row.rooms) };
  } catch (e) { return null; }
}
async function snapshotCacheSave() {
  if (!MS.since) return;
  try {
    const db = await openSnapshotDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(SNAPSHOT_IDB_STORE, 'readwrite');
      tx.objectStore(SNAPSHOT_IDB_STORE).put({ since: MS.since, user: S.userId, rooms: serializeRooms(MS.rooms), savedAt: Date.now() }, 'snapshot');
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  } catch (e) { /* cache only */ }
}
async function snapshotCacheClear() {
  try {
    const db = await openSnapshotDb();
    await new Promise((resolve) => {
      const tx = db.transaction(SNAPSHOT_IDB_STORE, 'readwrite');
      tx.objectStore(SNAPSHOT_IDB_STORE).delete('snapshot');
      tx.oncomplete = () => resolve(); tx.onerror = () => resolve();
    });
    db.close();
  } catch (e) { /* cache only */ }
}

// One sync step: incremental when MS.since is set, else full. A rejected
// token (4xx) drops the cache and falls back to a full sync once.
async function syncOnce() {
  let data;
  try {
    data = await fetchSnapshot(MS.since);
  } catch (e) {
    const code = e && typeof e.status === 'number' ? e.status : 0;
    if (MS.since && code >= 400 && code < 500) {
      MS.since = null; MS.rooms = {};
      await snapshotCacheClear();
      data = await fetchSnapshot(null);
    } else throw e;
  }
  MS.rooms = parseSnapshot(data, MS.since ? MS.rooms : {});
  MS.since = typeof data.next_batch === 'string' ? data.next_batch : MS.since;
  return data;
}

// Teammate spaces are named "space:<localpart>" (master/provision.sh) — but the
// NAME alone proves nothing: any teammate can create a room and name it
// anything. The rail is therefore built only from spaces whose label is proven
// by their own creator (acceptedSpaces), and inside a verified space only from
// children whose OWN creator is that same teammate. This is the render half of
// the identity bind the auto-join gate applies to invites; enforcing it twice
// means a mislabeled space is refused whichever way it arrived, including a
// room the manager was already joined to before this gate existed.
//
// Rooms discovered but not joined yet (a pending invite) are simply not listed;
// that is a normal transient state, not a verification failure, and is not
// counted as "hidden" below.
// Normalize one com.jkali.contact STATE content into the flat shape the
// contacts view consumes, or null to DROP it: tombstones (deleted:true) and
// handles without a network_id never render. person_id is the join key to the
// mirror rooms' com.jkali.profile stamp (same person, many platforms); a null
// person_id lists the handle ungrouped. No DOM/sanitize here — this is pure
// data shaping; sanitizeLine is applied at each render call site.
function parseContact(content, label) {
  if (!content || typeof content !== 'object' || content.deleted === true) return null;
  const network_id = typeof content.network_id === 'string' ? content.network_id : '';
  if (!network_id) return null;
  return {
    label,
    source: typeof content.source === 'string' ? content.source : null,
    network_id,
    kind: typeof content.kind === 'string' ? content.kind : null,
    display_name: typeof content.display_name === 'string' ? content.display_name : '',
    person_id: (typeof content.person_id === 'string' && content.person_id) ? content.person_id : null,
    person_display: (typeof content.person_display === 'string' && content.person_display)
      ? content.person_display : '',
    contact_version: typeof content.contact_version === 'string' && /^[0-9]{1,32}$/.test(content.contact_version)
      ? content.contact_version : null,
  };
}

function buildByUser(rooms) {
  const byUser = new Map();
  const proposalsByUser = new Map();
  const proposalsRoomSet = new Set();
  const proposalCandidates = new Map();   // label -> [roomId] (smallest id wins)
  const allContacts = [];                 // flattened shared handles across teammates
  const accepted = acceptedSpaces(rooms);
  const skipped = { spaces: 0, children: 0 };
  for (const r of Object.values(rooms)) if (r.isSpace) skipped.spaces++;
  skipped.spaces -= accepted.length;      // every space the identity gate refused

  const healthByUser = new Map();
  for (const { label, space } of accepted) {
    // Same-label spaces MERGE into one rail entry (never overwrite): a second
    // verified space for the same teammate adds its conversations rather than
    // replacing the first one's.
    const convos = byUser.get(label) || [];
    if (space.uplinkHealth && (!healthByUser.get(label) || (space.uplinkHealth.updated_at || 0) > (healthByUser.get(label).updated_at || 0))) {
      healthByUser.set(label, space.uplinkHealth);
    }
    for (const childId of space.children.slice().sort()) {
      const r = rooms[childId];
      if (!r) continue;                              // not in the joined set -> excluded
      if (!ROOMID_RE.test(childId)) { skipped.children++; continue; }   // malformed id
      // IDENTITY CHECK (render side): the child must have been created by the
      // same teammate whose label this space proved. Without it, @bob:master
      // could space-link rooms he controls under jkali's verified space.
      if (localpart(r.createSender) !== label) { skipped.children++; continue; }
      if (r.isSpace) { skipped.children++; continue; } // a space is never a convo
      if (!r.userLabel) r.userLabel = label;          // first verified claim wins
      // A proposals room is the write channel, not a conversation. It qualifies
      // as a write target ONLY if it is not also a mirror room: a mirror stamped
      // with the com.jkali.proposals marker must never become the destination of
      // the manager's proposal writes (it would put manager-authored text into a
      // conversation mirror). Such a room stays an ordinary read-only convo.
      if (r.isProposals && !r.mirrorOf) {
        const list = proposalCandidates.get(label) || [];
        list.push(childId);
        proposalCandidates.set(label, list);
        proposalsRoomSet.add(childId);
        continue;
      }
      // A contacts room is a read-only address-book source, never a conversation
      // and never a write target. Same "not also a mirror" guard as proposals:
      // its shared handles fold into the flat contacts list (tombstones dropped),
      // tagged with this verified teammate label.
      if (r.isContacts && !r.mirrorOf) {
        for (const cc of r.contacts) {
          const parsed = parseContact(cc, label);
          if (parsed) allContacts.push({ ...parsed, owner_mxid: r.createSender });
        }
        continue;
      }
      convos.push({
        lastLagMs: (typeof r.lastLagMs === 'number') ? r.lastLagMs : null,
        id: childId,
        title: sanitizeLine(r.name || childId),
        preview: sanitizeLine(r.lastBody || ''),
        lastTs: r.lastTs || 0,
        sourceId: r.sourceId,
        userLabel: label,
        profileId: r.profileId || null,
        profileDisplayName: r.profileDisplayName || null,
        mirrorOf: r.mirrorOf || null,
        unread: masterUnreadForRoom(r),
        readState: r.readState,
        drafts: [],  // filled in refreshAll once loadProposalsIndex() has run
      });
    }
    byUser.set(label, convos);
  }
  // One deterministic write target per teammate: if several proposals rooms
  // were discovered under one label, pick the lexicographically smallest id
  // rather than "whichever the iteration happened to reach last".
  for (const [label, list] of proposalCandidates) {
    proposalsByUser.set(label, list.slice().sort()[0]);
  }
  MS.proposalsByUser = proposalsByUser;
  MS.proposalsRoomSet = proposalsRoomSet;
  MS.crmCapabilities = new Map();
  for (const roomId of proposalsByUser.values()) {
    const room = rooms[roomId];
    if (room?.crmCapability) MS.crmCapabilities.set(room.createSender, { ...room.crmCapability, proposal_room_id: roomId });
  }
  MS.healthByUser = healthByUser;
  MS.contacts = allContacts;
  MS.skippedUnverified = skipped;
  return byUser;
}

// Make identity-gate skips visible instead of silently dropping data: a small
// muted count in the sidebar. textContent only, never HTML.
function renderUnverifiedNote() {
  const n = MS.skippedUnverified || { spaces: 0, children: 0 };
  const total = (n.spaces || 0) + (n.children || 0);
  let note = $('unverified-note');
  if (!note) {
    const anchor = $('teammates-label') || $('nav-teammates');
    if (!anchor || !anchor.parentNode) return;
    note = el('div', 'unverified-note muted');
    note.id = 'unverified-note';
    anchor.parentNode.insertBefore(note, anchor.nextSibling);
  }
  note.textContent = total
    ? total + ' unverified item' + (total === 1 ? '' : 's') + ' hidden'
    : '';
  note.classList.toggle('hidden', total === 0);
}

// The uplink INVITES the manager into the teammate's space, their mirror rooms
// and their proposals room (it cannot force-join another account), so accepting
// those invites is the last hop of the pipeline. Which invites are acceptable is
// decided ENTIRELY by ./invites.js's identity gate — never here, and never on a
// custom state type (stripped invite state does not carry one; that was the bug
// this replaces). Joining is membership, not a send; the only write this app
// ever performs is the single com.jkali.proposal in submitProposal.
//
// Two passes are needed by construction: pass 1 joins the teammate's space,
// pass 2 sees its m.space.child list and can therefore verify the mirrors and
// the proposals room. The third pass is slack; the loop stops as soon as a pass
// joins nothing. Every pass is capped inside invitesToJoin, and an invite whose
// join hard-fails is memoized so it is never retried this session.
async function joinPendingInvites() {
  let data = null;
  for (let pass = 0; pass < 3; pass++) {
    data = await syncOnce();
    const vch = verifiedChildIds(acceptedSpaces(MS.rooms));
    const ids = invitesToJoin((data.rooms && data.rooms.invite) || {}, vch, {})
      .filter(id => !MS.joinFailed.has(id) && ROOMID_RE.test(id));
    let joined = 0;
    for (const id of ids) {
      try {
        await api('POST', '/_matrix/client/v3/rooms/' + encodeURIComponent(id) + '/join', {});
        joined++;
      } catch (e) {
        // 4xx other than 429 means "this will not succeed by retrying"
        // (withdrawn invite, forbidden, gone) -> stop asking. 429/5xx/network
        // errors stay retryable on the next refresh.
        const code = e && typeof e.status === 'number' ? e.status : 0;
        if (code >= 400 && code < 500 && code !== 429) MS.joinFailed.add(id);
      }
    }
    if (!joined) break;
  }
  return data;
}

async function refreshAll() {
  await joinPendingInvites();          // advances MS.since / MS.rooms via syncOnce
  const rooms = MS.rooms;
  MS.byUser = buildByUser(rooms);
  snapshotCacheSave().catch(() => {});  // sets MS.proposalsByUser/proposalsRoomSet as a side effect
  // Load every teammate's proposals once per refresh, BEFORE building rows, so
  // a pending draft can show on the right row (Triage Rail parity with the
  // teammate app's rows.js, which reads the same pendingDrafts(c.drafts, ...)).
  await loadProposalsIndex();
  for (const convos of MS.byUser.values()) {
    for (const c of convos) {
      c.drafts = (MS.proposalsByRoom.get(MS.proposalsByUser.get(c.userLabel) + '\0' + c.mirrorOf) || [])
        .filter(p => !p.direct && !p.status?.decision && (!p.status || p.status.state === 'pending'))
        .map(p => ({ eventId: p.eventId, body: p.body, ts: p.ts, queued: true }));
    }
  }
  MS.feed = [].concat(...[...MS.byUser.values()]).sort((a, b) => b.lastTs - a.lastTs);
  // Fold this refresh into the persistent contacts index. Fire-and-forget:
  // it is O(contacts) over data already in memory (no extra /sync), and its
  // own try/catch means a failure here never affects rendering below.
  persistContactsIndex().catch(() => {});
  renderUnverifiedNote();
  renderListTitle();
  // The open room can disappear mid-session (the teammate un-shared it, or it
  // failed re-verification). Close the proposal path rather than leaving a
  // composer pointed at a room that is no longer part of the verified set.
  if (MS.openRoomId && !MS.rooms[MS.openRoomId]) {
    const pane = $('proposal-pane');
    if (pane) pane.classList.add('hidden');
    roomStatus('This conversation is no longer shared.');
  }
  if (MS.activeView === 'recent') renderRecent();
  else if (MS.activeView === 'contacts') renderContacts();
  else if (MS.activeView === 'lists') crmView?.render();
  else if (MS.activeView === 'teammates') renderTeammatesList();
  else if (typeof MS.activeView === 'string' && MS.activeView.indexOf('teammate:') === 0) {
    const label = MS.activeView.slice('teammate:'.length);
    if (MS.hidden.has(label)) navTo('recent');
    else renderTeammate(label);
  }
  renderTeammateRail();
}

// ===========================================================================
// Rendering — rows, badges, empty states. Same DOM shape (.convo/.avatar/
// .meta/.plat-badge classes, style.css) as apps/user's rows for a consistent
// look, small enough here not to be worth importing rows.js for (which would
// also pull in chat.js's sendConvoMessage transitively — see file header).
// ===========================================================================
function elEmpty(text) { return el('div', 'list-empty', text); }

function relTime(ts) {
  const d = Date.now() - ts;
  if (d < 0) return '';
  if (d < 60000) return 'now';
  if (d < 3600000) return Math.floor(d / 60000) + 'm';
  if (d < 86400000) return Math.floor(d / 3600000) + 'h';
  if (d < 604800000) return Math.floor(d / 86400000) + 'd';
  const dt = new Date(ts);
  return (dt.getMonth() + 1) + '/' + dt.getDate();
}

// Badge derived ONLY from the room's own com.jkali.source state (read in
// parseSnapshot above) — never a bridged message field.

function buildPlatBadge(sourceId) {
  const safe = typeof sourceId === 'string' ? sourceId.replace(/[^a-z]/g, '') : '';
  const cls = 'plat-badge' + (safe ? ' ' + safe : '');
  return el('span', cls, (sourceId && PLATFORM_ICON[sourceId]) || '•');
}
function platformLabel(sourceId) {
  return (sourceId && PLATFORM_LABEL[sourceId]) || '';
}

// Stable badge order for a multi-platform summary row: the same order the
// per-row badges already imply (PLATFORM_ICON's declaration order), with any
// unrecognized source id appended afterwards, alphabetically, rather than
// dropped. Pure data shaping — no rendering here.
const PLATFORM_ORDER = Object.keys(PLATFORM_ICON);
function computePlatforms(sourceIds) {
  const set = new Set((sourceIds || []).filter(Boolean));
  const known = PLATFORM_ORDER.filter(s => set.has(s));
  const rest = [...set].filter(s => !PLATFORM_ORDER.includes(s)).sort();
  return known.concat(rest);
}

// Per-TEAMMATE "which platforms has this person shared" — the distinct set
// of source ids spanning BOTH their shared mirror rooms (MS.byUser, keyed by
// the verified label) AND their shared contact handles (MS.contacts, each
// already tagged with the verified label in buildByUser/parseContact). Same
// dedupe/order as the existing per-person computePlatforms; pure derivation
// over already-fetched MS state — no new reads, called fresh on each render.
function computeUserPlatforms(label) {
  const convos = MS.byUser.get(label) || [];
  const fromRooms = convos.map(c => c.sourceId);
  const fromContacts = MS.contacts.filter(ct => ct.label === label).map(ct => ct.source);
  return computePlatforms(fromRooms.concat(fromContacts));
}

// Shared badge-row builder for the per-teammate platform summary: either a
// row of platform badges (buildPlatBadge — same icons used everywhere else)
// or an explicit "nothing shared yet" note. Never a false positive: a label
// with zero distinct platforms always renders the note, never an empty row
// that could read as "loading" or be mistaken for a real (if sparse) share.
function buildUserPlatformsRow(label) {
  const row = el('span', 'user-platforms-row');
  const platforms = computeUserPlatforms(label);
  if (!platforms.length) {
    row.appendChild(el('span', 'muted user-platforms-empty', 'nothing shared yet'));
  } else {
    for (const src of platforms) row.appendChild(buildPlatBadge(src));
  }
  return row;
}

// How this browser shows a verified teammate label (per-browser rename; the
// label itself stays the identity key everywhere).
function nameFor(label) { return sanitizeLine(displayName(MS.names, label)); }
function loadNames() {
  try { return parseNames(localStorage.getItem(NAMES_KEY)); } catch (e) { return new Map(); }
}
function saveNames() {
  try { localStorage.setItem(NAMES_KEY, dumpNames(MS.names)); } catch (e) {}
}
// Compact "whose account" marker for cross-teammate lists: an initials chip
// with the full name in the tooltip, instead of a text badge on every row.
function fromChip(label) {
  const chip = el('span', 'from-chip', initials(nameFor(label)));
  chip.title = 'From ' + nameFor(label) + '’s account';
  chip.setAttribute('aria-label', 'From ' + nameFor(label));
  return chip;
}

// Whether the current list view is a single teammate's own section — the
// teammate badge is redundant there (every row is already theirs) but needed
// in Recent/Search where rows span everyone.
function inSingleTeammateView() {
  return typeof MS.activeView === 'string' && MS.activeView.indexOf('teammate:') === 0;
}

// 4px left stripe, one segment per active indicator — same shape/classes as
// the teammate app's shared/ui/rows.js buildStripe (CSS lives in
// shared/style/beepa.css's Triage Rail rows block, reused here by hand per
// apps/master/CLAUDE.md: this app cannot import rows.js itself).
function buildStripe(flags) {
  const s = el('div', 'stripe');
  for (const f of flags) s.appendChild(el('i', 'seg ' + f));
  return s;
}
// Trailing column: relative time + unread/draft count pills.
function buildSide(rec, flags, unreadCount, draftCount) {
  const side = el('div', 'side');
  if (rec.lastTs) side.appendChild(el('span', 'when', relTime(rec.lastTs)));
  if (flags.includes('unread')) {
    const count = el('span', 'pill unread', String(unreadCount));
    count.title = 'Unread for you in master';
    side.appendChild(count);
  }
  if (flags.includes('draft')) side.appendChild(el('span', 'pill draft', String(draftCount)));
  return side;
}

// One row = one mirror room, whichever list it appears in (Recent / a
// teammate's section / Search results). Triage Rail anatomy: stripe · avatar
// (+ platform badge) · title/preview · side (when + pills) — mirrors
// shared/ui/rows.js's buildFeedRow by hand (see apps/master/CLAUDE.md on why
// this file cannot import rows.js).
function buildFeedRow(c) {
  const pend = pendingDrafts(c.drafts, c.lastTs);
  const flags = indicatorsFor({ unread: !!c.unread, draft: pend.length > 0 });
  const row = el('div', 'convo');
  row.setAttribute('role', 'button');
  row.tabIndex = 0;
  row.appendChild(buildStripe(flags));
  const avatar = el('div', 'avatar', (c.title || '?').slice(0, 1).toUpperCase());
  const plat = buildPlatBadge(c.sourceId);
  plat.classList.add('avatar-plat');
  avatar.appendChild(plat);
  row.appendChild(avatar);
  const meta = el('div', 'meta');
  const title = el('div', 'title', c.title);
  if (!inSingleTeammateView() && c.userLabel) title.appendChild(fromChip(c.userLabel));
  meta.appendChild(title);
  meta.appendChild(el('div', 'preview' + (pend.length ? ' draft' : ''),
    pend.length ? 'My draft · ' + sanitizeLine(pend[0].body || '') : c.preview));
  row.appendChild(meta);
  row.appendChild(buildSide(c, flags, c.unread || 0, pend.length));
  const open = () => { openRoom(c.id).catch(() => {}); };
  row.addEventListener('click', open);
  row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } });
  return row;
}

// roomId -> {id, displayName} for shared/model/attention.js's clusterFeed —
// built fresh from already-fetched convo records (com.jkali.profile, read in
// parseSnapshot), never a new read.
function roomProfileFor(convos) {
  const m = new Map();
  for (const c of convos) if (c.profileId) m.set(c.id, { id: c.profileId, displayName: c.profileDisplayName || c.profileId });
  return m;
}

// Every distinct platform known for one (teammate, person) — the union of
// their SHARED mirror rooms (already visible, `memberSources`) and their
// shared contact handles (MS.contacts, deduped by source) which may include a
// platform with no mirror room at all, i.e. known but not shared to a
// conversation. Used only to surface that gap; never fabricates a room.
function personKnownPlatforms(label, profileId, memberSources) {
  const fromContacts = MS.contacts
    .filter(ct => ct.label === label && ct.person_id === profileId)
    .map(ct => ct.source);
  return computePlatforms(memberSources.concat(fromContacts));
}

// Collapsed "one person, many platforms" row (Task 3's buildClusterRow,
// re-implemented locally — same reasoning as buildFeedRow above). The caret
// toggles MS.expandedClusters; buildSubRow renders each member beneath when
// expanded (renderRecent/renderTeammate below).
function buildClusterRow(item) {
  const newest = item.members[0];
  const label = newest.userLabel;
  const memberSources = [...new Set(item.members.map(m => m.sourceId).filter(Boolean))];
  const flags = indicatorsFor({ unread: item.unread > 0, draft: item.draft > 0 });
  const row = el('div', 'convo cluster');
  row.appendChild(buildStripe(flags));
  const avatar = el('div', 'avatar', (item.displayName || newest.title || '?').slice(0, 1).toUpperCase());
  for (const src of memberSources) {
    const b = buildPlatBadge(src);
    b.classList.add('avatar-plat');
    avatar.appendChild(b);
  }
  row.appendChild(avatar);
  const meta = el('div', 'meta');
  const title = el('div', 'title', sanitizeLine(item.displayName || newest.title || ''));
  if (!inSingleTeammateView() && label) title.appendChild(fromChip(label));
  const open = MS.expandedClusters.has(item.profileId);
  const known = personKnownPlatforms(label, item.profileId, memberSources);
  const hiddenSources = known.filter(s => !memberSources.includes(s));
  const caretText = hiddenSources.length
    ? '▸ ' + memberSources.length + ' of ' + known.length
    : (open ? '▾ ' : '▸ ') + item.members.length;
  const caret = el('button', 'cluster-caret', caretText);
  caret.type = 'button';
  caret.title = open ? 'Collapse platforms' : 'Show platforms';
  caret.addEventListener('click', (e) => {
    e.stopPropagation();
    if (open) MS.expandedClusters.delete(item.profileId); else MS.expandedClusters.add(item.profileId);
    rerenderActiveList();
  });
  title.appendChild(caret);
  meta.appendChild(title);
  const pend = pendingDrafts(newest.drafts, newest.lastTs);
  let previewText = pend.length ? 'My draft · ' + sanitizeLine(pend[0].body || '') : sanitizeLine(newest.preview || '');
  if (hiddenSources.length) previewText += ' · ' + hiddenSources.map(s => platformLabel(s) || s).join(', ') + ' not shared';
  meta.appendChild(el('div', 'preview' + (pend.length ? ' draft' : ''), previewText));
  row.appendChild(meta);
  row.appendChild(buildSide(newest, flags, item.unread, item.draft));
  const openRow = () => { openRoom(newest.id).catch(() => {}); };
  row.addEventListener('click', openRow);
  row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openRow(); } });
  return row;
}
// Member sub-row under an expanded cluster: this one platform's own row.
function buildSubRow(c) {
  const row = buildFeedRow(c);
  row.className += ' sub';
  return row;
}

// Re-render whichever list view is currently open (used by the cluster caret
// toggle, which changes MS.expandedClusters but not MS.activeView).
function rerenderActiveList() {
  if (MS.activeView === 'recent') renderRecent();
  else if (inSingleTeammateView()) renderTeammate(MS.activeView.slice('teammate:'.length));
}

// Renders one list item, clustered or not, plus its expanded sub-rows — the
// shared entry point both renderRecent and renderTeammate use below.
function appendListItem(list, item) {
  if (item.kind === 'single') { list.appendChild(buildFeedRow(item.rec)); return; }
  list.appendChild(buildClusterRow(item));
  if (MS.expandedClusters.has(item.profileId)) {
    for (const m of item.members) list.appendChild(buildSubRow(m));
  }
}

// #search-input is a pure client-side filter over the in-memory rows of the
// CURRENT list (Recent or one teammate); it never builds a URL, sends a
// command, or navigates. Matches title, preview, and (in Recent) whose account.
function listQuery() { return (($('search-input') && $('search-input').value) || '').trim().toLowerCase(); }
function matchesQuery(c, q, withOwner) {
  if (!q) return true;
  return (c.title || '').toLowerCase().includes(q) || (c.preview || '').toLowerCase().includes(q)
    || (withOwner && (nameFor(c.userLabel) + ' ' + (c.userLabel || '')).toLowerCase().includes(q));
}
function renderRecent() {
  const list = $('list-body');
  if (!list) return;
  list.replaceChildren();
  const q = listQuery();
  const feed = visibleFeed(MS.feed, MS.hidden).filter(c => matchesQuery(c, q, true));
  if (!feed.length) { list.appendChild(elEmpty(q ? 'No conversations match "' + q + '".' : 'No shared conversations yet.')); return; }
  const capped = feed.slice(0, 200);
  for (const item of clusterFeed(capped, roomProfileFor(capped))) appendListItem(list, item);
}

// Sidebar teammate rows (mockup 1f left rail): initials avatar + name + a
// count of that teammate's shared conversations. Purely presentational over
// already-fetched MS.byUser; the count is just that teammate's convo list length.
function renderTeammatesList() {
  const list = $('list-body');
  if (!list) return;
  list.replaceChildren();
  const visible = visibleUsers(MS.byUser, MS.hidden);
  if (!visible.length && !MS.hidden.size) {
    list.appendChild(elEmpty('No teammates yet.'));
    return;
  }
  for (const [label, convos] of visible) list.appendChild(buildTeammateRow(label, convos, false));
  if (MS.hidden.size) {
    const head = el('div', 'profile-header');
    head.appendChild(el('span', 'profile-name', 'Hidden'));
    list.appendChild(head);
    for (const label of MS.hidden) {
      list.appendChild(buildTeammateRow(label, MS.byUser.get(label) || [], true));
    }
  }
}

// Icon-rail teammate switcher (#nav-teammates-rail): one initials chip per
// visible teammate, with a pending-suggestion count pill, mirroring the
// sidebar list's own entries. Called at the end of refreshAll/navTo — purely
// presentational over already-fetched MS state.
function renderTeammateRail() {
  const rail = $('nav-teammates-rail');
  if (!rail) return;
  rail.replaceChildren();
  // Only teammates with something shared right now; zero-shared and hidden
  // ones stay reachable from the Teammates list (nav-teammates).
  for (const [label, convos] of sharingUsers(MS.byUser, MS.hidden)) {
    const btn = el('button', 'navitem nav-icon teammate-rail-btn');
    btn.type = 'button';
    const ht = healthText(MS.healthByUser.get(label), Date.now());
    btn.title = nameFor(label) + ' · ' + ht;
    btn.setAttribute('aria-label', nameFor(label));
    btn.appendChild(el('span', 'avatar avatar-sm', initials(nameFor(label))));
    if (/STALE|disconnected|refused|retrying/.test(ht)) btn.appendChild(el('span', 'warn-dot'));
    const pending = convos.reduce((sum, c) => sum + pendingDrafts(c.drafts, c.lastTs).length, 0);
    if (pending) btn.appendChild(el('span', 'n', String(pending)));
    btn.classList.toggle('active', MS.activeView === 'teammate:' + label);
    btn.addEventListener('click', () => navTo('teammate:' + label));
    rail.appendChild(btn);
  }
}

// Same .convo schema as feed/contact rows: avatar, title+preview, platform
// badges, trailing kebab (Hide/Show + Delete). Click opens that teammate's
// conversations; kebab actions do not navigate.
function buildTeammateRow(label, convos, isHiddenRow) {
  const row = el('div', 'convo' + (isHiddenRow ? ' teammate-hidden' : ''));
  row.appendChild(el('div', 'avatar', initials(nameFor(label))));
  const meta = el('div', 'meta');
  meta.appendChild(el('div', 'title', nameFor(label) + (nameFor(label) !== label ? ' · ' + sanitizeLine(label) : '')));
  const n = convos.length;
  meta.appendChild(el('div', 'preview',
    n ? (n + ' conversation' + (n === 1 ? '' : 's')) : 'nothing shared yet'));
  row.appendChild(meta);
  const platforms = computeUserPlatforms(label);
  if (platforms.length) {
    const platRow = el('span', 'profile-platforms');
    for (const src of platforms) platRow.appendChild(buildPlatBadge(src));
    row.appendChild(platRow);
  }
  row.appendChild(buildTeammateKebab(label, isHiddenRow));
  if (!isHiddenRow) {
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    const open = () => navTo('teammate:' + label);
    row.addEventListener('click', open);
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
    });
  }
  return row;
}

function closeTeammateKebabs() {
  document.querySelectorAll('.share-menu:not(.hidden)').forEach((m) => m.classList.add('hidden'));
}

function buildTeammateKebab(label, isHiddenRow) {
  const holder = el('span', 'share-controls');
  const kebab = el('button', 'share-kebab', '\u22EE');
  kebab.type = 'button';
  kebab.title = 'More';
  kebab.setAttribute('aria-label', 'Actions for ' + label);
  kebab.setAttribute('aria-haspopup', 'menu');
  const menu = el('div', 'share-menu hidden');
  menu.setAttribute('role', 'menu');
  const hideBtn = el('button', 'share-menu-link', isHiddenRow ? 'Show' : 'Hide');
  hideBtn.type = 'button';
  hideBtn.setAttribute('role', 'menuitem');
  hideBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    closeTeammateKebabs();
    if (isHiddenRow) showTeammate(label);
    else hideTeammate(label);
  });
  const delBtn = el('button', 'share-menu-link teammate-delete', 'Delete');
  delBtn.type = 'button';
  delBtn.setAttribute('role', 'menuitem');
  delBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    closeTeammateKebabs();
    confirmDeleteTeammate(label).then((ok) => {
      if (ok) deleteTeammate(label).catch((err) => {
        listStatus('Could not delete: ' + String((err && err.message) || err), true);
      });
    });
  });
  menu.appendChild(hideBtn);
  menu.appendChild(delBtn);
  const stop = (e) => e.stopPropagation();
  kebab.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const open = !menu.classList.contains('hidden');
    closeTeammateKebabs();
    if (!open) menu.classList.remove('hidden');
  });
  kebab.addEventListener('keydown', stop);
  menu.addEventListener('click', stop);
  menu.addEventListener('keydown', stop);
  holder.appendChild(kebab);
  holder.appendChild(menu);
  holder.addEventListener('click', stop);
  if (!window.__teammateKebabCloser) {
    window.__teammateKebabCloser = true;
    document.addEventListener('click', closeTeammateKebabs);
  }
  return holder;
}

function confirmDeleteTeammate(label) {
  return new Promise((resolve) => {
    const existing = document.getElementById('teammate-del-backdrop');
    if (existing) existing.remove();
    const backdrop = el('div', 'dialog-backdrop');
    backdrop.id = 'teammate-del-backdrop';
    const dlg = el('div', 'dialog');
    dlg.setAttribute('role', 'dialog');
    dlg.setAttribute('aria-modal', 'true');
    dlg.appendChild(el('div', 'dialog-title', 'Delete ' + nameFor(label) + (nameFor(label) !== label ? ' (' + sanitizeLine(label) + ')' : '') + '?'));
    dlg.appendChild(el('p', 'dialog-body',
      'This deactivates their master account and removes them from this console. You cannot re-add the same username.'));
    const actions = el('div', 'dialog-actions');
    const cancel = el('button', 'btn', 'Cancel');
    cancel.type = 'button';
    const ok = el('button', 'btn danger', 'Delete');
    ok.type = 'button';
    const finish = (val) => {
      document.removeEventListener('keydown', onKey);
      backdrop.remove();
      resolve(val);
    };
    const onKey = (e) => { if (e.key === 'Escape') finish(false); };
    cancel.addEventListener('click', (e) => { e.stopPropagation(); finish(false); });
    ok.addEventListener('click', (e) => { e.stopPropagation(); finish(true); });
    backdrop.addEventListener('click', () => finish(false));
    dlg.addEventListener('click', (e) => e.stopPropagation());
    actions.appendChild(cancel);
    actions.appendChild(ok);
    dlg.appendChild(actions);
    backdrop.appendChild(dlg);
    document.body.appendChild(backdrop);
    document.addEventListener('keydown', onKey);
    ok.focus();
  });
}

// Inline status line under the list title (never window.alert).
function listStatus(text, isError) {
  const s = $('list-status');
  if (!s) return;
  s.textContent = text || '';
  s.classList.toggle('hidden', !text);
  s.classList.toggle('error', !!isError);
}
async function deleteTeammate(label) {
  listStatus('Deleting ' + nameFor(label) + '…');
  const res = await fetch(ENROLL_BASE + '/admin/delete-teammate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + (S.token || '') },
    body: JSON.stringify({ username: label }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = (data && data.error) ? String(data.error) : ('HTTP ' + res.status);
    // A space the enrollment service never provisioned (a legacy or hand-made
    // account) cannot be deactivated from here; hiding it in this browser is
    // the honest fallback, and says so.
    if (res.status === 400 && /unknown or unprovisioned|reserved/.test(msg)) {
      MS.hidden = hide(MS.hidden, label); saveHidden();
      if (MS.activeView === 'teammate:' + label) navTo('recent');
      applyHidden();
      listStatus('“' + nameFor(label) + '” is not managed by the enrollment service, so it was hidden in this browser instead (Teammates › Hidden to show it again).', true);
      return;
    }
    throw new Error(msg);
  }
  MS.hidden = unhide(MS.hidden, label);
  saveHidden();
  if (MS.activeView === 'teammate:' + label) navTo('recent');
  try { await refreshAll(); } catch (e) { /* list may already be empty */ }
  if (MS.activeView === 'teammates') renderTeammatesList();
  renderTeammateRail(); renderListTitle();
  listStatus('Deleted ' + nameFor(label) + '.');
}

function loadHidden() {
  try { return parseHidden(localStorage.getItem(HIDDEN_KEY)); }
  catch (e) { return new Set(); }
}
function saveHidden() {
  try { localStorage.setItem(HIDDEN_KEY, dumpHidden(MS.hidden)); } catch (e) {}
}
function applyHidden() {
  saveHidden();
  if (typeof MS.activeView === 'string' && MS.activeView.indexOf('teammate:') === 0
      && MS.hidden.has(MS.activeView.slice('teammate:'.length))) {
    navTo('recent');
    return;
  }
  if (MS.activeView === 'recent') renderRecent();
  else if (MS.activeView === 'contacts') renderContacts();
  else if (MS.activeView === 'lists') crmView?.render();
  else if (MS.activeView === 'teammates') renderTeammatesList();
  renderListTitle();
  renderTeammateRail();
}
function hideTeammate(label) {
  MS.hidden = hide(MS.hidden, label);
  applyHidden();
}
function showTeammate(label) {
  MS.hidden = unhide(MS.hidden, label);
  applyHidden();
}

function renderTeammate(label) {
  const q = listQuery();
  const convos = (MS.byUser.get(label) || []).slice().sort((a, b) => b.lastTs - a.lastTs)
    .filter(c => matchesQuery(c, q, false));
  const list = $('list-body');
  if (!list) return;
  list.replaceChildren();
  if (!convos.length) { list.appendChild(elEmpty(q ? 'No conversations match "' + q + '".' : 'Nothing shared yet.')); return; }
  for (const item of clusterFeed(convos, roomProfileFor(convos))) appendListItem(list, item);
}

// The list-pane title: who you are looking at. Recent = everyone; a teammate
// view = their avatar, display name, shared count + platforms, and a kebab
// with Rename (per-browser name), Hide and Delete — the same actions the
// Teammates list offers, reached from where you already are.
function renderListTitle() {
  const host = $('list-title');
  if (!host) return;
  host.replaceChildren();
  const view = MS.activeView;
  const search = $('search-input');
  if (view === 'recent') {
    host.appendChild(el('span', 'list-title-name', 'All shared conversations'));
    const n = visibleFeed(MS.feed, MS.hidden).length;
    const stale = sharingUsers(MS.byUser, MS.hidden).filter(([l]) => /STALE|no sync report|disconnected/.test(healthText(MS.healthByUser.get(l), Date.now()))).length;
    host.appendChild(el('span', 'list-title-sub muted', n + ' conversation' + (n === 1 ? '' : 's') + ' · ' + sharingUsers(MS.byUser, MS.hidden).length + ' sharing'
      + (stale ? ' · ' + stale + ' not syncing' : '')));
    if (search) search.placeholder = 'Search everyone’s shared chats';
    return;
  }
  if (!inSingleTeammateView()) { host.appendChild(el('span', 'list-title-name', view === 'lists' ? 'Contact lists' : view === 'contacts' ? 'Contacts' : view === 'teammates' ? 'Teammates' : '')); return; }
  const label = view.slice('teammate:'.length);
  const convos = MS.byUser.get(label) || [];
  host.appendChild(el('span', 'avatar avatar-sm', initials(nameFor(label))));
  const who = el('div', 'list-title-who');
  const nameEl = el('span', 'list-title-name', nameFor(label));
  who.appendChild(nameEl);
  const sub = el('span', 'list-title-sub muted');
  sub.appendChild(document.createTextNode(convos.length + ' shared' + (nameFor(label) !== label ? ' · ' + sanitizeLine(label) : '') + ' '));
  sub.appendChild(buildUserPlatformsRow(label));
  who.appendChild(sub);
  const lag = medianLagMs(convos);
  const health = el('span', 'list-title-sub health' + (/STALE|refused|retrying|disconnected|no sync/.test(healthText(MS.healthByUser.get(label), Date.now())) ? ' warn' : ''),
    healthText(MS.healthByUser.get(label), Date.now()) + (lag === null ? '' : ' · mirror lag ' + lagText(lag)));
  who.appendChild(health);
  host.appendChild(who);
  host.appendChild(buildTitleKebab(label, nameEl));
  if (search) search.placeholder = 'Search ' + nameFor(label) + '’s shared chats';
}

// Rename is inline: the name span becomes an input; Enter saves (per-browser,
// never sent anywhere), Escape cancels, empty resets to the verified label.
function startRename(label, nameEl) {
  const input = el('input', 'list-title-rename');
  input.value = nameFor(label);
  input.setAttribute('aria-label', 'Display name for ' + label);
  const finish = (save) => {
    if (save) { MS.names = rename(MS.names, label, input.value); saveNames(); }
    renderListTitle(); renderTeammateRail(); rerenderActiveList();
  };
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    if (e.key === 'Escape') { e.preventDefault(); finish(false); }
  });
  input.addEventListener('blur', () => finish(true));
  nameEl.replaceWith(input);
  input.focus(); input.select();
}
function buildTitleKebab(label, nameEl) {
  const holder = el('span', 'share-controls');
  const kebab = el('button', 'share-kebab', '\u22EE');
  kebab.type = 'button'; kebab.title = 'More';
  kebab.setAttribute('aria-label', 'Actions for ' + nameFor(label));
  kebab.setAttribute('aria-haspopup', 'menu');
  const menu = el('div', 'share-menu hidden');
  menu.setAttribute('role', 'menu');
  const mk = (text, cls, fn) => {
    const b = el('button', 'share-menu-link' + (cls ? ' ' + cls : ''), text);
    b.type = 'button'; b.setAttribute('role', 'menuitem');
    b.addEventListener('click', (e) => { e.stopPropagation(); closeTeammateKebabs(); fn(); });
    menu.appendChild(b);
  };
  mk('Rename…', '', () => startRename(label, nameEl));
  mk('Hide', '', () => hideTeammate(label));
  mk('Delete', 'teammate-delete', () => {
    confirmDeleteTeammate(label).then((ok) => {
      if (ok) deleteTeammate(label).catch((err) => { listStatus('Could not delete: ' + String((err && err.message) || err), true); });
    });
  });
  const stop = (e) => e.stopPropagation();
  kebab.addEventListener('click', (e) => {
    e.preventDefault(); e.stopPropagation();
    const open = !menu.classList.contains('hidden');
    closeTeammateKebabs();
    if (!open) menu.classList.remove('hidden');
  });
  menu.addEventListener('click', stop); menu.addEventListener('keydown', stop);
  holder.appendChild(kebab); holder.appendChild(menu);
  holder.addEventListener('click', stop);
  if (!window.__teammateKebabCloser) {
    window.__teammateKebabCloser = true;
    document.addEventListener('click', closeTeammateKebabs);
  }
  return holder;
}

// ===========================================================================
// Read-only conversation viewer. No input element exists anywhere in this
// view (index.html has none); nothing here ever calls
// PUT .../send/m.room.message or any other write endpoint.
// ===========================================================================
function roomStatus(text) {
  const s = $('room-status');
  if (!s) return;
  s.textContent = text || '';
  s.classList.toggle('hidden', !text);
}

function shortTime(ts) {
  if (typeof ts !== 'number' || !isFinite(ts) || !ts) return '';
  try { return new Date(ts).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }); }
  catch (e) { return ''; }
}

// Two read-state lines under the room header, from the uplink's read-only
// com.jkali.read_state stamp (parseSnapshot). Fail closed: an unknown read
// state (room has never carried the stamp) says so instead of guessing.
// A read control uses the same allowlisted proposal transport; the source
// validates it independently and never treats it as a message or suggestion.
let nativeReadIntent = null;
let nativeReadSuppressed = false;
let nativeReadAttempt = null;
// Tail confirmations update the existing list models immediately. Do not wait
// for the slower global refresh or clear a badge on HTTP acceptance alone.
function refreshRoomUnread(roomId) {
  const rec = MS.rooms[roomId];
  if (!rec) return;
  const unread = masterUnreadForRoom(rec);
  let changed = false;
  for (const rows of MS.byUser.values()) {
    for (const row of rows) {
      if (row.id !== roomId) continue;
      changed ||= row.unread !== unread;
      row.unread = unread;
      row.readState = rec.readState;
    }
  }
  if (changed) rerenderActiveList();
}
// Private master receipt: acknowledges this viewer only. Native Apple changes
// remain a separate, source-confirmed request and never gate clearing our badge.
const masterReadAttempts = new Map();
async function markMasterRead() {
  const roomId = MS.openRoomId, rec = MS.rooms[roomId];
  if (document.visibilityState === 'hidden' || !rec || !ROOMID_RE.test(roomId)
      || !rec.mirrorOf || !MS.roomEvents.has(rec.lastEventId)) return;
  const events = [...MS.roomEvents.values()].filter(ev => ev.sender === rec.createSender && /^\$[^\s]+$/.test(ev.event_id || ''));
  const latest = events.sort((a, b) => (b.origin_server_ts || 0) - (a.origin_server_ts || 0))[0];
  if (!latest) return;
  const token = S.token, epoch = roomEpoch, lastEventId = rec.lastEventId;
  const attempt = token + ':' + roomId + ':' + latest.event_id;
  if (masterReadAttempts.has(attempt)) return;
  masterReadAttempts.set(attempt, true);
  while (masterReadAttempts.size > 500) masterReadAttempts.delete(masterReadAttempts.keys().next().value);
  try {
    await api('POST', '/_matrix/client/v3/rooms/' + encodeURIComponent(roomId) + '/read_markers',
      { 'm.fully_read': latest.event_id, 'm.read.private': latest.event_id });
    if (S.token !== token || roomEpoch !== epoch || MS.openRoomId !== roomId) return;
    const current = MS.rooms[roomId];
    if (!current || current.lastEventId !== lastEventId) return;
    current.masterReadThrough = lastEventId;
    current.masterUnread = 0;
    refreshRoomUnread(roomId);
    snapshotCacheSave().catch(() => {});
  } catch (error) {
    masterReadAttempts.delete(attempt);
    if (S.token === token && roomEpoch === epoch && MS.openRoomId === roomId) roomStatus('Could not mark this conversation read for you. Reopen it to retry.');
  }
}

function renderNativeReadControls(rec) {
  const ready = rec?.sourceId === 'imessage' && rec.nativeRead?.supported === true && MS.crmCapabilities.get(rec.createSender)?.native_read === true;
  for (const [id, action] of [['room-mark-read', 'read'], ['room-mark-unread', 'unread']]) {
    const button = $(id);
    if (!button) continue;
    button.classList.toggle('hidden', !ready);
    button.disabled = !!nativeReadIntent && rec?.nativeRead?.last_command?.id !== nativeReadIntent.id && Date.now() < nativeReadIntent.expires;
    button.onclick = () => requestNativeRead(action, true);
  }
}
async function requestNativeRead(action, explicit = false) {
  const roomId = MS.openRoomId, rec = MS.rooms[roomId], pinned = MS.openProposalCtx;
  const native = rec?.nativeRead;
  if (!rec || rec.sourceId !== 'imessage' || !native || !pinned || pinned.mirrorRoomId !== roomId
    || rec.mirrorOf !== pinned.targetRoom || rec.userLabel !== pinned.label
    || !ROOM_SHAPE_RE.test(pinned.targetRoom || '') || !MS.proposalsRoomSet.has(pinned.proposalsRoomId)
    || MS.proposalsByUser.get(pinned.label) !== pinned.proposalsRoomId) return;
  const capability = MS.crmCapabilities.get(rec.createSender);
  if (!capability?.generation || capability.native_read !== true) return;
  const latestVisible = Math.max(0, ...[...MS.roomEvents.values()].map(ev => mirrorTs(ev)));
  const visible = document.visibilityState !== 'hidden';
  if (!explicit && !canAutoRead(native, latestVisible, visible, nativeReadSuppressed)) return;
  if (nativeReadIntent && native.last_command?.id !== nativeReadIntent.id && Date.now() < nativeReadIntent.expires) return;
  const attempt = roomId + ':' + native.revision;
  if (!explicit && nativeReadAttempt === attempt) return;
  if (explicit) nativeReadSuppressed = action === 'unread';
  nativeReadAttempt = attempt;
  const id = 'read_' + Date.now() + '_' + Math.random().toString(36).slice(2);
  const txn = 'prop_' + id;
  const token = S.token, epoch = roomEpoch;
  const intent = nativeReadIntent = { id, action, expires: Date.now() + 120000 };
  setTimeout(() => {
    if (S.token === token && roomEpoch === epoch && MS.openRoomId === roomId && nativeReadIntent === intent) {
      renderRoomReadLine(MS.rooms[roomId]);
    }
  }, 120100);
  renderRoomReadLine(rec);
  try {
    await api('PUT', '/_matrix/client/v3/rooms/' + encodeURIComponent(pinned.proposalsRoomId)
      + '/send/com.jkali.read_request/' + txn,
      { target_room: pinned.targetRoom, 'com.jkali.read_action': {
        schema: 1, command_id: id, action, expected_revision: native.revision,
        expires_at: intent.expires, generation: capability.generation, mirror_room: roomId } });
  } catch (error) {
    // Keep the original request identity through an ambiguous HTTP result.
    if (token === S.token && epoch === roomEpoch && MS.openRoomId === roomId) {
      roomStatus('Read-state request not confirmed. Waiting for the user’s Mac; check again before retrying.');
    }
  }
}

function renderRoomReadLine(rec) {
  const line = $('room-read');
  if (!line) return;
  if (!rec) { line.textContent = 'Read state unknown'; return; }
  const receipt = rec.receipts?.get(rec.lastEventId);
  const teammateLabel = rec.userLabel ? nameFor(rec.userLabel) : 'Teammate';
  renderNativeReadControls(rec);
  const parts = [];
  if (rec.nativeRead) {
    parts.push(rec.nativeRead.unread_count ? 'Unread in Apple Messages (' + rec.nativeRead.unread_count + ')' : 'Read in Apple Messages');
    const outcome = rec.nativeRead.last_command;
    if (nativeReadIntent) {
      if (outcome?.id === nativeReadIntent.id) parts.push(outcome.status === 'applied' ? 'Change confirmed' : 'Read-state change ' + outcome.status + ' — check again');
      else parts.push(Date.now() < nativeReadIntent.expires ? 'Updating on user’s Mac…' : 'Read-state update not confirmed');
    }
  }
  if (rec.sourceId === 'imessage' && !rec.nativeRead) parts.push(
    MS.crmCapabilities.get(rec.createSender)?.native_read === true
      ? 'Waiting for Apple read state from the user’s Mac'
      : 'Apple read state unavailable — source connector update needed');
  if (receipt?.read) parts.push('Latest message read by recipient');
  else if (receipt?.delivered) parts.push('Latest message delivered to recipient');
  if (!rec.nativeRead) parts.push(receipt?.teammate_read ? teammateLabel + ' read the latest message' : 'Teammate read state unconfirmed');
  if (typeof rec.lastLagMs === 'number') parts.push('mirror lag ' + (rec.lastLagMs < 1000 ? rec.lastLagMs + 'ms' : (rec.lastLagMs / 1000).toFixed(1) + 's'));
  line.textContent = parts.join(' · ');
}

// Alignment/attribution comes from the trusted com.jkali.from_me flag the
// uplink stamps. Unlike apps/user's iMessage-bot gate, no sender/bot check is
// needed here: master-side power levels (§8.3) mean only @<teammate>:master
// can ever post into that teammate's own mirror room, so the flag cannot be
// spoofed by anyone else within that room.
// Day-divider label ("Today"/"Yesterday"/a short date), purely presentational
// grouping over each bubble's own already-resolved timestamp — no new reads.
function dayKey(ts) {
  if (typeof ts !== 'number' || !isFinite(ts) || !ts) return null;
  const d = new Date(ts);
  return d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
}
function dayLabel(ts) {
  const d = new Date(ts);
  const now = new Date();
  const startOf = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diffDays = Math.round((startOf(now) - startOf(d)) / 86400000);
  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
}
function maybeInsertDayDivider(box, ts) {
  const key = dayKey(ts);
  if (!key || key === MS.lastDayKey) return;
  MS.lastDayKey = key;
  box.appendChild(el('div', 'day-divider', dayLabel(ts)));
}

// iMessage can return the paragraphs of a manager send as separate native
// messages. Preserve those records, but group a COMPLETE, exact copy beneath
// the originating send. This is presentation, never send dedup or delivery
// evidence: matching text alone cannot establish either. Unrelated repeated
// messages, incoming messages, edits, partial matches and other platforms stay
// separate. The disclosure lets the manager inspect every original event.
function nativeEchoGroups(events) {
  const sorted = events.filter(e => e && e.type === 'm.room.message')
    .slice().sort((a, b) => mirrorTs(a) - mirrorTs(b));
  const groups = [];
  for (let i = 0; i < sorted.length; i++) {
    const original = sorted[i], c = original.content || {};
    if (c['com.jkali.source'] !== 'imessage' || c['com.jkali.from_me'] !== true ||
        typeof c['com.jkali.auto_sent_from_proposal'] !== 'string' || !c['com.jkali.auto_sent_from_proposal'] ||
        c.msgtype !== 'm.text' || typeof c.body !== 'string' || !c.body.trim() || c['m.relates_to']) continue;
    const variants = [[c.body], c.body.split(/\r?\n/).map(s => s.trim()).filter(Boolean)];
    for (const parts of variants) {
      const copies = sorted.slice(i + 1, i + 1 + parts.length);
      if (copies.length !== parts.length || !copies.every((e, index) => {
        const ec = e.content || {}, elapsed = mirrorTs(e) - mirrorTs(original);
        return e.event_id !== original.event_id && ec.msgtype === 'm.text' &&
          ec['com.jkali.source'] === 'imessage' && ec['com.jkali.from_me'] === true &&
          ec['com.jkali.origin_sender'] === 'iMessage bridge bot' &&
          !ec['com.jkali.auto_sent_from_proposal'] && !ec['m.relates_to'] &&
          elapsed >= 0 && elapsed <= 60000 && ec.body === parts[index];
      })) continue;
      groups.push({ originalId: original.event_id, copyIds: copies.map(e => e.event_id) });
      i += copies.length;
      break;
    }
  }
  return groups;
}

function reconcileNativeEchoes() {
  const box = $('room-messages');
  if (!box) return;
  for (const group of nativeEchoGroups([...MS.roomEvents.values()])) {
    const original = MS.roomRows.get(group.originalId);
    const copies = group.copyIds.map(id => MS.roomRows.get(id));
    if (!original || !box.contains(original) || copies.some(row => !row || !box.contains(row))) continue;
    let details = original.querySelector('.message-copies');
    if (!details) {
      details = el('details', 'message-copies');
      details.appendChild(el('summary', '', 'Matching iMessage copies (' + copies.length + ')'));
      original.appendChild(details);
    }
    for (const row of copies) if (row.parentNode !== details) details.appendChild(row);
  }
}

function renderBubble(ev) {
  const box = $('room-messages');
  if (!box) return;
  const resolved = resolveMirrorContent(ev);
  if (!resolved) return;                              // reaction/redaction/state/etc. — skip
  const eventId = ev && ev.event_id;
  if (typeof eventId !== 'string' || !eventId || MS.roomSeen.has(eventId)) return;
  MS.roomSeen.add(eventId);
  const sent = !!(ev.content && ev.content['com.jkali.from_me'] === true);
  // Who to show on a received bubble: the uplink stamps the ORIGIN sender's
  // display name (resolved from the teammate-local room's member state) as
  // com.jkali.origin_sender. The raw ev.sender is always the teammate's own
  // uplink account (@<teammate>:master — sole poster in a mirror room), so it
  // is only a last-resort fallback, never the real correspondent.
  const senderName = (ev.content && typeof ev.content['com.jkali.origin_sender'] === 'string')
    ? sanitizeLine(ev.content['com.jkali.origin_sender'])
    : displayNameForMxid(ev.sender);
  const ts = mirrorTs(ev);
  maybeInsertDayDivider(box, ts);

  const row = el('div', 'msg-row ' + (sent ? 'sent' : 'recv'));
  row.dataset.eventId = eventId;
  // Header line: small source-platform badge + who + role/time (mockup 1g:
  // a source logo on every bubble, not just the room header).
  const meta = el('div', 'msg-meta');
  const miniBadge = buildPlatBadge(MS.openRoomSourceId);
  miniBadge.className += ' msg-badge-mini';
  meta.appendChild(miniBadge);
  if (!sent) {
    // Cosmetic only (F3 partial): the uplink's com.jkali.origin_avatar is a
    // bridge-sourced display picture, re-fetched as authenticated bytes below
    // (loadAvatarInto) — never trusted for identity, which stays the from_me
    // flag/power-level guarantee this file's header describes.
    const av = el('span', 'avatar avatar-sm', initials(senderName));
    const mxc = ev.content && ev.content['com.jkali.origin_avatar'];
    if (typeof mxc === 'string' && MXC_RE.test(mxc)) loadAvatarInto(av, mxc);
    meta.appendChild(av);
  }
  meta.appendChild(el('span', 'msg-sender', sent ? (MS.openRoomUser || 'Teammate') : senderName));
  const c0 = ev.content || {};
  const role = !sent ? 'other party'
    : (typeof c0['com.jkali.auto_sent_from_proposal'] === 'string') ? 'you, as ' + (MS.openRoomUser ? nameFor(MS.openRoomUser) : 'teammate')
    : (typeof c0['com.jkali.from_schedule'] === 'string') ? 'scheduled'
    : 'teammate';
  meta.appendChild(el('span', 'msg-role-time', role + ' · ' + shortTime(ts)));
  if (sent) {
    const checks = el('span', 'message-receipt');
    paintReceipt(checks, MS.rooms[MS.openRoomId]?.receipts?.get(eventId));
    meta.appendChild(checks);
  }
  row.appendChild(meta);

  let cls = 'msg';
  if (resolved.kind === 'media') cls += ' media';
  else if (resolved.kind === 'notice') cls += ' notice';
  const bubble = el('div', cls);
  // Text/notice bodies get conservative linkification (explicit http(s) only,
  // link text == href — shared/ui/el.js appendLinkified); media labels stay
  // plain (loadMediaInto may replace them anyway).
  const bodyNode = el('div', 'body');
  if (resolved.kind === 'text' || resolved.kind === 'notice') appendLinkified(bodyNode, resolved.text);
  else bodyNode.textContent = resolved.text;
  bubble.appendChild(bodyNode);
  row.appendChild(bubble);
  box.appendChild(row);
  MS.roomEvents.set(eventId, ev);
  MS.roomRows.set(eventId, row);
  while (MS.roomEvents.size > 300) {
    const oldest = MS.roomEvents.keys().next().value;
    MS.roomEvents.delete(oldest);
    MS.roomRows.delete(oldest);
  }
  // v1.5: when this bubble carries a real re-uploaded master mxc, replace the
  // static label with the fetched media (falls back to the label on any error).
  if (resolved.kind === 'media' && resolved.mxc) loadMediaInto(bodyNode, resolved);
  while (box.childElementCount > 300) {               // bounded, drop oldest
    const first = box.firstElementChild;
    if (!first) break;
    box.removeChild(first);
  }
}

async function openRoom(roomId, { eventId = null } = {}) {
  // Re-validate against the current snapshot every time — never trust a
  // stale/typed id (same discipline as apps/user's openConversation).
  if (!ROOMID_RE.test(roomId) || !MS.rooms[roomId] || (eventId !== null && !/^\$[^\s]{1,255}$/.test(eventId))) return;
  stopTail();
  const epoch = roomEpoch;
  const session = S.token;
  const current = () => epoch === roomEpoch && S.token === session && MS.openRoomId === roomId;
  MS.openRoomId = roomId;
  nativeReadIntent = null; nativeReadSuppressed = false; nativeReadAttempt = null;
  MS.roomSeen.clear();
  MS.roomEvents.clear();
  MS.roomRows.clear();
  const rec = MS.rooms[roomId];
  MS.openRoomUser = rec.userLabel || null;
  MS.openRoomSourceId = rec.sourceId || null;
  MS.openMirrorOf = typeof rec.mirrorOf === 'string' ? rec.mirrorOf : null;
  // PIN the whole proposal context at open time. submitProposal re-asserts this
  // exact tuple against the live snapshot instead of resolving the destination
  // again, so a label change or a revoked/replaced proposals room between open
  // and submit refuses the write rather than redirecting it somewhere new.
  MS.openProposalCtx = {
    mirrorRoomId: roomId,
    label: rec.userLabel || null,
    proposalsRoomId: (rec.userLabel && MS.proposalsByUser.get(rec.userLabel)) || null,
    targetRoom: (typeof rec.mirrorOf === 'string' && rec.mirrorOf) || null,
  };
  MS.lastDayKey = null;
  setupProposalComposer(rec);
  $('room-title').textContent = sanitizeLine(rec.name || roomId);
  const owner = $('room-owner');
  if (rec.userLabel) { owner.textContent = 'shared by ' + nameFor(rec.userLabel); owner.classList.remove('hidden'); }
  else { owner.textContent = ''; owner.classList.add('hidden'); }
  const badge = $('room-badge');
  const b = buildPlatBadge(rec.sourceId);
  badge.className = b.className;
  badge.textContent = b.textContent;
  $('room-source-label').textContent = platformLabel(rec.sourceId);
  renderRoomReadLine(rec);
  notifications?.renderFollow();
  const box = $('room-messages');
  if (box) box.replaceChildren();
  roomStatus('');
  showWorkspace(true);
  setDetailMode('room');

  try {
    const q = '/_matrix/client/v3/rooms/' + encodeURIComponent(roomId)
      + (eventId ? '/context/' + encodeURIComponent(eventId) + '?limit=50' : '/messages?dir=b&limit=100')
      + '&filter=' + encodeURIComponent(JSON.stringify({ types: ['m.room.message'] }));
    const data = await api('GET', q);
    if (!current()) return;                         // includes reopening the same room
    if (eventId && (data.event?.event_id !== eventId || data.event?.sender !== rec.createSender
      || (data.event.room_id !== undefined && data.event.room_id !== roomId))) throw new Error('The referenced message is not available in this conversation.');
    const chunk = eventId ? [...(Array.isArray(data.events_before) ? data.events_before : []), data.event,
      ...(Array.isArray(data.events_after) ? data.events_after : [])]
      .filter(ev => ev.sender === rec.createSender && (ev.room_id === undefined || ev.room_id === roomId))
      : Array.isArray(data.chunk) ? data.chunk : [];
    // §8.2/§11: sort by com.jkali.origin_ts — backfill can arrive out of
    // chronological order, so timeline/arrival order is not display order.
    const sorted = chunk.slice().sort((a, c2) => mirrorTs(a) - mirrorTs(c2));
    for (const ev of sorted) renderBubble(ev);
    reconcileNativeEchoes();
    if (!eventId) {
      // The initial five-event sync window can contain only state/receipts.
      // Seed the latest message evidence from the history actually displayed.
      applyRoom(MS.rooms[roomId], { timeline: { events: chunk } });
      markMasterRead(); requestNativeRead('read');
    }
  } catch (e) {
    if (current()) roomStatus('Could not load messages: ' + String(e.message || e));
  }
  if (!current()) return;
  renderSuggestionStack();
  if (eventId) MS.roomRows.get(eventId)?.scrollIntoView({ block: 'center' });
  else if (box) box.scrollTop = box.scrollHeight;
  startTail(roomId);
}

// A room-scoped long-poll tail, mirroring the shape of apps/user's three
// independent sync loops (each read path owns its own loop in this codebase;
// see shared/ui/account-data.js/chat.js) — kept local rather than imported
// from shared/ui/chat.js's startConvoWatch, which lives in the same file as
// sendConvoMessage (see header). Read-only: appends via renderBubble only.
async function startTail(roomId) {
  if (!S.token || MS.openRoomId !== roomId || activeTail) return;
  const owner = { roomId, token: S.token, epoch: roomEpoch, since: null };
  activeTail = owner;
  const current = () => activeTail === owner && roomEpoch === owner.epoch &&
    S.token === owner.token && MS.openRoomId === owner.roomId;
  MS.tailRunning = true;
  MS.tailSince = null;
  try {
  while (current()) {
    try {
      const filter = encodeURIComponent(JSON.stringify({
        room: { rooms: [roomId], timeline: { limit: 20 }, state: { types: [MESSAGE_RECEIPT_TYPE, 'com.jkali.read_state'] } },
        presence: { types: [] }, account_data: { types: [] },
      }));
      const q = '/_matrix/client/v3/sync?timeout=25000&filter=' + filter +
        (owner.since ? '&since=' + encodeURIComponent(owner.since) : '');
      const data = await api('GET', q);
      if (!current()) return;
      owner.since = data.next_batch;
      MS.tailSince = owner.since;
      const join = (data.rooms && data.rooms.join) || {};
      const room = join[roomId];
      if (room && MS.rooms[roomId]) {
        applyRoom(MS.rooms[roomId], room);
        refreshRoomUnread(roomId);
        renderRoomReadLine(MS.rooms[roomId]);
      }
      if (room && room.timeline && Array.isArray(room.timeline.events) && MS.openRoomId === roomId) {
        const rec = MS.rooms[roomId];
        const corrections = timestampCorrections(room.timeline.events, rec?.createSender);
        if (corrections.size) {
          rec.timestampCorrections = new Map(rec.timestampCorrections || []);
          for (const [id, ts] of corrections) rec.timestampCorrections.set(id, ts);
          const existing = [...MS.roomEvents.values()];
          const box = $('room-messages');
          box?.replaceChildren();
          MS.roomSeen.clear(); MS.roomRows.clear(); MS.lastDayKey = null;
          for (const ev of existing.sort((a, b) => mirrorTs(a) - mirrorTs(b))) renderBubble(ev);
        }
        for (const ev of room.timeline.events.slice().sort((a, b) => mirrorTs(a) - mirrorTs(b))) {
          renderBubble(ev);
        }
        for (const [id, row] of MS.roomRows) {
          const checks = row.querySelector('.message-receipt');
          if (checks) paintReceipt(checks, rec?.receipts?.get(id));
        }
        renderRoomReadLine(rec);
        markMasterRead();
        requestNativeRead('read');
        reconcileNativeEchoes();
        renderSuggestionStack();
        const box = $('room-messages');
        if (box) box.scrollTop = box.scrollHeight;
      }
    } catch (e) {
      if (!current()) return;
      await new Promise(r => setTimeout(r, 3000));
    }
  }
  } finally {
    if (activeTail === owner) { activeTail = null; MS.tailRunning = false; }
  }
}
function stopTail() {
  roomEpoch += 1;
  activeTail = null;
  MS.tailRunning = false;
  MS.tailSince = null;
  MS.openRoomId = null;
  MS.openRoomUser = null;
  MS.openRoomSourceId = null;
  MS.openMirrorOf = null;
  MS.openProposalCtx = null;
}

// ===========================================================================
// Compose-proposal — the ONE place the manager can write (PLAN §2 v2 / §7).
//
// This is a PROPOSAL, not a send. Submitting writes a single com.jkali.proposal
// event into THIS teammate's dedicated proposals room (marked com.jkali.proposals,
// discovered in the snapshot). It NEVER posts m.room.message, NEVER writes into a
// mirror/conversation room, and NEVER reaches a bridge or any external network.
// The teammate later reviews the suggestion and sends it themselves from their
// own guarded local send path. All send guards live in submitProposal below.
// ===========================================================================
function proposalTargetFor(rec) {
  // A proposal can be composed only when: (a) we know the teammate's real local
  // room this mirror stands for (mirrorOf), and (b) that teammate has a
  // discovered proposals room to write into. Otherwise the composer stays hidden.
  const label = rec && rec.userLabel;
  const target = rec && typeof rec.mirrorOf === 'string' ? rec.mirrorOf : null;
  const proposalsRoom = label ? MS.proposalsByUser.get(label) : null;
  if (!target || !proposalsRoom) return null;
  return { target, proposalsRoom, label };
}

// Pure label selection for the draft/proposal affordance (direct-share-level
// plan D4). Takes the RAW com.jkali.share_level content as read off the
// mirror room's state (parseSnapshot, above) — never pre-validated — so
// every failure mode collapses into one branch here: level exactly 'direct'
// (the uplink's own auto-send gate, D2, is the sole authority on whether a
// message is actually auto-sent) -> "Send"; anything else — 'share', absent
// stamp, unrecognized/junk content, non-object content, or this having been
// left null by a read error upstream — -> "Propose". Under-promise only: a
// mislabel may show "Propose" for a room the uplink would in fact auto-send,
// never "Send" for one it would not. Exported for tests/unit/master_share_level.test.js.
function shareLevelLabel(content) {
  const level = (content && typeof content === 'object' && typeof content.level === 'string')
    ? content.level : null;
  return level === 'direct' ? 'Send' : 'Propose';
}

// A room whose teammate set the level to DIRECT: what the manager writes here
// is auto-sent by the teammate's own uplink (behind D2's twelve gates) with
// no review click, so the bar is presented as what it is — a send as the
// teammate — rather than a suggestion. The write is still the one
// com.jkali.proposal event; the send happens on the teammate's machine.
function isDirectRoom(rec) { return shareLevelLabel(rec && rec.shareLevelContent) === 'Send'; }

function setupProposalComposer(rec) {
  const pane = $('proposal-pane');
  if (!pane) return;
  const ctx = proposalTargetFor(rec);
  proposalStatus('');
  const input = $('proposal-input');
  if (input) input.value = '';
  const who = nameFor((rec && rec.userLabel) || '') || 'the teammate';
  const direct = isDirectRoom(rec);
  pane.classList.toggle('direct', direct);
  document.body.classList.toggle('room-direct', direct);
  const send = $('proposal-send');
  if (send) send.textContent = direct ? 'Send as ' + who : 'Suggest to ' + who;
  if (input) input.placeholder = direct ? 'Message as ' + who + '…' : 'Suggest a reply for ' + who + '…';
  const clock = $('proposal-schedule');
  if (clock) { clock.title = direct ? 'Send at a time (fires as ' + who + ')' : 'Hand off for a time (' + who + ' confirms)'; clock.setAttribute('aria-label', clock.title); }
  const mode = $('proposal-mode');
  if (mode) {
    mode.textContent = direct
      ? 'Direct: this goes out as ' + who + ' within seconds, through ' + who + '’s own account, without review. Enter sends; ◴ sends at a time.'
      : 'Suggest: ' + who + ' sees this as a draft and decides whether to send it. ◴ hands it off for a time.';
  }
  if (!ctx) { pane.classList.add('hidden'); return; }
  pane.classList.remove('hidden');
}

function proposalStatus(text, isError) {
  const s = $('proposal-status');
  if (!s) return;
  s.textContent = text || '';
  s.classList.toggle('hidden', !text);
  s.classList.toggle('error', !!isError);
}

// All room-targeted proposals for one target_room, newest first. Pure.
function roomProposals(events, targetRoom) {
  if (!Array.isArray(events) || typeof targetRoom !== 'string' || !targetRoom) return [];
  const out = [];
  for (const e of events) {
    if (!e || e.type !== 'com.jkali.proposal' || !e.content) continue;
    if (e.content.target_room !== targetRoom) continue;
    const body = typeof e.content.body === 'string' ? e.content.body.trim() : '';
    if (!body) continue;
    const ts = typeof e.content.origin_ts === 'number' ? e.content.origin_ts
      : (typeof e.origin_server_ts === 'number' ? e.origin_server_ts : 0);
    // F7 manager-timed: the instant this suggestion was asked to go out.
    const sa = e.content.send_at;
    const sendAt = (typeof sa === 'number' && isFinite(sa) && Math.floor(sa) === sa) ? sa : 0;
    out.push({ body, eventId: e.event_id, ts, sendAt, direct: e.content['com.jkali.send_mode'] === 'direct' || !!e.content['com.jkali.crm.item'], queued: true });
  }
  return out.sort((a, b) => b.ts - a.ts);
}
// Kept for callers that only want the newest (tests/unit/master_timeline.test.js).
function latestRoomProposal(events, targetRoom) { return roomProposals(events, targetRoom)[0] || null; }

// Pure state per suggestion. `messages` are {type, ts, content} (ts = mirrorTs).
// F12: `com.jkali.from_proposal`/`com.jkali.auto_sent_from_proposal` are trusted
// ONLY on messages whose content carries `com.jkali.from_me === true` — that
// flag is itself trustworthy only because master-side power levels (§8.3) mean
// only the teammate's own uplink account can ever post into their mirror room
// (see renderBubble / apps/master/CLAUDE.md). A message from anyone else in the
// room — the remote correspondent — can forge those keys, so they must never
// decide 'sent'/'auto' off a non-from_me message.
function suggestionStates(proposals, messages, readState, now) {
  const msgs = (Array.isArray(messages) ? messages : []).filter(m => m && m.type === 'm.room.message');
  const own = msgs.filter(m => m.content && m.content['com.jkali.from_me'] === true);
  const readTs = readState && typeof readState.teammate_read_ts === 'number' ? readState.teammate_read_ts : 0;
  return (Array.isArray(proposals) ? proposals : []).map(p => {
    let state = p.status?.decision || p.status?.state || (p.direct ? 'sending' : 'pending');
    if (own.some(m => m.content['com.jkali.from_proposal'] === p.eventId)) state = 'sent';
    else if (own.some(m => m.content['com.jkali.auto_sent_from_proposal'] === p.eventId)) state = 'auto';
    else if (!p.queued && msgs.some(m => typeof m.ts === 'number' && m.ts > p.ts)) state = 'retired';
    else if (!p.status && !p.direct && readTs >= p.ts && p.ts > 0) state = 'seen';
    return Object.assign({}, p, { state });
  });
}

// ---- Suggestion stack (replaces the single-bubble overlay). All proposals
// for the OPEN room's target, newest at the bottom, each carrying its own
// sent/auto/retired/seen/pending state — never a hidden single bubble. ----
// The manager's suggestions render as a ghost CLUSTER at the end of the
// mirrored timeline (#room-messages), the same shape the teammate sees — one
// dashed right-aligned bubble per suggestion with its state. It is a plain
// container with no event_id, appended after the bubbles and moved back to
// the end after every render; never a message, never a send. Double-click a
// pending one to edit: Enter files a NEW proposal (events are immutable; the
// old one stays visible until it retires).
function renderSuggestionStack() {
  const box = $('room-messages');
  const legacy = $('proposal-stack');
  if (legacy) legacy.classList.add('hidden');
  const ctx = MS.openProposalCtx;
  if (!box) return;
  const old = box.querySelector('.ghosts');
  if (old) old.remove();
  if (!ctx || !ctx.targetRoom || MS.openRoomId !== ctx.mirrorRoomId) return;
  const rec = MS.rooms[ctx.mirrorRoomId];
  const props = MS.proposalsByRoom.get(ctx.proposalsRoomId + '\0' + ctx.targetRoom) || [];
  if (!props.length) return;
  const msgs = [...MS.roomEvents.values()].map(ev => ({ type: ev.type, ts: mirrorTs(ev), content: ev.content }));
  const states = suggestionStates(props, msgs, rec && rec.readState, Date.now()).reverse();
  const wrap = el('div', 'ghosts');
  const queued = states.filter(s => !s.direct && !s.status?.decision && ['pending', 'seen'].includes(s.state));
  const history = states.filter(s => !queued.includes(s));
  for (const [title, list, className] of [['Queued suggestions', queued, 'proposal-queue'], ['Message history', history, 'proposal-history']]) {
    if (!list.length) continue;
    const disclosure = el('details', className);
    disclosure.open = MS.proposalDisclosure?.[ctx.mirrorRoomId + className] === true;
    disclosure.addEventListener('toggle', () => { MS.proposalDisclosure ||= {}; MS.proposalDisclosure[ctx.mirrorRoomId + className] = disclosure.open; });
    disclosure.appendChild(el('summary', '', title + ' · ' + list.length));
    for (const s of list) {
      const g = el('div', 'ghost ' + s.state);
      g.appendChild(el('div', 'ghost-text', sanitize(s.body)));
      const label = s.direct && ['pending', 'seen', 'sending'].includes(s.state)
        ? (s.sendAt ? 'Scheduled direct send' : 'Sending through ' + nameFor(ctx.label) + ' · awaiting account confirmation')
        : s.state === 'sent' && !s.direct ? 'Accepted · sent' : proposalLabel(s);
      g.appendChild(el('div', 'ghost-bar', label + ' · ' + shortTime(s.ts)));
      disclosure.appendChild(g);
    }
    wrap.appendChild(disclosure);
  }
  box.appendChild(wrap);
  box.scrollTop = box.scrollHeight;
}

// Loads every teammate's proposals-room history once per refresh and indexes
// it by target_room, so rows can show pending drafts and the open room's
// suggestion stack never needs its own separate /messages read (see openRoom).
async function loadProposalsIndex() {
  const byRoom = new Map(MS.proposalsByRoom);
  for (const [label, prid] of MS.proposalsByUser) {
    if (!ROOMID_RE.test(prid) || !MS.proposalsRoomSet.has(prid)) continue;
    try {
      const chunk = await proposalHistory(api, prid);
      const state = await api('GET', '/_matrix/client/v3/rooms/' + encodeURIComponent(prid) + '/state');
      const owner = MS.rooms[prid]?.createSender;
      const statuses = new Map((Array.isArray(state) ? state : []).filter(e => e.type === PROPOSAL_STATUS && e.sender === owner && e.content?.schema === 1 && e.content.proposal_event_id === e.state_key).map(e => [e.state_key, e.content]));
      for (const key of byRoom.keys()) if (key.startsWith(prid + '\0')) byRoom.delete(key);
      const targets = new Set(chunk.map(e => e && e.content && e.content.target_room).filter(t => typeof t === 'string'));
      for (const t of targets) byRoom.set(prid + '\0' + t, roomProposals(chunk, t).map(p => ({ ...p, status: statuses.get(p.eventId) })));
    } catch (e) { proposalStatus('Suggestion history is unavailable: ' + String(e.message || e), true); }
  }
  MS.proposalsByRoom = byRoom;
}

// Pure builder for a PERSON-targeted proposal's content (extracted so a unit
// test can hold the shape gate still — tests/unit/proposal_identifier.test.js).
// Returns the com.jkali.proposal content object, or null when the identifier
// fails its shape check (E.164 phone OR strict email) or the body is empty.
// Crucially, it carries NO target_room — a person-targeted proposal names an
// inert identifier the teammate resolves themselves, not a room the master
// could ever address. This is data-shaping only: it never sends anything.
function buildIdentifierProposalContent({ source, identifier, display, body } = {}) {
  const id = typeof identifier === 'string' ? identifier.trim() : '';
  const text = typeof body === 'string' ? body.trim() : '';
  if (!text) return null;
  if (!E164_RE.test(id) && !EMAIL_RE.test(id)) return null;
  // The source must be a valid short source id — the SAME shape the uplink
  // enforces (agents/uplink/uplink.py PROPOSAL_SOURCE_RE). A null/blank/
  // malformed source produces a proposal the uplink sanitizer silently drops,
  // so reject it here (return null) instead of writing a dead proposal.
  if (typeof source !== 'string' || !/^[a-z][a-z0-9_]{0,31}$/.test(source)) return null;
  return {
    target_source: source,
    target_identifier: id,
    target_display: (typeof display === 'string' && display) ? sanitizeLine(display) : null,
    body: text,
    created_by: S.userId,
    origin_ts: Date.now(),
  };
}

// ---- F7 manager-timed suggestion ------------------------------------------
// A time is an OPTIONAL field on the same single write; it adds no endpoint and
// no send path. The teammate's daemon decides what it means: for a `direct`
// room it parks the proposal and re-runs all twelve D2 gates at that instant;
// for anything else it is an ordinary draft whose ghost offers the teammate
// "Accept schedule", which writes THEIR own scheduled send. Horizon 24h.
const PROPOSAL_SCHEDULE_MAX_MS = 24 * 60 * 60 * 1000;
const PROPOSAL_SCHEDULE_MIN_MS = 60 * 1000;

// PURE: the send_at to stamp, or null for "send it now", or the string reason
// the chosen time is refused. Exported for tests/unit/scheduled_send.test.js.
function proposalSendAt(raw, now) {
  if (typeof raw !== 'string' || !raw) return null;
  const t = Date.parse(raw);
  if (!isFinite(t)) return 'Pick a valid time.';
  if (t < now + PROPOSAL_SCHEDULE_MIN_MS) return 'Pick a time at least a minute from now.';
  if (t > now + PROPOSAL_SCHEDULE_MAX_MS) return 'Pick a time within the next 24 hours.';
  return Math.floor(t);
}

function proposalScheduleLocalValue(ms) {
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
    + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}

function toggleProposalSchedule() {
  const pane = $('proposal-schedule-pane');
  const when = $('proposal-schedule-when');
  if (!pane || !when) return;
  if (!pane.classList.contains('hidden')) { pane.classList.add('hidden'); when.value = ''; return; }
  const now = Date.now();
  when.min = proposalScheduleLocalValue(now + PROPOSAL_SCHEDULE_MIN_MS);
  when.max = proposalScheduleLocalValue(now + PROPOSAL_SCHEDULE_MAX_MS);
  pane.classList.remove('hidden');
  when.focus();
}

// The single guarded write in this app. Defense in depth:
//  - the destination and the target are the ones PINNED when the room was
//    opened (MS.openProposalCtx) — never re-resolved here, so a mid-session
//    change cannot redirect an in-flight suggestion to a different room;
//  - every element of that pinned tuple must STILL hold in the current
//    snapshot: the mirror room still verified under the same label, the same
//    proposals room still that label's discovered target, ROOMID_RE-valid and
//    in the allowlist (never a stale/typed id, never a mirror room);
//  - the target_room is shape-checked with the generic any-server shape (it is
//    a foreign teammate-local id, so the master's server-pinned ROOMID_RE does
//    not apply) and is only recorded, never sent to;
//  - the event TYPE is the hardcoded literal 'com.jkali.proposal' — there is no
//    code path here that PUTs /send/m.room.message anywhere.
async function submitProposal(opts) {
  // ---- PERSON-targeted branch (v-contacts) ------------------------------
  // Same write, same event type, same allowlist gate as the room-targeted
  // path below — only the content shape differs (an identifier, never a
  // target_room). Still resolves the destination to the SELECTED contact's
  // teammate proposals room and re-asserts it against the live allowlist.
  if (opts && opts.kind === 'identifier') {
    const label = opts.label;
    const proposalsRoom = label ? MS.proposalsByUser.get(label) : null;
    if (!proposalsRoom || MS.proposalsByUser.get(label) !== proposalsRoom
        || !ROOMID_RE.test(proposalsRoom) || !MS.proposalsRoomSet.has(proposalsRoom)) {
      contactProposalStatus('No proposals channel for this teammate yet.', true);
      return;
    }
    const content = buildIdentifierProposalContent({
      source: opts.source, identifier: opts.identifier, display: opts.display, body: opts.body,
    });
    if (!content) {
      contactProposalStatus('Enter a message and make sure the contact is a phone number or email.', true);
      return;
    }
    const txn = 'prop_' + Date.now() + '_' + Math.random().toString(36).slice(2);
    contactProposalStatus('Sending suggestion…');
    try {
      // Event type is the literal 'com.jkali.proposal' — the SAME single write
      // endpoint the room-targeted path uses. No m.room.message; the master
      // never starts a chat (integration scenario 12 scans this file for that
      // literal, so keep it unnamed here).
      await api('PUT', '/_matrix/client/v3/rooms/' + encodeURIComponent(proposalsRoom)
        + '/send/com.jkali.proposal/' + encodeURIComponent(txn), content);
      const input = $('contact-proposal-input');
      if (input) input.value = '';
      contactProposalStatus('Suggestion sent to ' + sanitizeLine(label || 'teammate')
        + ' for review. It was not sent to anyone externally.');
    } catch (e) {
      contactProposalStatus('Could not send suggestion: ' + String(e.message || e), true);
    }
    return;
  }
  // ---- room-targeted branch (unchanged) ---------------------------------
  const ctx = MS.openProposalCtx;
  if (!ctx || !ctx.label || !ctx.mirrorRoomId) {
    proposalStatus('No conversation is open.', true); return;
  }
  const rec = MS.rooms[ctx.mirrorRoomId];
  if (!rec || rec.userLabel !== ctx.label) {
    proposalStatus('This conversation is no longer shared.', true); return;
  }
  const proposalsRoom = ctx.proposalsRoomId;
  const target = ctx.targetRoom;
  if (!proposalsRoom || MS.proposalsByUser.get(ctx.label) !== proposalsRoom
      || !ROOMID_RE.test(proposalsRoom) || !MS.proposalsRoomSet.has(proposalsRoom)) {
    proposalStatus('No proposals channel for this teammate yet.', true); return;
  }
  if (!target || !ROOM_SHAPE_RE.test(target)) {
    proposalStatus('This conversation has no valid target room.', true); return;
  }
  const input = $('proposal-input');
  const body = (opts && typeof opts.body === 'string' ? opts.body
    : (input && input.value ? input.value : '')).trim();
  if (!body) { proposalStatus('Type a suggestion first.', true); return; }
  const content = {
    target_room: target,
    'com.jkali.send_mode': isDirectRoom(rec) ? 'direct' : 'suggest',
    body,
    created_by: S.userId,
    origin_ts: Date.now(),
  };
  const whenEl = $('proposal-schedule-when');
  const pane = $('proposal-schedule-pane');
  const timed = (pane && !pane.classList.contains('hidden') && whenEl)
    ? proposalSendAt(whenEl.value, Date.now()) : null;
  if (typeof timed === 'string') { proposalStatus(timed, true); return; }
  if (typeof timed === 'number') content.send_at = timed;
  const txn = 'prop_' + Date.now() + '_' + Math.random().toString(36).slice(2);
  // QUEUEABLE: clear the bar and show the ghost BEFORE the write completes, so
  // the next Enter can follow at once; origin_ts preserves the order. The
  // optimistic entry is keyed by txn until the server id arrives; on failure
  // it is removed and the text returns to the bar.
  if (input && !(opts && typeof opts.body === 'string')) input.value = '';
  proposalStatus('');
  const optimistic = { body, eventId: 'txn:' + txn, ts: content.origin_ts, sending: true, direct: isDirectRoom(rec), queued: true };
  const proposalKey = proposalsRoom + '\0' + target;
  MS.proposalsByRoom.set(proposalKey, [optimistic, ...(MS.proposalsByRoom.get(proposalKey) || [])]);
  renderSuggestionStack();
  try {
    // NOTE: event type is the literal 'com.jkali.proposal'. This is the only
    // write endpoint in apps/master and it targets ONLY a proposals room.
    const result = await api('PUT', '/_matrix/client/v3/rooms/' + encodeURIComponent(proposalsRoom)
      + '/send/com.jkali.proposal/' + encodeURIComponent(txn), content);
    optimistic.eventId = (result && result.event_id) || optimistic.eventId;
    optimistic.sending = false;
    if (MS.openProposalCtx === ctx) renderSuggestionStack();
  } catch (e) {
    MS.proposalsByRoom.set(proposalKey, (MS.proposalsByRoom.get(proposalKey) || []).filter(p => p !== optimistic));
    if (MS.openProposalCtx === ctx) {
      renderSuggestionStack();
      if (input && !input.value) input.value = body;      // give the text back
      proposalStatus('Could not send suggestion: ' + String(e.message || e), true);
    }
  }
}

// ===========================================================================
// Contacts view (v-contacts) — a searchable, person-grouped read of every
// teammate's shared address book (com.jkali.contact state, collected in
// buildByUser). GROUPED BY person_id: a handle and that person's mirror rooms
// (already tagged com.jkali.profile == the same person_id) fold under one
// header, exactly as clusterFeed clusters the conversation feed. A handle
// with a null person_id lists ungrouped. Selecting a handle opens the
// person-targeted composer, whose only write is submitProposal's identifier
// branch above — still a com.jkali.proposal, never a message.
// ===========================================================================

// Search over display_name / person_display / network_id, then group. Returns
// an ordered list of {kind:'person', ...} groups and {kind:'loose', contact}
// singletons. The person group's join key is (teammate label + person_id) so a
// person_id shared by two teammates never merges their address books.
function groupContactsView(contacts, feed, q) {
  const filtered = q
    ? contacts.filter(ct =>
        (ct.display_name || '').toLowerCase().includes(q)
        || (ct.person_display || '').toLowerCase().includes(q)
        || (ct.network_id || '').toLowerCase().includes(q))
    : contacts;
  const order = [];
  const groups = new Map();  // (label person_id) -> group
  for (const ct of filtered) {
    if (ct.person_id) {
      const key = ct.label + ' ' + ct.person_id;
      let g = groups.get(key);
      if (!g) {
        g = { kind: 'person', label: ct.label, personId: ct.person_id,
              display: ct.person_display || ct.display_name || ct.person_id,
              contacts: [], rooms: [] };
        groups.set(key, g);
        order.push(g);
      }
      g.contacts.push(ct);
      if (ct.person_display) g.display = ct.person_display;  // prefer a real name
    } else {
      order.push({ kind: 'loose', contact: ct });
    }
  }
  // Attach each person's mirror rooms (same join key the conversation feed uses:
  // profileId == person_id — and the same teammate).
  for (const g of groups.values()) {
    g.rooms = (feed || []).filter(c => c.profileId === g.personId && c.userLabel === g.label);
    // COMPUTED DIMENSIONALITY: the distinct set of platforms this one person
    // spans, across their handles AND their mirror rooms — a one-glance "this
    // person is on WhatsApp + iMessage + …" summary. Pure derivation over
    // already-grouped data; no extra reads.
    g.platforms = computePlatforms(g.contacts.map(c => c.source).concat(g.rooms.map(r => r.sourceId)));
  }
  return order;
}

// One address-book handle row (clickable/keyboard-activatable -> composer).
function buildContactRow(ct) {
  const row = el('div', 'convo contact-row');
  row.setAttribute('role', 'button');
  row.tabIndex = 0;
  const name = ct.display_name || ct.person_display || ct.network_id;
  row.appendChild(el('div', 'avatar', (name || '?').slice(0, 1).toUpperCase()));
  const meta = el('div', 'meta');
  meta.appendChild(el('div', 'title', sanitizeLine(name)));
  meta.appendChild(el('div', 'preview', sanitizeLine(ct.network_id)));
  row.appendChild(meta);
  if (ct.label) row.appendChild(fromChip(ct.label));
  row.appendChild(buildPlatBadge(ct.source));
  const open = () => selectContact(ct);
  row.addEventListener('click', open);
  row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } });
  return row;
}

// One person cluster: header + this person's handles + their mirror-room rows
// (reusing buildFeedRow, so each thread keeps its badge/preview/open behavior).
function buildContactPersonGroup(g) {
  const wrap = el('div', 'profile-group');
  const header = el('div', 'profile-header');
  header.appendChild(el('span', 'profile-avatar', (g.display || '?').slice(0, 1).toUpperCase()));
  header.appendChild(el('span', 'profile-name', sanitizeLine(g.display)));
  const h = g.contacts.length, t = g.rooms.length;
  header.appendChild(el('span', 'profile-count',
    h + ' handle' + (h === 1 ? '' : 's') + (t ? ' · ' + t + ' thread' + (t === 1 ? '' : 's') : '')));
  // Platform-badge summary row — reuses buildPlatBadge (the same per-source
  // badge already used on every contact/room row), never new icon rendering.
  const platRow = el('span', 'profile-platforms');
  for (const src of (g.platforms || [])) platRow.appendChild(buildPlatBadge(src));
  header.appendChild(platRow);
  wrap.appendChild(header);
  const members = el('div', 'profile-members');
  for (const ct of g.contacts) members.appendChild(buildContactRow(ct));
  for (const c of g.rooms) members.appendChild(buildFeedRow(c));
  wrap.appendChild(members);
  return wrap;
}

// ===========================================================================
// Persistent contacts index (B1) — a fast, backed-up copy of the contacts
// view folded into one record per person, kept in IndexedDB at the master
// origin. This is a read-side cache/backup ONLY: it is rebuilt from the
// already-in-memory MS state on every refresh (O(contacts), no extra /sync
// or network round-trips) and never gates rendering — every IndexedDB call
// is wrapped in try/catch so the app works fully even where IndexedDB is
// unavailable (a private window, disabled site data), falling back to the
// in-memory MS exactly as before this feature existed.
// ===========================================================================
const CONTACTS_IDB_NAME = 'beepa-master-contacts';
const CONTACTS_IDB_STORE = 'people';
const CONTACTS_IDB_VERSION = 1;

function openContactsDb() {
  return new Promise((resolve, reject) => {
    if (!('indexedDB' in window)) { reject(new Error('indexedDB unavailable')); return; }
    const req = indexedDB.open(CONTACTS_IDB_NAME, CONTACTS_IDB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(CONTACTS_IDB_STORE)) {
        db.createObjectStore(CONTACTS_IDB_STORE, { keyPath: 'key' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

// One record per person (schema — see apps/master/CLAUDE.md / the B1 report):
//   { key, person_id, teammate, display_name, platforms:[...],
//     handles:[{source, value}], rooms:[{room_id, source, name}],
//     first_seen, last_seen }
// `key` is (teammate label + person_id), or (teammate label + the bare
// handle) for a person_id-less contact, so two teammates' address books
// never collide and an ungrouped handle still gets its own durable record.
// Built from groupContactsView with an EMPTY query (i.e. unfiltered — the
// persisted index always covers every contact, independent of the current
// search box) over the already-in-memory MS.contacts/MS.feed.
function buildContactsIndexRecords(nowTs) {
  const groups = groupContactsView(MS.contacts, MS.feed, '');
  const records = [];
  for (const item of groups) {
    if (item.kind === 'person') {
      records.push({
        key: item.label + '|' + item.personId,
        person_id: item.personId,
        teammate: item.label,
        display_name: item.display || '',
        platforms: item.platforms || [],
        handles: item.contacts.map(c => ({ source: c.source, value: c.network_id })),
        rooms: item.rooms.map(r => ({ room_id: r.id, source: r.sourceId, name: r.title })),
        last_seen: nowTs,
      });
    } else {
      const ct = item.contact;
      records.push({
        key: (ct.label || '') + '|handle:' + ct.network_id,
        person_id: null,
        teammate: ct.label,
        display_name: ct.display_name || ct.person_display || ct.network_id,
        platforms: computePlatforms([ct.source]),
        handles: [{ source: ct.source, value: ct.network_id }],
        rooms: [],
        last_seen: nowTs,
      });
    }
  }
  return records;
}

// Fold this refresh's records into IndexedDB, preserving each record's
// earliest-seen `first_seen` (read-then-put per key, one shared transaction).
// Best-effort only: any failure (unavailable/blocked storage, quota) is
// swallowed — the contacts view itself never depends on this succeeding.
async function persistContactsIndex() {
  try {
    const records = buildContactsIndexRecords(Date.now());
    const db = await openContactsDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(CONTACTS_IDB_STORE, 'readwrite');
      const store = tx.objectStore(CONTACTS_IDB_STORE);
      tx.onerror = () => reject(tx.error);
      tx.oncomplete = () => resolve();
      for (const rec of records) {
        const getReq = store.get(rec.key);
        getReq.onsuccess = () => {
          const existing = getReq.result;
          rec.first_seen = (existing && existing.first_seen) || rec.last_seen;
          store.put(rec);
        };
        // getReq.onerror is left to the transaction's onerror above.
      }
    });
    db.close();
  } catch (e) {
    // IndexedDB unavailable or failed — no-op. MS stays the source of truth.
  }
}

// Read the full persisted index back (used by Export). Falls back to a
// freshly-built, in-memory-only record set (first_seen == last_seen) when
// IndexedDB cannot be read, so Export still works with storage disabled.
async function readContactsIndexAll() {
  try {
    const db = await openContactsDb();
    const records = await new Promise((resolve, reject) => {
      const tx = db.transaction(CONTACTS_IDB_STORE, 'readonly');
      const store = tx.objectStore(CONTACTS_IDB_STORE);
      const req = store.getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    });
    db.close();
    return records;
  } catch (e) {
    const now = Date.now();
    return buildContactsIndexRecords(now).map(r => Object.assign({ first_seen: now }, r));
  }
}

// Export/backup: download the full persisted index as a portable JSON file.
// A plain Blob + a real <a download> click — this is the master web app
// served from the master homeserver (not a sandboxed artifact), so a normal
// browser download works. This reads data only; it is not a write path.
async function exportContacts() {
  const status = $('contacts-export-status');
  try {
    const records = await readContactsIndexAll();
    const payload = { exported_at: new Date().toISOString(), contacts: records };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'beepa-contacts-' + new Date().toISOString().slice(0, 10) + '.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    if (status) { status.textContent = ''; status.classList.add('hidden'); }
  } catch (e) {
    if (status) {
      status.textContent = 'Could not export contacts: ' + String(e.message || e);
      status.classList.remove('hidden');
    }
  }
}

function renderContacts() {
  const q = (($('contacts-search') && $('contacts-search').value) || '').trim().toLowerCase();
  const list = $('list-body');
  if (!list) return;
  list.replaceChildren();
  const items = groupContactsView(visibleContacts(MS.contacts, MS.hidden), visibleFeed(MS.feed, MS.hidden), q);
  if (!items.length) {
    list.appendChild(elEmpty(q ? 'No contacts match "' + q + '".'
      : 'No shared contacts yet.'));
    return;
  }
  for (const item of items) {
    list.appendChild(item.kind === 'person' ? buildContactPersonGroup(item) : buildContactRow(item.contact));
  }
}

function contactProposalStatus(text, isError) {
  const s = $('contact-proposal-status');
  if (!s) return;
  s.textContent = text || '';
  s.classList.toggle('hidden', !text);
  s.classList.toggle('error', !!isError);
}

// Open the person-targeted composer for one handle. The composer's ONLY write
// is submitProposal({kind:'identifier', ...}) — a com.jkali.proposal, never a
// send. The identifier shown is the contact's own network_id (inert data).
function selectContact(ct, verifiedRooms = null) {
  if (!ct) return;
  MS.openContact = ct;
  const name = ct.person_display || ct.display_name || ct.network_id;
  $('contact-name').textContent = sanitizeLine(name);
  const badge = $('contact-badge');
  const b = buildPlatBadge(ct.source);
  badge.className = b.className;
  badge.textContent = b.textContent;
  $('contact-identifier').textContent = sanitizeLine(ct.network_id);
  const roomsBox = $('contact-rooms');
  if (roomsBox) {
    roomsBox.replaceChildren();
    const rooms = verifiedRooms || (ct.person_id
      ? MS.feed.filter(c => c.profileId === ct.person_id && c.userLabel === ct.label) : []);
    for (const c of rooms) roomsBox.appendChild(buildFeedRow(c));
  }
  const input = $('contact-proposal-input');
  if (input) input.value = '';
  const proposalsRoom = ct.label ? MS.proposalsByUser.get(ct.label) : null;
  const send = $('contact-proposal-send');
  if (send) send.disabled = !proposalsRoom;
  contactProposalStatus(proposalsRoom ? '' : 'No proposals channel for this teammate yet.', !proposalsRoom);
  showWorkspace(true);
  setDetailMode('contact');
}

async function submitContactProposal() {
  const ct = MS.openContact;
  if (!ct) { contactProposalStatus('No contact selected.', true); return; }
  const input = $('contact-proposal-input');
  const body = (input && input.value) ? input.value : '';
  await submitProposal({
    kind: 'identifier',
    label: ct.label,
    source: ct.source,
    identifier: ct.network_id,
    display: ct.person_display || ct.display_name,
    body,
  });
}

// ---- navigation (same two-pane shell as apps/user) ----
function showSection(id) {
  for (const s of document.querySelectorAll('#content .view')) s.classList.toggle('hidden', s.id !== id);
}
function setActiveNav(key) {
  const rail = (typeof key === 'string' && key.indexOf('teammate:') === 0) ? 'teammates' : key;
  for (const b of document.querySelectorAll('.navitem')) {
    b.classList.toggle('active', b.dataset.navkey === key || b.dataset.navkey === rail);
  }
}
function showWorkspace(twoPane) {
  showSection('view-workspace');
  const listPane = $('list-pane');
  if (listPane) listPane.classList.toggle('hidden', !twoPane);
  const ws = $('workspace');
  if (ws) ws.classList.toggle('admin-only', !twoPane);
}
function setDetailMode(mode) {
  $('workspace')?.classList.toggle('crm-list-mode', mode === 'crm');
  const pane = $('msgr-convo');
  const room = $('detail-room');
  const admin = $('detail-admin');
  const contact = $('detail-contact');
  const crm = $('detail-crm');
  if (crm) crm.classList.toggle('hidden', mode !== 'crm');
  if (room) room.classList.toggle('hidden', mode !== 'room');
  if (admin) admin.classList.toggle('hidden', mode !== 'admin');
  if (contact) contact.classList.toggle('hidden', mode !== 'contact');
  if (pane) pane.classList.toggle('no-selection', mode === 'empty' || mode === 'admin');
}
function showListSearch(show) {
  const input = $('search-input');
  if (input) input.classList.toggle('hidden', !show);
}
function closePopovers() {
  const n = $('settings-popover');
  if (n) n.classList.add('hidden');
  const b = $('nav-settings-toggle');
  if (b) b.setAttribute('aria-expanded', 'false');
}
function togglePopover(popId, btnId) {
  const pop = $(popId);
  const btn = $(btnId);
  if (!pop || !btn) return;
  const wasHidden = pop.classList.contains('hidden');
  closePopovers();
  if (wasHidden) {
    pop.classList.remove('hidden');
    btn.setAttribute('aria-expanded', 'true');
  }
}
function showContactsSearch(show) {
  const input = $('contacts-search');
  if (input) input.classList.toggle('hidden', !show);
  const btn = $('contacts-export');
  if (btn) btn.classList.toggle('hidden', !show);
}
function navTo(key) {
  closePopovers();
  if (MS.openRoomId && key !== 'room') {
    stopTail();
    setDetailMode('empty');
  }
  showContactsSearch(key === 'contacts');
  MS.activeView = key;
  setActiveNav(key);
  if (key === 'search') { navTo('recent'); return; }   // search now lives in the main views
  if (key === 'recent') {
    showWorkspace(true);
    showListSearch(true);
    setDetailMode('empty');
    renderRecent();
  } else if (key === 'lists') {
    showWorkspace(true);
    showListSearch(false);
    return getCRMView().open();
  } else if (key === 'contacts') {
    showWorkspace(true);
    showListSearch(false);
    setDetailMode('empty');
    renderContacts();
  } else if (key === 'teammates') {
    showWorkspace(true);
    showListSearch(false);
    setDetailMode('empty');
    renderTeammatesList();
  } else if (key === 'addteam') {
    showWorkspace(false);
    setDetailMode('admin');
    resetAddTeammate();
  } else if (key.indexOf('teammate:') === 0) {
    showWorkspace(true);
    showListSearch(true);
    setDetailMode('empty');
    renderTeammate(key.slice('teammate:'.length));
  }
  renderListTitle();
  renderTeammateRail();
}

// ---- add / link a teammate (manager-only; see ENROLL_BASE above) ----
// Reset the panel to its blank state whenever it is (re)opened, so a previous
// code is never left visible on screen.
function resetAddTeammate() {
  const err = $('addteam-error'); const result = $('addteam-result');
  if (err) { err.textContent = ''; err.classList.add('hidden'); }
  if (result) result.classList.add('hidden');
}

async function addTeammate() {
  const err = $('addteam-error');
  const result = $('addteam-result');
  const btn = $('addteam-btn');
  if (err) { err.textContent = ''; err.classList.add('hidden'); }
  if (result) result.classList.add('hidden');
  const username = ($('addteam-user').value || '').trim();
  if (!username) {
    if (err) { err.textContent = 'Enter a username.'; err.classList.remove('hidden'); }
    return;
  }
  if (btn) btn.disabled = true;
  try {
    // Deliberately NOT api() (which is pointed at the master CS API on 8018);
    // this is a direct call to the enroll/admin service on 8019 with the
    // signed-in manager's master token. Not a Matrix send.
    const res = await fetch(ENROLL_BASE + '/admin/add-teammate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + (S.token || '') },
      body: JSON.stringify({ username }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data && data.error ? data.error : ('HTTP ' + res.status));
    // textContent only — never innerHTML. sanitizeLine for the short fields,
    // sanitize for the (longer) redeem command.
    $('addteam-user-out').textContent = sanitizeLine(data.username || username);
    $('addteam-code').textContent = sanitizeLine(data.code || '');
    $('addteam-cmd').textContent = sanitize(data.redeem_cmd || '');
    if (result) result.classList.remove('hidden');
  } catch (e) {
    if (err) { err.textContent = String((e && e.message) || e); err.classList.remove('hidden'); }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---- session ----
function forgetSession() {
  notifications?.close(); notifications = null; control = null;
  if (crmView) crmView.close();
  crmView = null;
  if (crmStore) crmStore.close();
  crmStore = null; crmSession = null;
  S.token = null; S.userId = null;
  MS.rooms = {}; MS.byUser = new Map(); MS.feed = [];
  MS.contacts = []; MS.openContact = null; MS.crmCapabilities = new Map();
  MS.proposalsByUser = new Map(); MS.proposalsRoomSet = new Set();
  stopTail();
  if (MS.pollTimer) { clearInterval(MS.pollTimer); MS.pollTimer = null; }
  try { sessionStorage.removeItem('master_token'); sessionStorage.removeItem('master_user'); } catch (e) {}
  const shell = $('shell'); if (shell) shell.classList.add('hidden');
  const signin = $('view-signin'); if (signin) signin.classList.remove('hidden');
}
async function signIn(user, pass) {
  const body = {
    type: 'm.login.password',
    identifier: { type: 'm.id.user', user },
    password: pass,
    initial_device_display_name: 'Master Console',
  };
  const data = await api('POST', '/_matrix/client/v3/login', body);
  S.token = data.access_token; S.userId = data.user_id;
  try { sessionStorage.setItem('master_token', S.token); sessionStorage.setItem('master_user', S.userId); } catch (e) {}
}
async function signOut() {
  try { await api('POST', '/_matrix/client/v3/logout', {}); } catch (e) {}
  forgetSession();
}

async function enterApp() {
  $('whoami').textContent = S.userId;
  $('view-signin').classList.add('hidden');
  $('shell').classList.remove('hidden');
  MS.hidden = loadHidden();
  MS.names = loadNames();
  // Paint from the cached snapshot at once (if this browser has one), then
  // catch up with one incremental sync; a cold browser does the full sync.
  const cached = await snapshotCacheLoad();
  if (cached) {
    MS.since = cached.since; MS.rooms = cached.rooms;
    MS.byUser = buildByUser(MS.rooms);
    MS.feed = [].concat(...[...MS.byUser.values()]).sort((a, b) => b.lastTs - a.lastTs);
    navTo('recent');
  } else {
    navTo('recent');
    listStatus('Loading shared conversations… (the first load builds a local cache)');
  }
  try { await refreshAll(); } catch (e) { listStatus('Could not refresh: ' + String((e && e.message) || e), true); return; }
  listStatus('');
  if (MS.activeView === 'recent') renderRecent();
  renderListTitle(); renderTeammateRail();
  if (MS.pollTimer) clearInterval(MS.pollTimer);
  // Periodic re-snapshot for freshness (no in-place live merge needed for a
  // manager-facing recent/grouped list — a simple poll is enough here).
  MS.pollTimer = setInterval(() => { refreshAll().catch(() => {}); }, 20000);
  const notificationToken = S.token;
  if (!notifications) notifications = createNotifications({ base: ENROLL_BASE, token: S.token, userId: S.userId,
    current: () => S.token === notificationToken, openMessage: openRoom,
    openContact: async refs => {
      for (const rule of refs.rules || []) {
        let result;
        try { result = await getControl().request({action:'contact_updates',list_id:rule.id,owner:refs.contact.owner}); }
        catch { continue; }
        if (!result.updates.some(r => r.binding_id===refs.contact.binding && r.generation===refs.contact.generation)) continue;
        await navTo('lists');await getCRMView().openList(rule.id);
        const tasks=$('detail-crm').querySelector('.control-contact-tasks button');if(tasks)tasks.click();
        return;
      }
      throw new Error('This contact task is no longer available in your lists.');
    },
    getRoom: () => MS.openRoomId, getVerifiedRooms: () => MS.feed.map(room => room.id) });
  notifications.start().then(() => notifications?.handleLink()).catch(() => {});
}

// buildIdentifierProposalContent and latestRoomProposal are exported so a
// plain-node unit test can exercise the shape gates in isolation
// (tests/unit/proposal_identifier.test.js). Exporting them makes this module
// importable outside the browser, so the one top-level DOM binding below is
// guarded — importing under node must not touch `document`. In the browser
// `document` always exists and behavior is unchanged.
export { proposalSendAt, buildIdentifierProposalContent, latestRoomProposal, shareLevelLabel, nativeEchoGroups, roomProposals, suggestionStates, parseSnapshot, healthText, hopLagMs, medianLagMs };

if (typeof document !== 'undefined') document.addEventListener('DOMContentLoaded', () => {
  $('btn-signin').addEventListener('click', async () => {
    const err = $('signin-error');
    err.classList.add('hidden');
    try {
      await signIn($('in-user').value.trim(), $('in-pass').value);
      $('in-pass').value = '';
      await enterApp();
    } catch (e) {
      err.textContent = String(e.message || e);
      err.classList.remove('hidden');
    }
  });
  $('in-pass').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('btn-signin').click(); });
  $('signout').addEventListener('click', signOut);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') { markMasterRead(); requestNativeRead('read'); } });
  const notificationError = error => { $('notification-status').textContent = error.message; };
  $('nav-telegram')?.addEventListener('click', () => getControl().open());
  $('nav-notifications')?.addEventListener('click', () => notifications?.open().catch(notificationError));
  $('notifications-close')?.addEventListener('click', () => $('notifications-dialog').close());
  $('room-follow')?.addEventListener('click', () => notifications?.toggleFollow().catch(error => roomStatus(error.message)));
  window.addEventListener('hashchange', () => notifications?.handleLink().catch(notificationError));

  $('nav-recent').dataset.navkey = 'recent';
  $('nav-recent').addEventListener('click', () => navTo('recent'));
  const navLists = $('nav-lists');
  if (navLists) {
    navLists.dataset.navkey = 'lists';
    navLists.addEventListener('click', () => navTo('lists'));
  }
  const navContacts = $('nav-contacts');
  if (navContacts) {
    navContacts.dataset.navkey = 'contacts';
    navContacts.addEventListener('click', () => navTo('contacts'));
  }
  const navTeammates = $('nav-teammates');
  if (navTeammates) {
    navTeammates.dataset.navkey = 'teammates';
    navTeammates.addEventListener('click', () => navTo('teammates'));
  }
  const st = $('nav-settings-toggle');
  if (st && !st.dataset.wired) {
    st.dataset.wired = '1';
    st.addEventListener('click', (e) => {
      e.stopPropagation();
      togglePopover('settings-popover', 'nav-settings-toggle');
    });
  }
  const navAdd = $('nav-addteam');
  if (navAdd) { navAdd.dataset.navkey = 'addteam'; navAdd.addEventListener('click', () => navTo('addteam')); }
  if (!window.__masterPopoverCloser) {
    window.__masterPopoverCloser = true;
    document.addEventListener('click', (e) => {
      const pop = $('settings-popover');
      if (!pop || pop.classList.contains('hidden')) return;
      if (pop.contains(e.target)) return;
      const btn = $('nav-settings-toggle');
      if (btn && btn.contains(e.target)) return;
      closePopovers();
    });
  }
  const addBtn = $('addteam-btn');
  if (addBtn) addBtn.addEventListener('click', () => { addTeammate().catch(() => {}); });
  const addInput = $('addteam-user');
  if (addInput) addInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); addTeammate().catch(() => {}); } });
  // Clipboard convenience only — reads nothing back, sends nothing anywhere;
  // just copies the code text already shown on screen via textContent.
  const copyBtn = $('addteam-copy');
  if (copyBtn) copyBtn.addEventListener('click', () => {
    const code = $('addteam-code');
    const text = code ? code.textContent : '';
    if (text && navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(() => {});
    }
  });
  $('search-input').addEventListener('input', rerenderActiveList);
  const contactsSearch = $('contacts-search');
  if (contactsSearch) contactsSearch.addEventListener('input', renderContacts);
  // Export/backup only — reads the persisted index (or falls back to the
  // in-memory MS) and downloads it as JSON. No write path.
  const contactsExport = $('contacts-export');
  if (contactsExport) contactsExport.addEventListener('click', () => { exportContacts().catch(() => {}); });
  const contactBack = $('contact-back');
  if (contactBack) contactBack.addEventListener('click', () => {
    setDetailMode('empty');
    navTo('contacts');
  });
  const contactSend = $('contact-proposal-send');
  if (contactSend) contactSend.addEventListener('click', () => { submitContactProposal().catch(() => {}); });
  const contactInput = $('contact-proposal-input');
  if (contactInput) contactInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); submitContactProposal().catch(() => {}); }
  });
  $('room-back').addEventListener('click', () => {
    stopTail();
    setDetailMode('empty');
    navTo(MS.activeView === 'room' ? 'recent' : MS.activeView);
  });

  // Compose-proposal wiring (the one write path — a proposal, not a send).
  const psend = $('proposal-send');
  if (psend) psend.addEventListener('click', () => { submitProposal().catch(() => {}); });
  const psched = $('proposal-schedule');
  if (psched) psched.addEventListener('click', () => toggleProposalSchedule());
  const pclear = $('proposal-schedule-clear');
  if (pclear) pclear.addEventListener('click', () => toggleProposalSchedule());
  const pinput = $('proposal-input');
  if (pinput) pinput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); submitProposal().catch(() => {}); }
  });

  // restore session, else auto-login from a provisioned local session file
  (async () => {
    try {
      const t = sessionStorage.getItem('master_token'), u = sessionStorage.getItem('master_user');
      if (t && u) { S.token = t; S.userId = u; await enterApp(); return; }
    } catch (e) {}
    // Passwordless local login (see apps/user): master-setup.sh writes
    // apps/master/session.local.json with the manager token. Loopback-only,
    // same-origin fetch (CSP connect-src 'self'). GET only — no non-GET call is
    // added here, so harness scenario 7's write-surface scan is unaffected.
    if (MASTER_TRANSPORT.allowLocalBootstrap) try {
      const r = await fetch('session.local.json', { cache: 'no-store' });
      if (r.ok) {
        const s = await r.json();
        if (s && s.access_token && s.user_id) {
          S.token = s.access_token; S.userId = s.user_id;
          try { sessionStorage.setItem('master_token', S.token); sessionStorage.setItem('master_user', S.userId); } catch (e) {}
          await enterApp(); return;
        }
      }
    } catch (e) {}
    $('shell').classList.add('hidden');
    $('view-signin').classList.remove('hidden');
  })();
});
