#!/usr/bin/env python3
"""Real daemon handlers, isolated SQLite/config; no native executable or live hub."""
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'shared'))


class DaemonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        # Copying permits a safe regression run against the old import-time I/O.
        shutil.copyfile(ROOT / 'imessage/daemon.py', root / 'daemon.py')
        self.config = dict(port=29350, hs_url='http://test.invalid', domain='test',
                           user_id='@owner:test', bot_id='@imessagebot:test',
                           as_token='fake-as', hs_token='fake-hs', cli_path='/not-a-native-cli',
                           attachment_allow_prefixes=[str(root)], backfill_count=0)
        (root / 'daemon.json').write_text(json.dumps(self.config))
        (root / 'tmp').mkdir()
        spec = importlib.util.spec_from_file_location('isolated_imessage', root / 'daemon.py')
        self.d = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.d)
        if hasattr(self.d, 'initialize'):
            self.d.initialize(self.config, state_dir=str(root))
        clock_patch = patch.object(self.d.time, 'time', return_value=1800000000.0)
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.addCleanup(lambda: self.d.DB.close())
        self.real_ensure_portal = self.d.ensure_portal
        self.d.ensure_portal = lambda *a: '!portal:test'
        self.d.ensure_ghost = lambda *a: '@contact:test'
        self.d.ghost_join = lambda *a: None
        self.d.map_add('chat', '!portal:test')
        self.real_cli_json = self.d.cli_json
        self.d.cli_json = lambda *a, **k: {'items': [self.message()]}
        self.d._runner = lambda *a, **k: self.fail('unexpected native CLI call')
        self.d.mx = lambda *a, **k: self.fail('unexpected Matrix call')

    def message(self, **kwargs):
        return dict(id='message1', text='hello', senderID='contact', **kwargs)

    def event(self, eid='$event'):
        return dict(event_id=eid, sender='@owner:test', room_id='!portal:test',
                    type='m.room.message', content={'msgtype': 'm.text', 'body': 'hello'})

    def transaction(self, events, txn='transaction1'):
        payload = json.dumps({'events': events}).encode()
        handler = object.__new__(self.d.Handler)
        handler.path = '/_matrix/app/v1/transactions/' + txn
        handler.headers = {'Host': '127.0.0.1:29350', 'Authorization': 'Bearer fake-hs',
                           'Content-Length': str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        replies = []
        handler._reply = lambda status, body: replies.append(status)
        handler.do_PUT()
        return replies[-1]

    def test_message_status_publication_retries_without_resending(self):
        calls = []
        self.d.DB.execute("INSERT INTO outbound_event VALUES (?,?,?,?,?,?)", ('$receipt', '!portal:test', 'confirmed', 1, 'engine_delivered', 'native-id'))
        self.d.DB.commit()
        self.d.mx = lambda *args, **kw: (_ for _ in ()).throw(OSError('offline'))
        with self.assertRaises(OSError): self.d.publish_message_statuses()
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM published_message_status').fetchone()[0], 0)
        self.d.mx = lambda *args, **kw: calls.append(args) or {'event_id': '$status'}
        self.d.publish_message_statuses(); self.d.publish_message_statuses()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][2]['com.jkali.delivered'])
        self.assertEqual(calls[0][2]['m.relates_to']['event_id'], '$receipt')
        self.d.DB.execute("INSERT INTO outbound_event VALUES (?,?,?,?,?,?)", ('$accepted', '!portal:test', 'confirmed', 2, 'engine_accepted', 'native-id2'))
        self.d.DB.commit()
        self.d.publish_message_statuses()
        self.assertFalse(calls[-1][2]['com.jkali.delivered'])

    def native(self, mid='native-a', **extra):
        return dict(id=mid, threadID='chat', isSender=True, isDelivered=False, **extra)

    def native_runner(self, payload):
        def run(argv, **kwargs):
            self.assertIn('--json', argv)
            return subprocess.CompletedProcess(argv, 0,
                ('[00001] call send []\n[00001] ok send (1ms)\n' +
                 json.dumps(payload, indent=2) + '\nExiting...\n').encode(), b'')
        self.d._runner = run

    def test_native_send_array_and_all_parts_delivery(self):
        a, b = self.native(), self.native('native-b')
        a['isDelivered'] = True
        self.native_runner([a, b])
        self.assertEqual(self.transaction([self.event()]), 200)
        self.assertEqual(self.d.outbound_get('$event'), ('confirmed', 'engine_accepted'))
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM native_receipt').fetchone()[0], 2)
        calls = []
        self.d.mx = lambda *args, **kw: calls.append(args) or {}
        self.d.publish_native_receipts()
        self.assertFalse(calls[-1][2]['com.jkali.delivered'])
        a['seen'] = 1000
        self.d.reconcile_native_receipt('chat', a)
        self.d.publish_native_receipts()
        self.assertEqual(len(calls), 1, 'one read part is not a fully read send')
        b['isDelivered'] = True
        self.d.reconcile_native_receipt('chat', b)
        self.d.publish_native_receipts()
        self.assertTrue(calls[-1][2]['com.jkali.delivered'])
        self.assertFalse(calls[-1][2]['com.jkali.read'])
        b['seen'] = 2000
        self.d.reconcile_native_receipt('chat', b)
        self.d.publish_native_receipts()
        self.assertTrue(calls[-1][2]['com.jkali.read'])
        self.assertTrue(calls[-1][1].endswith('/com.jkali.imessage_receipt/%24event'))
        self.d.reconcile_native_receipt('chat', self.native())
        self.d.publish_native_receipts()
        self.assertEqual(len(calls), 3, 'stale evidence cannot regress receipts')

    def test_native_read_outage_restart_poll_and_no_resend(self):
        self.native_runner([self.native()])
        self.assertEqual(self.transaction([self.event()]), 200)
        self.d.reconcile_native_receipt('chat', self.native(seen=1234))
        self.d.mx = lambda *a, **k: (_ for _ in ()).throw(OSError('offline'))
        self.d.publish_native_receipts()
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM published_native_receipt').fetchone()[0], 0)
        self.d.initialize(self.config, state_dir=self.tmp.name,
                          runner=lambda *a, **k: self.fail('receipt retried a native send'))
        self.assertEqual(self.transaction([self.event()], 'replay'), 200)
        calls = []
        self.d.mx = lambda *args, **kw: calls.append(args) or {}
        self.d.publish_native_receipts(); self.d.publish_native_receipts()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][2]['com.jkali.read'])
        self.assertTrue(calls[0][2]['com.jkali.delivered'])

    def test_native_exact_target_poll_scope_backoff_and_bad_evidence(self):
        self.native_runner([self.native()])
        self.transaction([self.event()])
        self.d.rate_ok = lambda *a: True
        self.native_runner([self.native('native-b')])
        self.transaction([self.event('$other')], 'other')
        queries = []
        def lookup(*args, **kwargs):
            queries.append(args)
            return self.native(args[-1], seen=4567) if args[-1] == 'native-a' else None
        self.d.cli_json = lookup
        self.d.poll_native_receipts(); self.d.poll_native_receipts()
        self.assertEqual(len(queries), 2, 'targeted reads back off and completed reads stop')
        self.assertTrue(all(q[0:2] == ('message', 'chat') for q in queries))
        rows = dict(self.d.DB.execute('SELECT event_id,read_ts FROM native_receipt'))
        self.assertEqual(rows, {'$event': 4567, '$other': 0})
        for seen in [True, '123', {}, float('nan'), float('inf'), -1, 0]:
            self.d.reconcile_native_receipt('chat', self.native('native-b', seen=seen))
        foreign = self.native('native-b', seen=9999); foreign['threadID'] = 'other-chat'
        self.d.reconcile_native_receipt('chat', foreign)
        incoming = self.native('native-b', seen=9999); incoming['isSender'] = False
        self.d.reconcile_native_receipt('chat', incoming)
        self.d.reconcile_native_receipt('chat', self.native('native-b', isRead=True, behavior='keepRead'))
        self.assertEqual(self.d.DB.execute("SELECT read_ts FROM native_receipt WHERE event_id='$other'").fetchone()[0], 0)
        self.assertEqual(self.d.native_receipt_evidence('iMessage;+;group', self.native(seen=5000)), (0, 0))

    def test_receipt_publisher_runs_when_history_and_legacy_status_fail(self):
        calls = []
        def fail(): raise OSError('unavailable')
        self.d.poll_once = fail
        self.d.publish_message_statuses = fail
        self.d.poll_native_receipts = lambda: calls.append('poll')
        self.d.publish_native_receipts = lambda: calls.append('publish')
        self.d.publish_health_state = lambda: None
        with patch.object(self.d.time, 'sleep', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt): self.d.poll_loop()
        self.assertEqual(calls, ['poll', 'publish'])

    def test_native_echo_and_native_other_device_components(self):
        self.native_runner([self.native()])
        self.transaction([self.event()])
        self.d.deliver_inbound('chat', 'name', False, self.native(attachments=[self.attachment()]))
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM inbound_component').fetchone()[0], 0)
        self.d.upload_media = lambda *a: 'mxc://test/upload'
        self.d.mx = lambda method, path, content, **kw: {'event_id': '$' + content['msgtype']}
        m = self.native('from-phone', text='phone text', seen=1234, attachments=[self.attachment()])
        self.d._relay_message('chat', '!portal:test', 'name', False, m)
        rows = self.d.DB.execute("SELECT event_id,read_ts FROM native_receipt WHERE native_id='from-phone' ORDER BY event_id").fetchall()
        self.assertEqual(rows, [('$m.image', 1234), ('$m.text', 1234)])

    def test_native_parser_boolean_null_errors_and_untrusted_shapes(self):
        for value in [True, None, [], {'id': 'legacy', 'delivered': True},
                      [dict(self.native(), isSender=False)], [dict(self.native(), threadID='wrong')],
                      [self.native(), None]]:
            self.native_runner(value)
            outcome = self.d.engine_send('chat', 'same text')
            self.assertFalse(outcome.delivered)
            self.assertEqual(outcome.messages, [])
        self.native_runner(False)
        self.assertEqual(self.d.engine_send('chat', 'text').state, 'ambiguous')
        self.native_runner([dict(self.native(), isDelivered=True)])
        outcome = self.d.engine_send_file('chat', '/synthetic/file')
        self.assertTrue(outcome.delivered)
        self.assertEqual(outcome.engine_id, 'native-a')
        self.assertIsNone(self.d._extract_json('[00001] ok message (1ms)\nnull\nExiting...'))
        with self.assertRaises(ValueError): self.d._extract_json('[\n{"id":"nested"}\nBROKEN')

    def test_inbound_retry_after_matrix_failure(self):
        calls = []
        def matrix(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError('offline')
            return {'event_id': '$accepted'}
        self.d.mx = matrix
        for _ in range(2):
            try:
                self.d.handle_chat_delta({}, 'chat')
            except OSError:
                pass
            self.clock.return_value += 16
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.d.event_map_get('chat', 'message1')[0], '$accepted')

    def test_receive_only_refuses_every_native_mutation_without_spawning_cli(self):
        self.d.CFG['receive_only'] = True
        calls = []
        self.d._runner = lambda *a, **k: calls.append(a) or self.fail('native mutation escaped receive-only gate')
        for fn, args in ((self.d.engine_send, ('chat', 'synthetic')),
                         (self.d.engine_send_file, ('chat', '/synthetic')),
                         (self.d.engine_react, ('message', 'heart')),
                         (self.d.engine_unreact, ('message', 'heart')),
                         (self.d.engine_edit, ('message', 'synthetic')),
                         (self.d.engine_create_chat, ('synthetic@example.invalid', 'synthetic'))):
            with self.subTest(operation=fn.__name__):
                outcome = fn(*args)
                self.assertEqual((outcome.state, outcome.reason), ('refused', 'receive_only'))
        self.assertEqual(calls, [])

    def test_receive_only_refuses_native_read_and_unread_changes(self):
        self.d.CFG['receive_only'] = True
        for action, marked_unread in [('read', False), ('read', True), ('unread', False)]:
            with self.subTest(action=action, marked_unread=marked_unread):
                with self.assertRaisesRegex(RuntimeError, 'receive_only'):
                    self.d.cli_read_change(action, 'chat', marked_unread=marked_unread)

    def test_receive_only_rejects_mutation_through_json_wrapper(self):
        self.d.CFG['receive_only'] = True
        with self.assertRaisesRegex(RuntimeError, 'receive_only'):
            self.real_cli_json('send', 'synthetic-chat', 'synthetic-body')

    def test_outbound_known_failure_is_not_acknowledged_as_done(self):
        self.d.engine_send = lambda *a: False
        self.assertEqual(self.transaction([self.event()]), 503)
        self.assertFalse(self.d.txn_seen('transaction1'))

    def test_event_replay_in_different_transaction_does_not_send_twice(self):
        calls = []
        self.d.rate_ok = lambda *a: True  # Do not mistake rate refusal for dedup.
        self.d.engine_send = lambda *a: calls.append(a) or True
        self.assertEqual(self.transaction([self.event()]), 200)
        self.assertEqual(self.transaction([self.event()], 'other'), 200)
        self.assertEqual(len(calls), 1)

    def test_initial_backfill_cap_does_not_record_completion(self):
        self.d.BACKFILL_COUNT = 25
        self.d._portal_backfill_ok = lambda: False
        self.d.maybe_backfill('chat', '!portal:test', 'Contact', False)
        self.assertNotEqual(self.d.meta_get('backfill:chat:!portal:test'), '1')

    def test_import_does_not_touch_configuration_database_or_native_cli(self):
        spec = importlib.util.spec_from_file_location('inert_imessage', ROOT / 'imessage/daemon.py')
        module = importlib.util.module_from_spec(spec)
        with patch('builtins.open', side_effect=AssertionError('configuration read')), \
                patch('sqlite3.connect', side_effect=AssertionError('database open')), \
                patch('subprocess.run', side_effect=AssertionError('native invocation')):
            spec.loader.exec_module(module)
        self.assertIsNone(module.DB)

    def attachment(self):
        path = Path(self.tmp.name) / 'picture.png'
        path.write_bytes(b'fixture')
        return {'id': 'attachment1', 'srcURL': 'asset://test/' + str(path).encode().hex()}

    def test_partial_success_retries_only_failed_component(self):
        self.d.upload_media = lambda *a: 'mxc://test/upload'
        m = self.message(attachments=[self.attachment()])
        self.d.cli_json = lambda *a, **k: {'items': [m]}
        calls = []
        def matrix(method, path, content, **kwargs):
            calls.append(content['msgtype'])
            if content['msgtype'] == 'm.text' and calls.count('m.text') == 1:
                raise OSError('offline')
            return {'event_id': '$' + content['msgtype']}
        self.d.mx = matrix
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.clock.return_value += 16
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(calls, ['m.image', 'm.text', 'm.text'])
        self.assertEqual(self.d.event_map_get('chat', 'message1')[0], '$m.text')

    def test_text_success_attachment_failure_retains_text_receipt(self):
        calls = []
        att = self.attachment()
        self.d.cli_json = lambda *a, **k: {'items': [self.message(attachments=[att])]}
        self.d.upload_media = lambda *a: (_ for _ in ()).throw(OSError('upload unavailable'))
        self.d.mx = lambda method, path, content, **k: calls.append(content['msgtype']) or {'event_id': '$text'}
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.d.upload_media = lambda *a: 'mxc://test/upload'
        self.clock.return_value += 16
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(calls, ['m.text', 'm.image'])
        self.assertEqual(self.d.event_map_get('chat', 'message1')[0], '$text')

    def test_response_loss_reuses_same_matrix_transaction(self):
        requests, visible = [], {}
        def matrix(method, path, content, **kwargs):
            requests.append(path)
            visible.setdefault(path, '$delivered')
            if len(requests) == 1:
                raise OSError('response lost after acceptance')
            return {'event_id': visible[path]}
        self.d.mx = matrix
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.clock.return_value += 16
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(len(visible), 1)
        self.assertEqual(requests[0], requests[1])

    def test_pending_message_retried_when_chat_timestamp_unchanged(self):
        self.d.sync_portal_name = lambda *a: None
        self.d.cli_json = lambda command, *a: {'items': [{'id': 'chat', 'timestamp': 'same'}] if command == 'chats' else [self.message()]}
        self.d.mx = lambda *a, **k: (_ for _ in ()).throw(OSError('offline'))
        self.d.poll_once()
        self.assertIsNone(self.d.meta_get('cursor:chat'))
        self.d.mx = lambda *a, **k: {'event_id': '$delivered'}
        self.clock.return_value += 16
        self.d.poll_once()
        self.assertEqual(self.d.meta_get('cursor:chat'), 'same')
        self.assertFalse(self.d.chat_pending('chat'))

    def test_unchanged_marker_late_older_inbound_self_echo_is_received_once(self):
        self.d.sync_portal_name = lambda *a: None
        outgoing = dict(id='outgoing', text='nonce', senderID='self', isSender=True, timestamp=200)
        incoming = dict(id='incoming', text='nonce', senderID='self', isSender=False, timestamp=199)
        history, reads, sent = [outgoing], [], []
        def source(command, *args):
            if command == 'chats':
                return {'items':[{'id':'chat','timestamp':200}]}
            reads.append(args[0])
            return {'items':list(history)}
        self.d.cli_json = source
        self.d.ledger_add('chat\0nonce')
        self.d.mx = lambda method, path, body, **kwargs: sent.append(body) or {'event_id':'$received'}
        with patch.object(self.d.time, 'monotonic', return_value=100) as clock:
            self.d.poll_once()
            self.assertEqual(self.d.meta_get('cursor:chat'), '200')
            self.assertEqual(sent, [])
            history.append(incoming)
            clock.return_value = 110
            self.d.poll_once()
            self.assertEqual(len(reads), 1)
            clock.return_value = 131
            self.d.poll_once()
            self.assertEqual(len(sent), 1)
            self.assertFalse(sent[0].get('com.jkali.from_me', False))
            clock.return_value = 162
            self.d.poll_once()
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.d.event_map_get('chat','incoming')[0], '$received')

    def test_periodic_tail_budget_and_failed_source_do_not_starve_other_chats(self):
        self.d.sync_portal_name = lambda *a: None
        self.d.CFG['tail_rescan_chats_per_poll'] = 1
        self.d.CFG['tail_rescan_seconds'] = 5
        chats = [{'id':name,'timestamp':200} for name in ('first','second','third')]
        for chat in chats:
            self.d.meta_set('cursor:'+chat['id'], '200')
        attempts = []
        def source(command, *args):
            if command == 'chats':
                return {'items':chats}
            attempts.append(args[0])
            if args[0] == 'first':
                raise OSError('source unavailable')
            return {'items':[]}
        self.d.cli_json = source
        with patch.object(self.d.time, 'monotonic', return_value=100) as clock:
            for tick in (100,101,102):
                clock.return_value = tick
                before = len(attempts)
                self.d.poll_once()
                self.assertEqual(len(attempts), before+1)
            self.assertEqual(attempts, ['first','second','third'])
            self.assertNotIn('first', self.d._tail_scan_success)
            clock.return_value = 103
            self.d.poll_once()
            self.assertEqual(attempts[-1], 'first')
            self.assertEqual(self.d.meta_get('cursor:first'), '200')
            self.assertEqual(self.d._tail_scan_success['second'], 101)

    def test_more_than_25_messages_resume_in_bounded_slices(self):
        messages = [dict(id='m%d' % i, text='hello', senderID='contact') for i in range(61)]
        self.d.CFG['poll_message_budget'] = 20
        self.d.cli_json = lambda *a, **k: {'items': messages}
        sent = []
        self.d.mx = lambda method, path, body, **k: sent.append(path) or {'event_id': '$' + str(len(sent))}
        for expected in (False, False, False, True):
            self.assertIs(self.d.handle_chat_delta({}, 'chat'), expected)
        self.assertEqual(len(sent), 61)
        self.assertEqual(len(set(sent)), 61)

    def test_missing_source_stays_visible_incomplete(self):
        self.d.inbound_pending('chat', 'no-longer-returned')
        self.d.cli_json = lambda *a, **k: {'items': []}
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(self.d.delivery_status()['inbound']['source_unavailable'], 1)

    def test_failed_messages_do_not_starve_later_messages_and_backoff_survives_restart(self):
        self.d.CFG['poll_message_budget'] = 2
        self.d.cli_json = lambda *a, **k: {'items': [dict(self.message(), id='m'+str(i)) for i in range(4)]}
        attempts = []
        def deliver(chat, name, group, msg):
            attempts.append(msg['id'])
            if msg['id'] in ('m0', 'm1'):
                raise OSError('offline')
        self.d.deliver_inbound = deliver
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(attempts, ['m0', 'm1', 'm2', 'm3'])
        self.d.initialize(self.config, state_dir=self.tmp.name)
        self.d.handle_chat_delta({}, 'chat')
        self.assertEqual(len(attempts), 4, 'restart must preserve cooldown')
        self.clock.return_value += 16
        self.d.handle_chat_delta({}, 'chat')
        self.assertEqual(attempts[-2:], ['m0', 'm1'])
        self.d.handle_chat_delta({}, 'chat')
        self.assertEqual(len(attempts), 6, 'second failure backs off again')
        self.assertEqual(self.d.health_state()['inbound_retryable'], 2)
        self.assertEqual(self.d.health_state()['inbound_deferred'], 2)

    def test_missing_attachment_eventually_recovers_without_duplicate_text(self):
        att = self.attachment()
        path = Path(self.tmp.name) / 'picture.png'
        path.unlink()
        msg = self.message(attachments=[att])
        self.d.cli_json = lambda *a, **k: {'items': [msg]}
        sent = []
        self.d.mx = lambda method, path, body, **k: sent.append(body['msgtype']) or {'event_id': '$'+body['msgtype']}
        self.d.upload_media = lambda *a: 'mxc://test/file'
        self.assertFalse(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(self.d.health_state()['inbound_attachment_unavailable'], 1)
        path.write_bytes(b'available again')
        self.d.handle_chat_delta({}, 'chat')
        self.assertEqual(sent, ['m.text'])
        self.clock.return_value += 16
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(sent, ['m.text', 'm.image'])
        self.assertEqual(self.d.health_state()['inbound_pending'], 0)

    def test_exact_lookup_recovers_missing_tail_and_never_trusts_other_identity(self):
        self.d.inbound_pending('chat', 'message1')
        self.d.cli_json = lambda *a, **k: {'items': []}
        self.d.handle_chat_delta({}, 'chat')
        self.assertEqual(self.d.health_state()['inbound_source_unavailable'], 1)
        self.assertEqual(self.d.health_state()['inbound_retryable'], 0)
        attempts, sent = [], []
        result = dict(self.message(), threadID='wrong-chat')
        def source(*args, **kwargs):
            attempts.append(args)
            self.assertEqual(args, ('message', 'chat', 'message1'))
            self.assertEqual(kwargs['timeout'], 5)
            return result
        self.d.cli_json = source
        self.d.mx = lambda *a, **k: sent.append(a) or {'event_id': '$recovered'}
        self.d.recover_pending_sources()
        self.assertEqual(sent, [])
        result = dict(self.message(), id='wrong-id')
        self.clock.return_value += 16
        self.d.recover_pending_sources()
        self.assertEqual(sent, [])
        result = dict(self.message(), threadID='chat')
        self.d.recover_pending_sources()
        self.assertEqual(len(attempts), 2, 'wrong identity must also back off')
        self.clock.return_value += 31
        self.d.recover_pending_sources()
        self.assertEqual(len(sent), 1)
        self.assertFalse(self.d.chat_pending('chat'))
        self.d.recover_pending_sources()
        self.assertEqual(len(sent), 1)

    def test_missing_source_lookup_budget_is_global_fair_and_retains_unavailable(self):
        self.d.CFG['inbound_source_lookup_budget'] = 1
        for c in ['first', 'second']:
            self.d.map_add(c, '!'+c+':test')
            self.d.inbound_pending(c, 'gone', 'source_unavailable')
        reads = []
        self.d.cli_json = lambda *a, **k: reads.append(a) or None
        self.d.recover_pending_sources()
        self.assertEqual(len(reads), 1)
        self.d.recover_pending_sources()
        self.assertEqual([r[1] for r in reads], ['first', 'second'])
        self.d.recover_pending_sources()
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.d.health_state()['inbound_source_unavailable'], 2)
        self.assertEqual(self.d.health_state()['inbound_retryable'], 0)

    def test_reappearing_source_bypasses_missing_row_backoff(self):
        self.d.inbound_pending('chat', 'message1', 'source_unavailable')
        self.d.inbound_attempt('chat', 'message1')
        self.d.mx = lambda *a, **k: {'event_id': '$returned'}
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))

    def test_terminal_attachment_refusal_is_not_retry_backlog(self):
        msg = self.message(attachments=[{'srcURL': 'asset://test/'+b'/untrusted/location'.hex()}])
        self.d.cli_json = lambda *a, **k: {'items': [msg]}
        self.d.mx = lambda *a, **k: {'event_id': '$text'}
        self.assertTrue(self.d.handle_chat_delta({}, 'chat'))
        self.assertEqual(self.d.health_state()['inbound_pending'], 0)
        self.assertEqual(self.d.health_state()['inbound_refused_components'], 1)

    def test_partial_chat_scan_failure_is_published(self):
        self.d.sync_portal_name = lambda *a: None
        def source(command, *args, **kwargs):
            if command == 'chats': return {'items': [{'id': 'chat', 'timestamp': 100}]}
            raise OSError('read failed')
        self.d.cli_json = source
        self.d.poll_once()
        self.assertEqual(self.d.health_state()['poll_failed_chats'], 1)

    def test_slow_failed_attempt_still_backs_off_after_completion(self):
        def deliver(*args):
            self.clock.return_value += 60
            raise OSError('slow failure')
        self.d.deliver_inbound = deliver
        self.d.handle_chat_delta({}, 'chat')
        self.assertFalse(self.d.inbound_due('chat'))
        self.assertEqual(self.d.health_state()['inbound_deferred'], 1)

    def test_disappeared_chat_uses_exact_recovery_without_clearing_pending(self):
        self.d.inbound_pending('chat', 'message1')
        calls = []
        def source(command, *args, **kwargs):
            calls.append(command)
            return {'items': []} if command == 'chats' else None
        self.d.cli_json = source
        self.d.poll_once()
        self.assertEqual(calls, ['chats', 'message'])
        self.assertEqual(self.d.health_state()['inbound_source_unavailable'], 1)
        self.assertIsNone(self.d.meta_get('cursor:chat'))

    def test_reaction_failure_retries_with_stable_transaction(self):
        self.d.event_map_put('chat', 'message1', '$original', '@contact:test', self.d.sha('hello'))
        m = self.message(reactions=[{'id': 'reaction1', 'reactionKey': 'heart', 'participantID': 'contact'}])
        paths = []
        def matrix(method, path, body, **kwargs):
            paths.append(path)
            if len(paths) == 1:
                raise OSError('offline')
            return {'event_id': '$reaction'}
        self.d.mx = matrix
        with self.assertRaises(OSError):
            self.d.reconcile_reactions('chat', m)
        self.d.reconcile_reactions('chat', m)
        self.assertEqual(paths[0], paths[1])
        self.assertTrue(self.d.rxn_in_seen('chat', 'message1', 'reaction1'))

    def test_edit_failure_does_not_advance_hash(self):
        self.d.event_map_put('chat', 'message1', '$original', '@contact:test', self.d.sha('old'))
        m = self.message(editedTimestamp='now')
        self.d.mx = lambda *a, **k: (_ for _ in ()).throw(OSError('offline'))
        with self.assertRaises(OSError):
            self.d.reconcile_edit('chat', m)
        self.assertEqual(self.d.event_map_get('chat', 'message1')[2], self.d.sha('old'))
        self.d.mx = lambda *a, **k: {'event_id': '$edit'}
        self.d.reconcile_edit('chat', m)
        self.assertEqual(self.d.event_map_get('chat', 'message1')[2], self.d.sha('hello'))

    def test_mixed_transaction_does_not_resend_successful_item(self):
        self.d.rate_ok = lambda *a: True
        calls = []
        def engine(*args):
            calls.append(args)
            return len(calls) != 2
        self.d.engine_send = engine
        events = [self.event('$one'), self.event('$two')]
        self.assertEqual(self.transaction(events), 503)
        self.assertEqual(self.transaction(events), 200)
        self.assertEqual(len(calls), 3)

    def test_timeout_is_persisted_ambiguous_and_not_resent(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(args)
            raise subprocess.TimeoutExpired('fake', 60)
        self.d._runner = runner
        self.assertEqual(self.transaction([self.event()]), 200)
        self.assertEqual(self.d.outbound_get('$event')[0], 'ambiguous')
        self.assertEqual(self.transaction([self.event()], 'other'), 200)
        self.assertEqual(len(calls), 1)

    def test_crash_after_dispatch_recovers_ambiguous(self):
        def runner(*args, **kwargs):
            raise KeyboardInterrupt('crash after possible send')
        self.d._runner = runner
        with self.assertRaises(KeyboardInterrupt):
            self.transaction([self.event()])
        self.assertEqual(self.d.outbound_get('$event')[0], 'dispatching')
        self.d.initialize(self.config, state_dir=self.tmp.name, runner=lambda *a, **k: self.fail('resent after crash'))
        self.assertEqual(self.d.outbound_get('$event')[0], 'ambiguous')
        self.assertEqual(self.transaction([self.event()]), 200)

    def test_pre_dispatch_failure_is_retryable_after_restart(self):
        self.d.rate_ok = lambda *a: True
        self.d._runner = lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError('missing fake CLI'))
        self.assertEqual(self.transaction([self.event()]), 503)
        self.d.initialize(self.config, state_dir=self.tmp.name,
                          runner=lambda *a, **k: subprocess.CompletedProcess(a, 0, b'', b''))
        self.assertEqual(self.transaction([self.event()]), 200)
        self.assertEqual(self.d.outbound_get('$event'), ('confirmed', 'engine_accepted'))

    def test_accessibility_refusal_does_not_probe_python_trust(self):
        self.d._runner = lambda *a, **k: subprocess.CompletedProcess(a, 1, b'', b'Accessibility permission required')
        self.d._ax_trusted = lambda *a, **k: self.fail('wrong executable TCC probe')
        opened = []
        self.d.cmd_open = opened.append
        self.assertEqual(self.transaction([self.event()]), 200)
        self.assertEqual(self.d.outbound_get('$event'), ('refused', 'accessibility_required'))
        self.assertEqual(opened, ['accessibility'])

    def test_concurrent_transaction_defers_instead_of_duplicate_dispatch(self):
        entered, release = threading.Event(), threading.Event()
        def runner(*a, **k):
            entered.set()
            self.assertTrue(release.wait(2))
            return subprocess.CompletedProcess(a, 0, b'', b'')
        self.d._runner = runner
        worker = threading.Thread(target=lambda: self.transaction([self.event()]))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.transaction([self.event()], 'other'), 503)
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(self.transaction([self.event()], 'other'), 200)

    def test_outbound_journal_contains_ids_and_outcomes_not_message_body(self):
        self.d.engine_send = lambda *a: True
        self.transaction([self.event()])
        row = self.d.DB.execute('SELECT * FROM outbound_event').fetchone()
        self.assertNotIn('hello', row)

    def test_sender_room_and_cross_room_reaction_guards_remain(self):
        self.d.engine_send = lambda *a: self.fail('untrusted dispatch')
        ev = self.event('$wrong_sender')
        ev['sender'] = '@stranger:test'
        self.assertEqual(self.transaction([ev]), 200)
        ev = self.event('$wrong_room')
        ev['room_id'] = '!unknown:test'
        self.assertEqual(self.transaction([ev], 'second'), 200)
        self.d.event_map_put('otherchat', 'native_message', '$target', '@contact:test', '')
        ev = self.event('$reaction')
        ev['type'] = 'm.reaction'
        ev['content'] = {'m.relates_to': {'rel_type': 'm.annotation', 'event_id': '$target', 'key': '❤️'}}
        self.assertEqual(self.transaction([ev], 'third'), 200)

    def test_non_send_events_are_filed_as_ignored_not_refused(self):
        """F0 (2026-10-03): a stranger's event, a management-room command and a
        state event are not sends. They used to land in the outbound journal as
        refused/ignored_or_invalid, so /health read "144 refused" with zero real
        send failures. They are terminal ("ignored") and counted apart."""
        self.d.engine_send = lambda *a: self.fail('untrusted dispatch')
        ev = self.event('$stranger')
        ev['sender'] = '@stranger:test'
        self.assertEqual(self.transaction([ev]), 200)
        self.assertEqual(self.d.outbound_get('$stranger'), ('ignored', 'not_a_send'))
        state_ev = self.event('$state')
        state_ev['type'] = 'com.beepa.timestamp_correction'
        self.assertEqual(self.transaction([state_ev], 'second'), 200)
        self.assertEqual(self.d.outbound_get('$state'), ('ignored', 'not_a_send'))
        health = self.d.delivery_status()
        self.assertEqual(health['outbound'].get('ignored'), 2)
        self.assertNotIn('refused', health['outbound'])
        # terminal: a replay never re-enters the handler
        self.assertEqual(self.transaction([ev], 'third'), 200)

    def test_health_state_is_counts_only_and_bot_owned(self):
        """F0: /health is unreachable from the app (CSP), so the daemon publishes
        the same counters as com.jkali.imessage_health STATE in its own
        management room, as the bot. Counts and timestamps only; no bodies,
        handles or room ids; throttled; a failed PUT never raises."""
        puts = []
        self.d.meta_set('mgmt_room', '!mgmt:test')
        self.d.mx = lambda method, path, body=None, user=None, **k: puts.append((method, path, body, user)) or {}
        self.d.publish_health_state(force=True)
        self.assertEqual(len(puts), 1)
        method, path, body, user = puts[0]
        self.assertEqual((method, user), ('PUT', '@imessagebot:test'))
        self.assertTrue(path.endswith('/state/com.jkali.imessage_health/'))
        self.assertEqual(set(body) - {'outbound', 'inbound_pending', 'inbound_refused_components', 'last_outbound_ts',
                                      'inbound_retryable', 'inbound_source_unavailable', 'inbound_attachment_unavailable',
                                      'inbound_deferred', 'poll_failed_chats',
                                      'last_inbound_ts', 'chats_mapped', 'poll_ok', 'poll_error', 'updated_at'}, set())
        flat = json.dumps(body)
        self.assertNotIn('!portal', flat); self.assertNotIn('@', flat); self.assertNotIn('hello', flat)
        self.d.publish_health_state()               # unchanged + inside 30s -> no second write
        self.assertEqual(len(puts), 1)
        self.d.mx = lambda *a, **k: (_ for _ in ()).throw(OSError('down'))
        self.d.publish_health_state(force=True)     # must not raise

    def test_rate_cap_survives_restart(self):
        self.assertTrue(self.d.rate_ok('chat'))
        self.d.initialize(self.config, state_dir=self.tmp.name)
        self.assertFalse(self.d.rate_ok('chat'))

    def test_portal_link_failure_preserves_allocated_room(self):
        self.d.ensure_space = lambda: '!space:test'
        created, links = [], []
        self.d.create_or_recover_room = lambda *a: created.append(a) or '!new:test'
        def matrix(*args, **kwargs):
            links.append(args)
            if len(links) == 1:
                raise OSError('space link unavailable')
            return {}
        self.d.mx = matrix
        with self.assertRaises(OSError):
            self.real_ensure_portal('newchat', 'Contact', False)
        self.assertEqual(self.d.room_for_chat('newchat'), '!new:test')
        self.assertEqual(self.real_ensure_portal('newchat', 'Contact', False), '!new:test')
        self.assertEqual(len(created), 1)
        self.assertEqual(len(links), 2)

    def test_lost_room_creation_response_recovers_verified_alias(self):
        def matrix(method, path, body=None, **kwargs):
            if method == 'POST':
                raise OSError('accepted but response lost')
            if '/directory/' in path:
                return {'room_id': '!created:test'}
            return [{'type': 'm.room.create', 'sender': '@imessagebot:test', 'content': {}}]
        self.d.mx = matrix
        self.assertEqual(self.d.create_or_recover_room({'name': 'Contact'}, 'portal:test'), '!created:test')
        self.d.mx = lambda method, path, body=None, **k: (
            (_ for _ in ()).throw(OSError('collision')) if method == 'POST' else
            {'room_id': '!spoof:test'} if '/directory/' in path else
            [{'type': 'm.room.create', 'sender': '@stranger:test', 'content': {}}])
        with self.assertRaises(ValueError):
            self.d.create_or_recover_room({'name': 'Contact'}, 'portal:test')

    def test_attachment_path_refusal_and_missing_file_are_distinct(self):
        self.d.mx = lambda *a, **k: {'event_id': '$text'}
        outside = {'srcURL': 'asset://test/' + b'/untrusted/location'.hex()}
        missing = {'srcURL': 'asset://test/' + str(Path(self.tmp.name) / 'missing').encode().hex()}
        self.d._relay_message('chat', '!portal:test', '', False, self.message(attachments=[outside]))
        self.assertEqual(self.d.component_get('!portal:test', 'message1', 'attachment:0')[1], 'refused_path')
        other = dict(self.message(attachments=[missing]), id='missingfile')
        with self.assertRaises(OSError):
            self.d._relay_message('chat', '!portal:test', '', False, other)
        self.assertIsNone(self.d.component_get('!portal:test', 'missingfile', 'attachment:0'))

    def test_native_file_attachment_recovers_refusal_without_duplicate(self):
        path = Path(self.tmp.name) / 'native picture.png'
        path.write_bytes(b'fixture')
        attachment = {'id': 'file1', 'srcURL': path.as_uri()}
        message = dict(self.message(attachments=[attachment]), text='', timestamp=1789432828000)
        self.d.component_put('!portal:test', 'message1', 'attachment:file1', '', 'refused_invalid_path')
        calls = []
        self.d.upload_media = lambda *a: 'mxc://test/image'
        self.d.mx = lambda method, url, content, **kw: calls.append(content) or {'event_id': '$image'}
        self.d._relay_message('chat', '!portal:test', '', False, message)
        self.d._relay_message('chat', '!portal:test', '', False, message)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['com.jkali.origin_ts'], message['timestamp'])
        self.assertEqual(self.d.component_get('!portal:test', 'message1', 'attachment:file1'), ('$image', 'confirmed'))

    def test_native_file_urls_keep_path_boundaries(self):
        for url in ('file://remote/tmp/picture', 'file:relative', 'file:///tmp/a%00b', 'file:///tmp/a?query'):
            self.assertIsNone(self.d.decode_asset_url(url))
        outside = Path(self.tmp.name) / 'outside-link'
        outside.symlink_to('/etc/hosts')
        self.assertFalse(self.d.safe_engine_path(self.d.decode_asset_url(outside.as_uri())))

    def test_zero_exit_does_not_claim_recipient_delivery(self):
        self.d._runner = lambda *a, **k: subprocess.CompletedProcess(a, 0, b'', b'')
        outcome = self.d.engine_send('chat', 'fixture')
        self.assertEqual(outcome.state, 'confirmed')
        self.assertEqual(outcome.reason, 'engine_accepted')
        self.assertFalse(outcome.delivered)

    def test_structured_error_even_with_zero_exit_is_ambiguous(self):
        self.d._runner = lambda *a, **k: subprocess.CompletedProcess(a, 0, b'{"success":false}', b'')
        outcome = self.d.engine_send('chat', 'fixture')
        self.assertEqual(outcome.state, 'ambiguous')

    def test_long_delayed_transaction_receipts_are_not_expired(self):
        self.d.txn_mark('old')
        self.d.DB.execute('UPDATE txns SET ts=1 WHERE txn_id=?', ('old',))
        self.d.DB.commit()
        self.d.txn_mark('new')
        self.assertTrue(self.d.txn_seen('old'))

    def test_negative_content_length_is_refused_before_read(self):
        handler = object.__new__(self.d.Handler)
        handler.path = '/_matrix/app/v1/transactions/bad'
        handler.headers = {'Host': '127.0.0.1:29350', 'Authorization': 'Bearer fake-hs', 'Content-Length': '-1'}
        handler.rfile = None
        replies = []
        handler._reply = lambda code, body: replies.append(code)
        handler.do_PUT()
        self.assertEqual(replies, [400])

    def read_chat(self, unread=2, marked=False, message='latest'):
        return dict(id='chat', unreadCount=unread, isMarkedUnread=marked,
                    isUnread=unread > 0 or marked, timestamp=1800000000000,
                    lastReadMessageSortKey='previous', messages={'items': [dict(id=message, sortKey='1', timestamp=1800000000000)]})

    def read_event(self, chat, action='read', eid='$read'):
        return dict(event_id=eid, sender='@owner:test', room_id='!portal:test',
                    type=self.d.NATIVE_READ_REQUEST, origin_server_ts=1800000000000,
                    content=dict(schema=1, command_id=eid[1:], action=action,
                                 expected_revision=self.d.native_read_snapshot(chat)['revision'], expires_at=1800000120000))

    def test_native_poll_cannot_overwrite_a_newer_read_command(self):
        def chats(*args, **kwargs):
            self.d._native_read_generation[0] += 1  # command finished during read
            return {'items': [self.read_chat(4)]}
        self.d.cli_json = chats
        self.d.sync_portal_name = lambda *a: None
        self.d.handle_chat_delta = lambda *a: True
        writes = []
        self.d.publish_native_read_state = lambda *a: writes.append(a) or True
        self.d.poll_once()
        self.assertEqual(writes, [])

    def test_native_read_cli_void_output_is_accepted_but_needs_observation(self):
        self.d._runner = lambda *a, **k: subprocess.CompletedProcess(a, 0, b'[1] ok\nExiting...\n', b'')
        self.assertIsNone(self.d.cli_read_change('read', 'chat'))
        calls = []
        self.d._runner = lambda *a, **k: calls.append(a[0]) or subprocess.CompletedProcess(a, 0, b'', b'')
        self.d.cli_read_change('read', 'chat', marked_unread=True)
        self.assertEqual(calls[-1][-2:], ['select-chat', 'chat'])
        self.d.cli_read_change('unread', 'chat', marked_unread=True)
        self.assertEqual(calls[-1][-2:], ['mark-unread', 'chat'])
        with self.assertRaises(ValueError): self.d.cli_read_change('send', 'chat')

    def test_native_unread_projection_and_manual_marker(self):
        self.assertEqual(self.d.native_read_snapshot(self.read_chat())['unread_count'], 2)
        self.assertEqual(self.d.native_read_snapshot(self.read_chat(0, True))['unread_count'], 1)
        self.assertEqual(self.d.native_read_snapshot(self.read_chat(0))['unread_count'], 0)
        for bad in [None, {}, dict(self.read_chat(), unreadCount=True), dict(self.read_chat(), isUnread=None)]:
            self.assertIsNone(self.d.native_read_snapshot(bad))

    def test_native_read_and_unread_confirm_without_outgoing_receipts(self):
        chat = self.read_chat()
        calls, writes = [], []
        def cli(command, *args, **kw):
            calls.append(command)
            if command == 'mark-read': chat.update(unreadCount=0, isUnread=False, isMarkedUnread=False)
            if command == 'mark-unread': chat.update(isUnread=True, isMarkedUnread=True)
            return chat if command == 'chat' else True
        self.d.cli_json = cli
        self.d.cli_read_change = lambda action, chat, **kw: cli('mark-'+action, chat)
        self.d.mx = lambda *a, **k: writes.append(a) or {}
        for action in ['read', 'unread']:
            ev = self.read_event(chat, action, '$'+action)
            self.assertTrue(self.d.process_outbound_event(ev))
            self.assertTrue(self.d.process_outbound_event(ev))
            self.assertEqual(calls.count('mark-'+action), 1)
            self.assertEqual(writes[-1][2]['last_command'], {'id': action, 'status': 'applied'})
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM native_receipt').fetchone()[0], 0)
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM outbound_event').fetchone()[0], 0)
        self.assertTrue(writes[-1][2]['marked_unread'])

    def test_native_read_stale_tail_and_expired_intents_do_not_mutate(self):
        chat = self.read_chat()
        ev = self.read_event(chat)
        commands = []
        self.d.cli_json = lambda cmd, *a, **k: commands.append(cmd) or self.read_chat(message='new-message')
        self.d.mx = lambda *a, **k: {}
        self.assertTrue(self.d.process_outbound_event(ev))
        self.assertNotIn('mark-read', commands)
        self.assertEqual(self.d.DB.execute('SELECT status FROM native_read_command').fetchone()[0], 'changed')
        ev = self.read_event(chat, eid='$expired'); ev['content']['expires_at'] = 1
        self.assertTrue(self.d.process_outbound_event(ev))
        self.assertNotIn('mark-read', commands)

    def test_native_read_auth_and_portal_gates(self):
        for change in [{'sender': '@attacker:test'}, {'room_id': '!other:test'}, {'state_key': ''}]:
            ev = dict(self.read_event(self.read_chat()), **change)
            self.assertTrue(self.d.process_outbound_event(ev))
        self.assertEqual(self.d.DB.execute('SELECT count(*) FROM native_read_command').fetchone()[0], 0)

    def test_native_read_unknown_result_is_not_replayed(self):
        chat = self.read_chat(); ev = self.read_event(chat)
        commands = []
        def cli(cmd, *a, **k):
            commands.append(cmd)
            if cmd == 'mark-read': raise TimeoutError('lost native response')
            return chat
        self.d.cli_json = cli; self.d.mx = lambda *a, **k: {}
        self.d.cli_read_change = lambda action, chat, **kw: cli('mark-'+action, chat)
        self.d.process_outbound_event(ev)
        self.d.process_outbound_event(ev)
        self.assertEqual(commands.count('mark-read'), 1)
        self.assertEqual(self.d.DB.execute('SELECT status FROM native_read_command').fetchone()[0], 'unconfirmed')

    def test_native_read_publication_failure_recovers_on_poll_without_mutation(self):
        chat = self.read_chat(0)
        self.d.mx = lambda *a, **k: (_ for _ in ()).throw(OSError('offline'))
        with self.assertRaises(OSError): self.d.publish_native_read_state(chat)
        writes = []; self.d.mx = lambda *a, **k: writes.append(a) or {}
        self.d.publish_native_read_state(chat); self.d.publish_native_read_state(chat)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][2]['unread_count'], 0)



if __name__ == '__main__':
    unittest.main()
