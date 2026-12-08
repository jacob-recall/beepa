import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../../agents/uplink'))
import uplink
import message_receipts as receipts


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'state.db')
        self.u = object.__new__(uplink.Uplink)
        self.u.db = uplink.Uplink._open_db(self.path)
        self.addCleanup(lambda: self.u.db.close())
        self.u.cfg = SimpleNamespace(local_user='@me:localhost')
        self.u.self_mxids = set()
        self.u.db.execute("INSERT INTO mirror_rooms(local_room_id,master_room_id,source) VALUES ('!l:localhost','!m:master','whatsapp')")
        self.u.db.commit()
        self.u.active_link_for_dispatch = lambda: True
        self.u.archive_level = lambda room: 'share'
        self.u.master = Mock(return_value={})

    def receipt(self, target='$a', user='@peer:localhost', ts=9999999999999):
        return {'ephemeral': {'events': [{'type': 'm.receipt', 'content': {target: {'m.read': {user: {'ts': ts}}}}}]}}

    def queue(self, room=None):
        receipts.queue(self.u, '!l:localhost', '!m:master', room or self.receipt())

    def test_exact_target_mapping_outage_restart(self):
        self.queue()
        receipts.flush(self.u)
        self.u.master.assert_not_called()  # unknown target must not infer a different event
        self.u.record_delivery('!m:master', '$b', '$masterB')
        receipts.flush(self.u)
        self.u.master.assert_not_called()
        self.u.record_delivery('!m:master', '$a', '$masterA')
        self.u.master.side_effect = uplink.MasterUnreachable('offline')
        with self.assertRaises(uplink.MasterUnreachable): receipts.flush(self.u)
        self.u.db.close()
        self.u.db = uplink.Uplink._open_db(self.path)
        self.u.master.side_effect = None
        receipts.flush(self.u)
        args = self.u.master.call_args.args
        self.assertTrue(args[1].endswith('/com.jkali.message_receipt/%24masterA'))
        self.assertTrue(args[2]['read'])
        self.assertEqual(self.u.db.execute('SELECT dirty FROM message_receipts').fetchone()[0], 0)
        count = self.u.master.call_count
        self.queue(); receipts.flush(self.u)
        self.assertEqual(self.u.master.call_count, count)

    def test_waiting_targets_cannot_starve_ready_receipts_or_churn_the_database(self):
        for i in range(550):
            self.queue(self.receipt('$wait' + str(i)))
        self.queue(self.receipt('$ready'))
        self.u.record_delivery('!m:master', '$ready', '$published')
        self.u.archive_level = Mock(return_value='share')
        before = self.u.db.total_changes
        receipts.flush(self.u)
        self.assertEqual(self.u.db.total_changes - before, 1)
        self.assertEqual(self.u.archive_level.call_count, 2)
        self.assertTrue(self.u.master.call_args.args[1].endswith('/%24published'))
        self.u.master.reset_mock()
        before = self.u.db.total_changes
        receipts.flush(self.u)
        self.queue(self.receipt('$ready'))
        self.assertEqual(self.u.db.total_changes, before)
        self.u.master.assert_not_called()
        self.u.db.close()
        self.u.db = uplink.Uplink._open_db(self.path)
        self.u.record_delivery('!m:master', '$wait549', '$late')
        receipts.flush(self.u)
        self.assertEqual(self.u.master.call_count, 1)
        self.assertTrue(self.u.master.call_args.args[1].endswith('/%24late'))
        self.assertEqual(self.u.db.execute('SELECT count(*) FROM dirty_receipt_targets').fetchone()[0], 549)

    def test_only_current_or_adopted_generation_can_supply_target(self):
        self.queue()
        self.u.db.execute("INSERT INTO event_map VALUES ('$a','$legacy')")
        self.u.record_delivery('!other:master', '$a', '$other')
        receipts.flush(self.u)
        self.u.master.assert_not_called()
        self.u.db.execute("INSERT INTO legacy_mirrors VALUES ('!m:master')")
        self.u.db.execute("INSERT INTO delivery_map VALUES ('!m:master','$a',NULL)")
        receipts.flush(self.u)
        self.u.master.assert_not_called()
        self.u.db.execute("DELETE FROM delivery_map WHERE master_room_id='!m:master'")
        receipts.flush(self.u)
        self.assertTrue(self.u.master.call_args.args[1].endswith('/%24legacy'))

    def test_full_ready_batch_wakes_both_polls_and_drains_once(self):
        for i in range(33):
            target = '$r' + str(i)
            self.queue(self.receipt(target))
            self.u.record_delivery('!m:master', target, target + 'm')
        receipts.flush(self.u)
        self.assertEqual(self.u.master.call_count, 32)
        self.assertEqual(self.u._wake_streams, {'local', 'master'})
        self.u._wake_streams.clear()
        receipts.flush(self.u)
        receipts.flush(self.u)
        self.assertEqual(self.u.master.call_count, 33)
        self.assertFalse(self.u._wake_streams)

    def test_duplicate_room_state_causes_no_database_writes(self):
        state = {'unread_count': 2, 'remote_read_ts': 3}
        self.u._queue_read_state('!l:localhost', '!m:master', state)
        self.u.db.execute('UPDATE receipt_outbox SET dirty=0')
        before = self.u.db.total_changes
        self.u._queue_read_state('!l:localhost', '!m:master', state)
        self.assertEqual(before, self.u.db.total_changes)
        self.u._queue_read_state('!l:localhost', '!m:master', dict(state, _native_changed=True))
        self.assertEqual(self.u.db.execute('SELECT dirty FROM receipt_outbox').fetchone()[0], 1)

    def test_status_trust_and_no_false_delivery(self):
        def status(sender, **extra):
            return {'timeline': {'events': [{'type': receipts.STATUS_TYPE, 'sender': sender, 'content': {
                'status': 'SUCCESS', 'm.relates_to': {'rel_type': 'm.reference', 'event_id': '$a'}, **extra}}]}}
        parse = lambda room: receipts.parse_receipts(room, {'@me:localhost'}, uplink.SOURCE_BOT_MXIDS, '@whatsappbot:localhost')
        self.assertEqual(parse(status('@evil:localhost', delivered_to_users=['@peer:localhost'])), {})
        self.assertFalse(parse(status('@whatsappbot:localhost'))['$a']['delivered'])
        self.assertFalse(parse(status('@whatsappbot:localhost', delivered_to_users=['@me:localhost']))['$a']['delivered'])
        self.assertTrue(parse(status('@whatsappbot:localhost', delivered_to_users=['@peer:localhost']))['$a']['delivered'])
        self.assertEqual(parse(self.receipt(user='@whatsappbot:localhost')), {})
        self.assertEqual(parse(self.receipt(ts=float('nan'))), {})

    def test_native_state_receipts_trust_restart_and_master_mapping(self):
        self.u.db.execute("UPDATE mirror_rooms SET source='imessage'")
        self.u.db.commit()
        event = {'type': receipts.NATIVE_TYPE, 'sender': '@imessagebot:localhost', 'state_key': '$a',
                 'content': {'status': 'SUCCESS', 'com.jkali.read': True,
                             'm.relates_to': {'rel_type': 'm.reference', 'event_id': '$a'}}}
        room = {'state': {'events': [event]}}
        self.queue(room)
        self.u.record_delivery('!m:master', '$a', '$nativeMaster')
        self.u.db.close(); self.u.db = uplink.Uplink._open_db(self.path)
        receipts.flush(self.u)
        self.assertTrue(self.u.master.call_args.args[1].endswith('/%24nativeMaster'))
        self.assertTrue(self.u.master.call_args.args[2]['read'])
        self.assertTrue(self.u.master.call_args.args[2]['delivered'])
        for changes in [{'sender': '@evil:localhost'}, {'state_key': '$b'}]:
            forged = dict(event, **changes)
            self.assertEqual(receipts.parse_receipts({'state': {'events': [forged]}}, set(), set(), '@imessagebot:localhost'), {})
        event['content']['com.jkali.read'] = False
        self.queue(room)
        self.assertEqual(self.u.db.execute('SELECT read,delivered FROM message_receipts').fetchone(), (1, 1))

    def test_partial_updates_consent_generation(self):
        self.queue()
        self.queue(self.receipt('$b', '@me:localhost'))
        self.assertEqual(self.u.db.execute('SELECT count(*) FROM message_receipts').fetchone()[0], 2)
        self.u.active_link_for_dispatch = lambda: False
        receipts.flush(self.u); self.u.master.assert_not_called()
        self.u.active_link_for_dispatch = lambda: True
        self.u.archive_level = lambda room: 'private'
        receipts.flush(self.u)
        self.assertEqual(self.u.db.execute('SELECT count(*) FROM message_receipts').fetchone()[0], 0)
        self.queue(); self.u.mark_revoking('!l:localhost')
        self.assertEqual(self.u.db.execute('SELECT count(*) FROM message_receipts').fetchone()[0], 0)
        self.u.db.execute('DELETE FROM mirror_lifecycle')
        self.u.db.execute("UPDATE mirror_rooms SET master_room_id='!new:master'")
        self.queue(); receipts.flush(self.u)
        self.u.master.assert_not_called()
        self.assertEqual(self.u.db.execute('SELECT count(*) FROM message_receipts').fetchone()[0], 0)


if __name__ == '__main__': unittest.main()
