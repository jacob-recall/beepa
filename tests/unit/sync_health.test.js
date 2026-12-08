import assert from 'node:assert/strict';
import { syncHealthText } from '../../apps/user/sync-health.js';
assert.match(syncHealthText(null), /Waiting/);
const now = 1700000000000;
assert.match(syncHealthText({ updated_at: now / 1000 - 300 }, now), /stale/);
const queued = syncHealthText({ updated_at: now / 1000, pending_events: 3, media_retry: 2, history_incomplete: true, delivery_incomplete: true, token: 'never-display-me' }, now);
assert.match(queued, /3 messages queued/);
assert.match(queued, /2 attachments retrying/);
assert.match(queued, /History catch-up is incomplete/);
assert.doesNotMatch(queued, /never-display-me|caught up/i);
console.log('sync_health: missing, stale, queued and private-field rendering passed');

const split = {updated_at: now/1000, pending_events:13, live_pending:2, history_pending:10,
  relations_pending:1, receipts_pending:550, receipts_waiting_mapping:548};
assert.match(syncHealthText(split,now), /2 live updates; 10 history updates; 1 deferred edits\/redactions; 2 receipt updates queued; 548 receipts awaiting a mirrored message/);
assert.match(syncHealthText({...split,live_pending:1},now), /13 messages queued/);
