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
