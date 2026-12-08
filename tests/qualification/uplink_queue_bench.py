"""Offline SQL timing for the production catch-up completion query."""
import sqlite3
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'agents/uplink'))
from durable_sync import install_schema

db = sqlite3.connect(':memory:')
db.executescript('CREATE TABLE meta(k PRIMARY KEY,v); CREATE TABLE mirror_rooms(master_room_id);')
install_schema(db)
for i in range(849):
    room = 'room-' + str(i)
    db.execute("INSERT INTO mirror_lifecycle(local_room_id,generation,status) VALUES (?,'g','history')", (room,))
    db.execute("INSERT INTO history_jobs(job_id,local_room_id,master_room_id,direction,boundary,status) VALUES (?,?,?,'up','full','queued')", (room, room, room))
    if i % 2 == 0:
        for j in range(4):
            db.execute('INSERT INTO pending_events(master_room_id,local_room_id,local_event_id) VALUES (?,?,?)', (room, room, str(j)))
db.commit()
# Same predicates as DurableSync.deliver_pending. Roll back each sample.
query = """UPDATE mirror_lifecycle SET status='live' WHERE status='history'
           AND NOT EXISTS (SELECT 1 FROM pending_events p WHERE p.local_room_id=mirror_lifecycle.local_room_id)
           AND NOT EXISTS (SELECT 1 FROM history_jobs h WHERE h.local_room_id=mirror_lifecycle.local_room_id AND h.status='discover')"""
def measure():
    samples = []
    for _ in range(31):
        start = time.perf_counter()
        assert db.execute(query).rowcount == 424
        samples.append((time.perf_counter() - start) * 1000)
        db.rollback()
    return statistics.median(samples), sorted(samples)[29]


indexed = measure()
# Same populated tables, same result, planner from the previous release.
db.execute('DROP INDEX pending_events_room')
db.execute('DROP INDEX discovering_room')
baseline = measure()
for name, (p50, p95) in [('previous', baseline), ('indexed', indexed)]:
    print(name, '849 rooms, completion step ms', 'p50', round(p50, 3), 'p95', round(p95, 3))
print('median speedup', round(baseline[0] / indexed[0], 1))
