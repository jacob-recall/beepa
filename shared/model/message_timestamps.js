// Pure display metadata. Never use for send/replay authorization.
export const CORRECTION_TYPE = 'com.beepa.timestamp_correction';
export const validTimestamp = value => typeof value === 'number' &&
  Number.isSafeInteger(value) && value > 0 && value <= 8640000000000000;

export function timestampCorrections(events, sender) {
  const result = new Map();
  if (!sender) return result;
  for (const ev of events || []) {
    const c = ev && ev.content;
    if (ev && ev.type === CORRECTION_TYPE && ev.sender === sender &&
        typeof ev.state_key === 'string' && ev.state_key.startsWith('$') &&
        c && c.version === 1 && c.source === 'imessage' && validTimestamp(c.origin_ts)) {
      result.set(ev.state_key, c.origin_ts);
    }
  }
  return result;
}

export function messageTimestamp(ev, corrections) {
  const corrected = corrections && corrections.get(ev && ev.event_id);
  if (validTimestamp(corrected)) return corrected;
  const original = ev && ev.content && ev.content['com.jkali.origin_ts'];
  if (validTimestamp(original)) return original;
  return ev && typeof ev.origin_server_ts === 'number' ? ev.origin_server_ts : 0;
}

// Older sources report totals only. Discard partial or inconsistent splits.
export function queueDetail(health) {
  if (!health) return null;
  const { pending_events, live_pending, history_pending, relations_pending,
    receipts_pending, receipts_waiting_mapping } = health;
  const counts = [pending_events, live_pending, history_pending, relations_pending,
    receipts_pending, receipts_waiting_mapping];
  if (!counts.every(v => Number.isSafeInteger(v) && v >= 0) ||
      live_pending + history_pending + relations_pending !== pending_events ||
      receipts_waiting_mapping > receipts_pending) return null;
  return { live: live_pending, archive: history_pending, relations: relations_pending,
    receipts_ready: receipts_pending - receipts_waiting_mapping, receipts_waiting: receipts_waiting_mapping };
}

export function queueBreakdown(health) {
  const q = queueDetail(health);
  if (!q) return null;
  return [[q.live, 'live updates'], [q.archive, 'history updates'],
    [q.relations, 'deferred edits/redactions'], [q.receipts_ready, 'receipt updates queued'],
    [q.receipts_waiting, 'receipts awaiting a mirrored message']]
    .filter(([count]) => count > 0).map(([count,label]) => count + ' ' + label);
}
