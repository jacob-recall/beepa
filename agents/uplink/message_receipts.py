"""Exact target receipt evidence. No message bodies, tokens or receipt-time inference."""
import time
import urllib.error
import urllib.parse

TYPE = 'com.jkali.message_receipt'
STATUS_TYPE = 'com.beeper.message_send_status'
NATIVE_TYPE = 'com.jkali.imessage_receipt'


def parse_receipts(room, self_ids, bots, source_bot):
    out = {}
    def add(event_id, **value):
        if not isinstance(event_id, str) or not event_id.startswith('$') or len(event_id) > 256:
            return
        row = out.setdefault(event_id, {})
        for key, flag in value.items():
            row[key] = row.get(key, False) or flag
    if not isinstance(room, dict):
        return out
    for ev in (room.get('ephemeral') or {}).get('events', []):
        if not isinstance(ev, dict) or ev.get('type') != 'm.receipt' or not isinstance(ev.get('content'), dict):
            continue
        for target, per_event in ev['content'].items():
            reads = per_event.get('m.read') if isinstance(per_event, dict) else None
            if not isinstance(reads, dict):
                continue
            for user, info in reads.items():
                if user in bots or not isinstance(info, dict):
                    continue
                ts = info.get('ts')
                if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not 0 <= ts < float('inf'):
                    continue
                if info.get('thread_id') not in (None, 'main'):
                    continue
                add(target, **({'teammate_read': True} if user in self_ids else {'read': True, 'delivered': True}))
    events = (room.get('state') or {}).get('events', []) + (room.get('timeline') or {}).get('events', [])
    for ev in events:
        if not isinstance(ev, dict) or ev.get('type') not in (STATUS_TYPE, NATIVE_TYPE) or not source_bot or ev.get('sender') != source_bot:
            continue
        c = ev.get('content') or {}
        if not isinstance(c, dict):
            continue
        rel = c.get('m.relates_to')
        if not isinstance(rel, dict) or rel.get('rel_type') != 'm.reference':
            continue
        native = ev['type'] == NATIVE_TYPE
        if native and (not source_bot.startswith('@imessagebot:') or ev.get('state_key') != rel.get('event_id')):
            continue
        users = c.get('delivered_to_users')
        delivered = c.get('status') == 'SUCCESS' and isinstance(users, list) and any(
            isinstance(user, str) and user.startswith('@') and user not in self_ids and user not in bots for user in users)
        delivered = delivered or (source_bot.startswith('@imessagebot:') and c.get('status') == 'SUCCESS' and c.get('com.jkali.delivered') is True)
        read = native and c.get('status') == 'SUCCESS' and c.get('com.jkali.read') is True
        add(rel.get('event_id'), read=read, delivered=delivered or read, sent=c.get('status') == 'SUCCESS', failed=c.get('status') == 'FAIL_PERMANENT')
    return out


def queue(uplink, room, master, section):
    from source_catalog import SOURCES
    row = uplink.mirror_for(room)
    source = row[1] if row else None
    bot = next((s.get('botMxid') for s in SOURCES if s['id'] == source), None)
    selfs = set(uplink.self_mxids) | {uplink.cfg.local_user}
    bots = {s['botMxid'] for s in SOURCES if s.get('botMxid')}
    evidence = parse_receipts(section, selfs, bots, bot)
    for target, value in evidence.items():
        flags = tuple(int(bool(value.get(key))) for key in ('read', 'delivered', 'teammate_read', 'sent', 'failed'))
        uplink.db.execute('''INSERT INTO message_receipts
            (local_room_id,master_room_id,target,read,delivered,teammate_read,sent,failed,dirty) VALUES (?,?,?,?,?,?,?,?,1)
            ON CONFLICT(local_room_id,target) DO UPDATE SET
            master_room_id=excluded.master_room_id,
            read=CASE WHEN master_room_id=excluded.master_room_id THEN max(read,excluded.read) ELSE excluded.read END, delivered=CASE WHEN master_room_id=excluded.master_room_id THEN max(delivered,excluded.delivered) ELSE excluded.delivered END,
            teammate_read=CASE WHEN master_room_id=excluded.master_room_id THEN max(teammate_read,excluded.teammate_read) ELSE excluded.teammate_read END, sent=CASE WHEN master_room_id=excluded.master_room_id THEN max(sent,excluded.sent) ELSE excluded.sent END,
            failed=CASE WHEN master_room_id=excluded.master_room_id THEN max(failed,excluded.failed) ELSE excluded.failed END,
            probe_after=CASE WHEN master_room_id=excluded.master_room_id THEN probe_after ELSE 0 END,
            target_issue=CASE WHEN master_room_id=excluded.master_room_id THEN target_issue ELSE NULL END,
            dirty=CASE WHEN master_room_id!=excluded.master_room_id OR target_issue IS NULL THEN 1 ELSE 0 END
            WHERE master_room_id!=excluded.master_room_id OR excluded.read>read
              OR excluded.delivered>delivered OR excluded.teammate_read>teammate_read
              OR excluded.sent>sent OR excluded.failed>failed''',
            (room, master, target, *flags))
    uplink.db.commit()


def flush(uplink):
    # Only mapped receipts can be published. An old target on a different
    # mirror generation cannot satisfy this join. Newly mapped targets become
    # eligible on the next pass, including after a worker restart.
    selection = ('SELECT receipt_row,local_room_id,master_room_id,target,read,delivered,teammate_read,sent,failed,mapped '
                 'FROM dirty_receipt_targets ')
    rows = uplink.db.execute(selection + "WHERE NULLIF(mapped,'') IS NOT NULL ORDER BY receipt_row LIMIT 32").fetchall()
    # Sweep one waiting row for consent/generation cleanup. Retain unmapped
    # evidence in place; rotating SQLite rowids for every retry caused writes
    # and network permission checks even when none of the work could advance.
    last = getattr(uplink, '_receipt_sweep_row', 0)
    probe = selection + "WHERE NULLIF(mapped,'') IS NULL AND receipt_row>? ORDER BY receipt_row LIMIT 1"
    waiting = uplink.db.execute(probe, (last,)).fetchone()
    if not waiting and last:
        waiting = uplink.db.execute(probe, (0,)).fetchone()
    if waiting:
        rows.append(waiting)
        uplink._receipt_sweep_row = waiting[0]
    else:
        uplink._receipt_sweep_row = 0
    published = 0
    for _, room, master, target, read, delivered, teammate_read, sent, failed, mapped in rows:
        row = uplink.mirror_for(room)
        if not row or row[0] != master or uplink.mirror_status(room) == 'revoking':
            uplink.db.execute('DELETE FROM message_receipts WHERE local_room_id=? AND master_room_id=?', (room, master))
            uplink.db.commit()
            continue
        if not uplink.active_link_for_dispatch():
            return
        if uplink.archive_level(room) not in ('share', 'direct'):
            uplink.db.execute('DELETE FROM message_receipts WHERE local_room_id=? AND master_room_id=?', (room, master))
            uplink.db.commit()
            continue
        if not mapped:
            continue
        payload = dict(read=bool(read), delivered=bool(delivered), teammate_read=bool(teammate_read),
                       sent=bool(sent), failed=bool(failed and not sent and not delivered and not read))
        uplink.master('PUT', '/_matrix/client/v3/rooms/' + urllib.parse.quote(master, safe='') + '/state/' + TYPE + '/' +
                      urllib.parse.quote(mapped, safe=''), payload, timeout=15)
        uplink.db.execute('UPDATE message_receipts SET dirty=0 WHERE local_room_id=? AND target=? AND master_room_id=?',
                          (room, target, master))
        uplink.db.commit()
        published += 1
        if published == 32:
            uplink._wake_streams = {'local', 'master'}


def recover_target(uplink):
    """Probe one missing target after ordinary, unlimited history discovery finishes."""
    if uplink.cfg.backfill:
        return
    now = int(time.time())
    if now < getattr(uplink, '_next_receipt_probe', 0):
        return
    uplink._next_receipt_probe = now + 10
    row = uplink.db.execute("""
        SELECT r.local_room_id,r.master_room_id,r.target,p.error
        FROM dirty_receipt_targets r
        JOIN history_jobs h ON h.master_room_id=r.master_room_id AND h.local_room_id=r.local_room_id
          AND h.boundary='full' AND h.direction='up' AND h.status='queued'
        LEFT JOIN pending_events p ON p.master_room_id=r.master_room_id AND p.local_event_id=r.target
        WHERE NULLIF(r.mapped,'') IS NULL AND r.probe_after<=?
          AND (p.local_event_id IS NULL OR p.error IN ('redacted','source_unavailable'))
          AND NOT EXISTS (SELECT 1 FROM history_jobs g WHERE g.local_room_id=r.local_room_id AND g.status='discover')
        ORDER BY r.probe_after,r.receipt_row LIMIT 1""", (now,)).fetchone()
    if not row:
        return
    room, master, target, prior_error = row
    current = uplink.mirror_for(room)
    if (not current or current[0] != master or uplink.mirror_status(room) == 'revoking'
            or not uplink.active_link_for_dispatch() or uplink.archive_level(room) not in ('share', 'direct')):
        return

    # A previous delivery may have retired a hollow message without proving a
    # native redaction. Read the exact source event before classifying either.
    path = '/_matrix/client/v3/rooms/' + urllib.parse.quote(room, safe='') + '/event/' + urllib.parse.quote(target, safe='')
    # Move past a transient failure on this target even after a worker restart.
    uplink.db.execute('UPDATE message_receipts SET probe_after=? WHERE local_room_id=? AND master_room_id=? AND target=?',
                      (now + 60, room, master, target))
    uplink.db.commit()
    try:
        event = uplink.local('GET', path, timeout=5)
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 404):
            raise
        event = None
    issue = None
    if (isinstance(event, dict) and event.get('event_id') == target
            and event.get('room_id', room) == room):
        kind = event.get('type')
        unsigned = event.get('unsigned')
        content = event.get('content')
        if event.get('redacted_because') or (isinstance(unsigned, dict) and unsigned.get('redacted_because')):
            issue = 'redacted'
        elif kind == 'm.sticker' or ('state_key' in event and isinstance(kind, str)):
            issue = 'unsupported'
        elif ((kind == 'm.room.message' and isinstance(content, dict) and isinstance(content.get('msgtype'), str))
              or kind == 'm.room.redaction'):
            # Existing refusals/ambiguous sends cannot enter this path. Use the
            # normal durable archive, which rechecks permissions before sending.
            if prior_error:
                uplink.db.execute('UPDATE pending_events SET error=NULL,priority=10 WHERE master_room_id=? '
                                  'AND local_event_id=? AND error=?', (master, target, prior_error))
            uplink.enqueue_events(room, master, [event], priority=10)
            uplink._wake_streams = {'local', 'master'}
    uplink.db.execute('UPDATE message_receipts SET target_issue=?,dirty=?,probe_after=? '
                      'WHERE local_room_id=? AND master_room_id=? AND target=?',
                      (issue, int(issue is None), now + 3600, room, master, target))
    uplink.db.commit()
