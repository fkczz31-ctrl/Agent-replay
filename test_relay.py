import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from relay import VERSION, Relay, atomic, observed_state, query, connect, latest, threads, queued_count, resume_via_desktop, resume_usage_limited_goal, observe_goal_continuation, resolve_cli, stale_blocked_evidence, resume_stale_blocked_goal


class CLIPathTests(unittest.TestCase):
    def test_resolves_updated_app_and_falls_back_after_layout_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / 'old'; new = root / 'new'
            old.write_text('old'); old.chmod(0o755)
            candidates = [new, old]
            self.assertEqual(resolve_cli(candidates), str(old))
            new.write_text('new'); new.chmod(0o755)
            old.unlink()
            self.assertEqual(resolve_cli(candidates), str(new))

    def test_unusable_candidates_fail_with_actionable_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inert = root / 'not-executable'; inert.write_text('text'); inert.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, '未找到可执行的 Codex'):
                resolve_cli([root / 'missing', root, inert])


class RecoveryTests(unittest.TestCase):
    def test_goal_api_only_activates_usage_limited_goal(self):
        goal = {'status': 'usageLimited', 'objective': 'Finish', 'tokenBudget': 200}
        active = {**goal, 'status': 'active'}
        client = unittest.mock.MagicMock()
        client.call.side_effect = [{'goal': goal}, {'goal': active}, {'goal': active}]
        with patch('relay.AppServer') as server:
            server.return_value.__enter__.return_value = client
            self.assertEqual(resume_usage_limited_goal('test', 'Finish')[0], 'resumed')
        self.assertEqual(client.call.call_args_list[1].args,
                         ('thread/goal/set', {'threadId': 'test', 'status': 'active'}))

    def test_goal_api_preserves_user_pause(self):
        client = unittest.mock.MagicMock()
        client.call.return_value = {'goal': {'status': 'paused', 'objective': 'Finish'}}
        with patch('relay.AppServer') as server:
            server.return_value.__enter__.return_value = client
            self.assertEqual(resume_usage_limited_goal('test', 'Finish')[0], 'skipped')
        self.assertEqual(client.call.call_count, 1)

    def test_goal_api_preserves_replaced_objective(self):
        client = unittest.mock.MagicMock()
        client.call.return_value = {'goal': {'status': 'usageLimited', 'objective': 'New objective'}}
        with patch('relay.AppServer') as server:
            server.return_value.__enter__.return_value = client
            self.assertEqual(resume_usage_limited_goal('test', 'Old objective')[0], 'skipped')
        self.assertEqual(client.call.call_count, 1)

    def test_goal_observer_opens_task_without_queueing_message(self):
        snapshots = [
            {'turn': {'turn_id': 'old', 'status': 'failed'}, 'queued': False, 'goal': {'status': 'active'}},
            {'turn': {'turn_id': 'new', 'status': 'inProgress'}, 'queued': False, 'goal': {'status': 'active'}},
        ]
        class Result:
            returncode = 0
            stderr = stdout = ''
        with patch('relay.subprocess.run', return_value=Result()) as run, patch('relay.time.sleep'):
            outcome, detail = observe_goal_continuation('test', 'old', 'failed', lambda sid: snapshots.pop(0))
        self.assertEqual(outcome, 'goal_recovered')
        self.assertIn('new', detail)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ['/usr/bin/open', 'codex://threads/test'])

    def test_goal_observer_reports_active_without_new_turn(self):
        class Result:
            returncode = 0
            stderr = stdout = ''
        snap = {'turn': {'turn_id': 'old', 'status': 'failed'}, 'queued': False,
                'goal': {'status': 'active'}}
        with patch('relay.subprocess.run', return_value=Result()) as run, patch('relay.time.sleep'):
            outcome, detail = observe_goal_continuation('test', 'old', 'failed', lambda sid: snap)
        self.assertEqual(outcome, 'active_but_not_continuing')
        self.assertIn('单次唤醒', detail)
        self.assertEqual(run.call_count, 1)

    def test_recent_interrupted_record_is_not_called_idle(self):
        state = observed_state({'updated_at': 1000},
            {'status': 'interrupted', 'started_at': 900, 'completed_at': None}, now=1100)
        self.assertIn('状态待同步', state)
    def test_desktop_resume_requires_new_turn_and_empty_queue(self):
        snapshots = [
            {'turn': {'turn_id': 'failed', 'status': 'failed', 'error_json': '{"codexErrorInfo":"usageLimitExceeded"}'}, 'queued': False},
            {'turn': {'turn_id': 'failed', 'status': 'failed'}, 'queued': True},
            {'turn': {'turn_id': 'new', 'status': 'inProgress'}, 'queued': False},
        ]
        class Result:
            returncode = 0
            stdout = 'Queued'
            stderr = ''
        with patch('relay.live_snapshot', side_effect=snapshots), patch('relay.subprocess.run', return_value=Result()) as run, patch('relay.time.sleep'):
            outcome, detail = resume_via_desktop('test', '继续')
        self.assertEqual(outcome, 'started')
        self.assertIn('new', detail)
        self.assertEqual(run.call_count, 2)
        self.assertIn('codex://threads/test', run.call_args_list[1].args[0])

    def test_desktop_open_failure_is_unknown(self):
        class Result:
            def __init__(self, code):
                self.returncode, self.stdout, self.stderr = code, '', 'not available'
        before = {'turn': {'turn_id': 'failed', 'status': 'failed', 'error_json': '{"codexErrorInfo":"usageLimitExceeded"}'}, 'queued': False}
        with patch('relay.live_snapshot', return_value=before), patch('relay.subprocess.run', side_effect=[Result(0), Result(1)]):
            outcome, detail = resume_via_desktop('test', '继续')
        self.assertEqual(outcome, 'unknown')
        self.assertIn('无法打开', detail)
    def test_stale_running_state_is_uncertain(self):
        self.assertTrue(observed_state({'updated_at': 1}, {'status': 'inProgress', 'started_at': 1}, now=30000).startswith('待核实'))

    def test_transient_open_failure_retries(self):
        calls = []
        def flaky(path):
            calls.append(path)
            if len(calls) == 1:
                raise sqlite3.OperationalError('unable to open database file')
            return connect(path)
        with patch('relay.connect', side_effect=flaky):
            rows = query(self.home / 'state_5.sqlite', 'select id from threads')
        self.assertEqual(rows[0]['id'], 'test')
        self.assertEqual(len(calls), 2)

    def test_persistent_db_error_exposes_path_and_blocks_send(self):
        self.turn(1)
        with patch('relay.connect', side_effect=sqlite3.OperationalError('unable to open database file')), patch('relay.time.sleep'):
            self.r.tick()
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['health'], 'error')
        self.assertIn('state_5.sqlite', status['message'])
        self.assertEqual(self.sent, [])
    def setUp(self):
        self.cli_patch = patch('relay.resolve_cli', return_value='/test/codex')
        self.cli_patch.start()
        self.addCleanup(self.cli_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        with sqlite3.connect(self.home / 'queue_1.sqlite') as c:
            c.execute('CREATE TABLE queued_items(thread_id)')
        with sqlite3.connect(self.home / 'state_5.sqlite') as c:
            c.execute('CREATE TABLE threads(id,name,cwd,source,archived,updated_at)')
            c.execute("INSERT INTO threads VALUES ('test','Test','/tmp','cli',0,1)")
        with sqlite3.connect(self.home / 'thread_history_1.sqlite') as c:
            c.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at)')
        self.sent = []
        self.goal = None
        self.goal_calls = []
        self.quota = {'primary': {'usedPercent': 10}, 'secondary': {'usedPercent': 20}}
        self.r = Relay(self.root / 'data', self.home, lambda: self.quota, self.send,
                       self.snapshot, self.resume_goal, self.observe_goal)
        self.r.save_config({'enabled': True, 'selected': ['test'], 'message': '继续'})

    def tearDown(self):
        self.tmp.cleanup()

    def test_existing_queue_blocks_new_send(self):
        self.turn(1)
        with sqlite3.connect(self.home / 'queue_1.sqlite') as c:
            c.execute("INSERT INTO queued_items VALUES ('test')")
        self.r.tick()
        self.assertEqual(self.sent, [])
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['health'], 'attention')
        self.assertIn('已有指令', status['targets'][0]['state'])

    def send(self, sid, message):
        self.sent.append((sid, message))
        return 'queued', 'accepted'

    def resume_goal(self, sid, objective):
        self.goal_calls.append((sid, objective))
        self.goal['status'] = 'active'
        return 'resumed', '目标已恢复为活动'

    def observe_goal(self, sid, prior_id, prior_status, snapshot):
        return 'active_but_not_continuing', '目标活动，但尚无新轮次'

    def snapshot(self, sid):
        t = next((x for x in threads(self.home) if x['id'] == sid), None)
        if t is None:
            return None
        return {'thread': t, 'turn': latest(sid, self.home),
                'queued': bool(queued_count(sid, self.home)), 'goal': self.goal,
                'subagent': False}

    def turn(self, n, status='failed', error='usageLimitExceeded'):
        with sqlite3.connect(self.home / 'thread_history_1.sqlite') as c:
            c.execute('INSERT INTO thread_turns VALUES (?,?,?,?,?)', ('test', str(n), status, json.dumps({'codexErrorInfo': error}), n))

    def test_recovered_before_start_and_persistent_dedup(self):
        self.turn(1)
        self.r.tick()
        self.assertEqual(json.loads((self.r.data / 'status.json').read_text())['version'], VERSION)
        self.r.tick()
        Relay(self.r.data, self.home, lambda: self.quota, self.send, self.snapshot).tick()
        self.assertEqual(len(self.sent), 1)

    def test_new_limit_event_can_resume_again(self):
        self.turn(1)
        self.r.tick()
        self.turn(2, 'completed', '')
        self.r.tick()
        self.turn(3)
        self.r.tick()
        self.assertEqual(len(self.sent), 2)

    def test_manual_resume_supersedes_old_failure(self):
        self.turn(1)
        self.turn(2, 'inProgress', '')
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_resumes_without_sending_continue_and_confirms_new_turn(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'tokenBudget': None}
        self.turn(1)
        def observed(sid, prior_id, prior_status, snapshot):
            self.turn(2, 'inProgress', '')
            return 'goal_recovered', 'new turn'
        self.r.goal_observer = observed
        self.r.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.goal_calls, [('test', 'Finish')])
        self.assertEqual(self.goal['status'], 'active')
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['targets'][0]['goal_status'], 'active')
        self.assertEqual(status['targets'][0]['state'], 'goal_recovered')

    def test_pause_during_quota_read_prevents_goal_resume(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish'}
        self.turn(1)
        def quota():
            c = self.r.config()
            c['enabled'] = False
            self.r.save_config(c)
            return self.quota
        self.r.quota = quota
        self.r.tick()
        self.assertEqual(self.goal_calls, [])

    def test_goal_resumes_after_manual_continue_without_extra_message(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish'}
        self.turn(1)
        self.turn(2, 'inProgress', '')
        self.r.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.goal_calls, [('test', 'Finish')])

    def test_user_paused_goal_is_not_resumed(self):
        self.goal = {'status': 'paused', 'objective': 'Finish'}
        self.turn(1)
        self.r.tick()
        self.assertEqual(self.goal_calls, [])
        self.assertEqual(self.sent, [])

    def test_other_goal_states_never_send_continue(self):
        self.turn(1)
        for state in ('active', 'blocked', 'budgetLimited', 'complete'):
            self.goal = {'status': state, 'objective': 'Finish'}
            self.r.tick()
        self.assertEqual(self.goal_calls, [])
        self.assertEqual(self.sent, [])

    def test_goal_waits_until_quota_is_available(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish'}
        self.turn(1)
        self.turn(2, 'inProgress', '')
        self.quota['secondary']['usedPercent'] = 100
        self.r.tick()
        self.assertEqual(self.goal_calls, [])
        self.quota['secondary']['usedPercent'] = 20
        self.r.tick()
        self.assertEqual(self.goal_calls, [('test', 'Finish')])

    def test_queued_message_blocks_goal_resumption(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish'}
        self.turn(1)
        self.turn(2, 'inProgress', '')
        with sqlite3.connect(self.home / 'queue_1.sqlite') as c:
            c.execute("INSERT INTO queued_items VALUES ('test')")
        self.r.tick()
        self.assertEqual(self.goal_calls, [])

    def test_unknown_goal_result_is_visible(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish'}
        self.turn(1)
        self.turn(2, 'inProgress', '')
        self.r.goal_resumer = lambda sid, objective: ('unknown', 'timeout')
        self.r.tick()
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['health'], 'attention')
        self.assertIn('待核实', status['message'])
        self.r.tick()
        self.assertEqual(self.goal_calls, [])
        self.assertEqual(self.sent, [])

    def test_goal_status_change_during_quota_query_prevents_resume(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        def quota():
            self.goal['status'] = 'paused'
            return self.quota
        self.r.quota = quota
        self.r.tick()
        self.assertEqual(self.goal_calls, [])
        self.assertEqual(self.sent, [])

    def test_active_goal_without_continuation_is_visible_and_not_retried(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        self.r.tick()
        self.r.tick()
        self.assertEqual(self.goal_calls, [('test', 'Finish')])
        self.assertEqual(self.sent, [])
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['targets'][0]['state'], 'active_but_not_continuing')
        self.assertEqual(status['health'], 'attention')

    def test_later_native_turn_clears_active_without_continuation(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        self.r.tick()
        self.turn(2, 'inProgress', '')
        self.r.tick()
        records = json.loads((self.r.data / 'state.json').read_text())
        self.assertEqual(records['goal:test:1']['state'], 'goal_recovered')
        self.assertEqual(self.sent, [])

    def test_finished_original_turn_without_continuation_needs_attention(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1, 'inProgress', '')
        self.r.goal_observer = lambda *args: ('waiting_current_turn', 'still running')
        self.r.tick()
        with sqlite3.connect(self.home / 'thread_history_1.sqlite') as c:
            c.execute("UPDATE thread_turns SET status='completed' WHERE turn_id='1'")
        self.r.tick()
        records = json.loads((self.r.data / 'state.json').read_text())
        self.assertEqual(records['goal:test:1']['state'], 'active_but_not_continuing')
        self.assertEqual(self.sent, [])

    def test_next_goal_quota_cycle_has_new_identity(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        self.r.tick()
        self.goal.update(status='usageLimited', updatedAt=2)
        self.turn(2)
        self.r.tick()
        self.assertEqual(len(self.goal_calls), 2)
        self.assertEqual(self.sent, [])

    def prepare_goal_fallback(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        self.r.tick()
        path = self.r.data / 'state.json'
        records = json.loads(path.read_text())
        records['goal:test:1']['at'] -= 60
        atomic(path, records)

    def test_goal_fallback_sends_once_and_verifies_both_layers(self):
        self.prepare_goal_fallback()
        def started(sid, message):
            self.sent.append((sid, message))
            self.turn(2, 'inProgress', '')
            return 'started', 'new turn'
        self.r.sender = started
        self.r.tick()
        self.r.tick()
        self.assertEqual(self.sent, [('test', '继续')])
        self.assertEqual(self.goal_calls, [('test', 'Finish')])
        record = json.loads((self.r.data / 'state.json').read_text())['goal:test:1']
        self.assertEqual(record['state'], 'goal_woken')

    def test_goal_fallback_unknown_is_durable_and_not_repeated(self):
        self.prepare_goal_fallback()
        self.r.tick()
        self.r.tick()
        self.r.tick()
        self.assertEqual(len(self.sent), 1)
        records = json.loads((self.r.data / 'state.json').read_text())
        self.assertEqual(records['goal:test:1']['state'], 'fallback_unknown')
        self.assertIn('wake:test:1', records)

    def test_goal_fallback_waits_for_quota(self):
        self.prepare_goal_fallback()
        self.quota['primary']['usedPercent'] = 100
        self.r.tick()
        self.assertEqual(self.sent, [])
        self.quota['primary']['usedPercent'] = 10
        self.r.tick()
        self.assertEqual(len(self.sent), 1)

    def test_goal_fallback_respects_pause_and_terminal_states(self):
        self.prepare_goal_fallback()
        for state in ('paused', 'complete', 'blocked', 'budgetLimited'):
            self.goal['status'] = state
            self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_fallback_respects_pause_during_quota_query(self):
        self.prepare_goal_fallback()
        def quota():
            self.goal['status'] = 'paused'
            return self.quota
        self.r.quota = quota
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_fallback_skips_manual_resume_and_queued_input(self):
        self.prepare_goal_fallback()
        with sqlite3.connect(self.home / 'queue_1.sqlite') as c:
            c.execute("INSERT INTO queued_items VALUES ('test')")
        self.r.tick()
        self.assertEqual(self.sent, [])
        with sqlite3.connect(self.home / 'queue_1.sqlite') as c:
            c.execute('DELETE FROM queued_items')
        self.turn(2, 'inProgress', '')
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_fallback_crash_intent_prevents_duplicate(self):
        self.prepare_goal_fallback()
        path = self.r.data / 'state.json'
        records = json.loads(path.read_text())
        records['wake:test:1'] = {'state': 'sending', 'at': 1}
        atomic(path, records)
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_fallback_does_not_wake_an_exhausted_budget(self):
        self.prepare_goal_fallback()
        self.goal.update(tokenBudget=100, tokensUsed=100)
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_goal_fallback_started_without_new_turn_is_not_success(self):
        self.prepare_goal_fallback()
        self.r.sender = lambda *args: ('started', 'accepted')
        self.r.tick()
        record = json.loads((self.r.data / 'state.json').read_text())['goal:test:1']
        self.assertEqual(record['state'], 'fallback_unknown')

    def test_goal_fallback_delayed_turn_is_reconciled_without_second_send(self):
        self.prepare_goal_fallback()
        self.r.tick()
        self.turn(2, 'inProgress', '')
        self.r.tick()
        self.assertEqual(len(self.sent), 1)
        record = json.loads((self.r.data / 'state.json').read_text())['goal:test:1']
        self.assertEqual(record['state'], 'goal_woken')

    def test_goal_fallback_waits_through_observation_grace_period(self):
        self.goal = {'status': 'usageLimited', 'objective': 'Finish', 'updatedAt': 1}
        self.turn(1)
        self.r.tick()
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_new_quota_failure_can_have_its_own_single_fallback(self):
        self.prepare_goal_fallback()
        self.r.tick()
        self.goal.update(status='usageLimited', updatedAt=2)
        self.turn(2)
        self.r.tick()
        path = self.r.data / 'state.json'
        records = json.loads(path.read_text())
        records['goal:test:2']['at'] -= 60
        atomic(path, records)
        self.r.tick()
        self.r.tick()
        self.assertEqual(len(self.sent), 2)

    def test_desktop_sender_rechecks_user_pause_before_queueing(self):
        snap = {'turn': {'turn_id': 'old', 'status': 'failed', 'error_json': '{"codexErrorInfo":"usageLimitExceeded"}'},
                'queued': False, 'goal': {'status': 'paused'}}
        with patch('relay.live_snapshot', return_value=snap), patch('relay.subprocess.run') as run:
            self.assertEqual(resume_via_desktop('test', '继续')[0], 'skipped')
        run.assert_not_called()

    def test_completed_task_is_not_resumed(self):
        self.turn(1)
        self.turn(2, 'completed', '')
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_wait_for_both_windows_and_retry_quota(self):
        self.turn(1)
        self.quota['secondary']['usedPercent'] = 100
        self.r.tick()
        self.assertEqual(self.sent, [])
        self.quota['secondary']['usedPercent'] = 20
        self.r.tick()
        self.assertEqual(len(self.sent), 1)

    def test_missing_quota_never_sends(self):
        self.turn(1)
        self.quota = {}
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_query_error_retried_next_tick(self):
        self.turn(1)
        def fail():
            raise TimeoutError('offline')
        self.r.quota = fail
        self.r.tick()
        self.assertEqual(self.sent, [])
        self.r.quota = lambda: self.quota
        self.r.tick()
        self.assertEqual(len(self.sent), 1)

    def test_paused_or_unselected_or_archived_never_sends(self):
        self.turn(1)
        for config in [{'enabled': False, 'selected': ['test']}, {'enabled': True, 'selected': []}]:
            self.r.save_config({**config, 'message': '继续'})
            self.r.tick()
        self.r.save_config({'enabled': True, 'selected': ['test'], 'message': '继续'})
        with sqlite3.connect(self.home / 'state_5.sqlite') as c:
            c.execute('UPDATE threads SET archived=1')
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_manual_activity_during_quota_query(self):
        self.turn(1)
        def quota():
            self.turn(2, 'inProgress', '')
            return self.quota
        self.r.quota = quota
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_unknown_send_not_automatically_repeated(self):
        self.turn(1)
        def sender(sid, message):
            self.sent.append((sid, message))
            return 'unknown', 'timeout after possible acceptance'
        self.r.sender = sender
        self.r.tick()
        self.r.tick()
        self.assertEqual(len(self.sent), 1)

    def test_crash_intent_not_repeated(self):
        self.turn(1)
        atomic(self.r.data / 'state.json', {'test:1': {'state': 'sending'}})
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_error_text_cannot_trigger(self):
        self.turn(1, error='some text usageLimitExceeded example')
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_pause_during_quota_query(self):
        self.turn(1)
        def quota():
            c = self.r.config()
            c['enabled'] = False
            self.r.save_config(c)
            return self.quota
        self.r.quota = quota
        self.r.tick()
        self.assertEqual(self.sent, [])

    def test_corrupt_state_fails_closed(self):
        self.turn(1)
        (self.r.data / 'state.json').write_text('broken')
        self.r.tick()
        self.assertEqual(self.sent, [])


    def prepare_stale_block(self):
        self.goal = {'status': 'blocked', 'objective': 'Finish', 'updatedAt': 10}
        self.turn(20)
        original = self.r.snapshot
        def snapshot(sid):
            snap = original(sid)
            snap['stale_blocked'] = {'eligible': True, 'reason': 'authorized work after block',
                                     'turn_id': '20', 'goal_updated_at': 10}
            return snap
        self.r.snapshot = snapshot
        def unblock(sid, objective, updated, turn):
            self.goal_calls.append((sid, objective))
            self.assertEqual((updated, turn), (10, '20'))
            self.goal['status'] = 'active'
            return 'resumed', 'confirmed'
        self.r.blocked_resumer = unblock

    def test_stale_block_restores_then_single_wake_and_deduplicates(self):
        self.prepare_stale_block()
        self.r.tick()
        self.assertEqual(self.goal_calls, [('test', 'Finish')])
        self.assertEqual(self.sent, [])
        path = self.r.data / 'state.json'
        records = json.loads(path.read_text()); records['goal:test:10']['at'] -= 60
        atomic(path, records)
        def started(sid, message):
            self.sent.append((sid, message)); self.turn(21, 'inProgress', '')
            return 'started', 'new turn'
        self.r.sender = started
        self.r.tick(); self.r.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(json.loads(path.read_text())['goal:test:10']['state'], 'goal_woken')
        self.assertTrue(json.loads(path.read_text())['goal:test:10']['evidence']['eligible'])

    def test_stale_block_waits_for_account_quota(self):
        self.prepare_stale_block(); self.quota['secondary']['usedPercent'] = 100
        self.r.tick(); self.assertEqual(self.goal_calls, [])
        self.quota['secondary']['usedPercent'] = 20
        self.r.tick(); self.assertEqual(len(self.goal_calls), 1)

    def test_stale_block_rechecks_manual_pause_after_quota(self):
        self.prepare_stale_block()
        def quota():
            self.goal['status'] = 'paused'; return self.quota
        self.r.quota = quota; self.r.tick()
        self.assertEqual(self.goal_calls, []); self.assertEqual(self.sent, [])

    def test_stale_block_rechecks_removed_selection(self):
        self.prepare_stale_block()
        def quota():
            self.r.save_config({'enabled': True, 'selected': [], 'message': '继续'})
            return self.quota
        self.r.quota = quota; self.r.tick()
        self.assertEqual(self.goal_calls, [])

    def test_stale_block_rechecks_evidence_after_quota(self):
        self.prepare_stale_block()
        original = self.r.snapshot
        def quota():
            def changed(sid):
                snap = original(sid); snap['stale_blocked'] = {'eligible': False}; return snap
            self.r.snapshot = changed
            return self.quota
        self.r.quota = quota; self.r.tick()
        self.assertEqual(self.goal_calls, [])

    def test_real_block_is_visible_and_never_sends(self):
        self.goal = {'status': 'blocked', 'objective': 'Finish', 'updatedAt': 10}
        self.turn(20); self.r.tick()
        status = json.loads((self.r.data / 'status.json').read_text())
        self.assertEqual(status['health'], 'attention')
        self.assertIn('目标受阻，未续跑', status['targets'][0]['state'])
        self.assertEqual(self.sent, []); self.assertEqual(self.goal_calls, [])

    def test_unknown_stale_block_restore_is_not_repeated(self):
        self.prepare_stale_block()
        calls = []
        self.r.blocked_resumer = lambda *args: (calls.append(args) or ('unknown', 'timeout'))
        self.r.tick(); self.r.tick()
        self.assertEqual(len(calls), 1); self.assertEqual(self.sent, [])


class StaleBlockedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.goal = {'status': 'blocked', 'objective': 'Finish', 'updatedAt': 10}
        self.user = {'type': 'userMessage', 'id': 'human', 'clientId': 'human-client',
                     'content': [{'type': 'text', 'text': '继续'}]}
        self.tool = {'type': 'commandExecution', 'id': 'tool', 'status': 'completed', 'exitCode': 0}
        self.raw = {'id': 'quota', 'startedAt': 20, 'status': 'failed',
                    'error': {'codexErrorInfo': 'usageLimitExceeded'}, 'items': [self.user, self.tool]}

    def test_explicit_user_resume_and_executed_work_qualify(self):
        self.assertTrue(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_non_quota_failure_and_old_turn_do_not_qualify(self):
        self.raw['startedAt'] = 9
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])
        self.raw['startedAt'] = 20; self.raw['error'] = {'message': 'network failure, usageLimitExceeded example'}
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_automatic_message_and_status_question_do_not_qualify(self):
        self.user['clientId'] = None
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])
        self.user['clientId'] = 'human'; self.user['content'][0]['text'] = '现在怎么样'
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_unsuccessful_or_missing_tool_does_not_qualify(self):
        self.tool['exitCode'] = 1
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])
        self.raw['items'] = [self.user]
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_unanswered_question_prevents_resume(self):
        self.raw['items'].append({'type': 'agentMessage', 'id': 'question', 'questions': [{'title': 'Approve?'}]})
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_answered_question_and_approval_allow_resume(self):
        self.raw['items'] = [{'type': 'agentMessage', 'id': 'question', 'questions': [{'title': 'Approve?'}]},
            {**self.user, 'content': [{'type': 'text', 'text': '<send_user_message_question_reply>'+json.dumps([
                {'questionItemId': json.dumps(['request_user_input_async', 'question', 0]),
                 'answer': '允许正常重启微信'}])+'</send_user_message_question_reply>'}]}, self.tool]
        self.assertTrue(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_rejected_approval_and_manual_stop_do_not_qualify(self):
        self.user['content'][0]['text'] = '<send_user_message_question_reply>'+json.dumps([
            {'questionItemId': json.dumps(['request_user_input_async', 'question', 0]),
             'answer': '先不要重启'}])+'</send_user_message_question_reply>'
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])
        self.user['content'][0]['text'] = '继续'
        self.raw['items'].append({**self.user, 'content': [{'type': 'text', 'text': '暂停'}]})
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_final_reply_prevents_automatic_unblock(self):
        self.raw['items'].append({'type': 'agentMessage', 'text': 'Needs login', 'phase': 'final_answer'})
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_paused_goal_and_newer_block_do_not_qualify(self):
        self.goal['status'] = 'paused'
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])
        self.goal['status'] = 'blocked'; self.goal['updatedAt'] = 21
        self.assertFalse(stale_blocked_evidence(self.raw, self.goal)['eligible'])

    def test_api_rechecks_block_generation_before_setting_goal(self):
        proof = {'eligible': True}
        snap = {'subagent': False, 'queued': False, 'goal': self.goal,
                'stale_blocked': proof, 'turn': {'turn_id': 'quota'}}
        client = unittest.mock.MagicMock()
        client.call.return_value = {'goal': {**self.goal, 'updatedAt': 11}}
        with patch('relay.live_snapshot', return_value=snap), patch('relay.Relay.config', return_value={
            'enabled': True, 'selected': ['test']}), patch('relay.AppServer') as server:
            server.return_value.__enter__.return_value = client
            self.assertEqual(resume_stale_blocked_goal('test', 'Finish', 10, 'quota')[0], 'skipped')
        self.assertEqual(client.call.call_count, 1)

    def test_api_restores_and_verifies_without_changing_budget(self):
        self.goal.update(tokenBudget=100, tokensUsed=20)
        snap = {'subagent': False, 'queued': False, 'goal': self.goal,
                'stale_blocked': {'eligible': True}, 'turn': {'turn_id': 'quota'}}
        client = unittest.mock.MagicMock()
        client.call.side_effect = [{'goal': self.goal}, {}, {'goal': {**self.goal, 'status': 'active'}}]
        with patch('relay.live_snapshot', return_value=snap), patch('relay.Relay.config', return_value={
            'enabled': True, 'selected': ['test']}), patch('relay.AppServer') as server:
            server.return_value.__enter__.return_value = client
            self.assertEqual(resume_stale_blocked_goal('test', 'Finish', 10, 'quota')[0], 'resumed')
        self.assertEqual(client.call.call_args_list[1].args,
                         ('thread/goal/set', {'threadId': 'test', 'status': 'active'}))

    def test_api_exhausted_budget_never_sets_goal(self):
        self.goal.update(tokenBudget=100, tokensUsed=100)
        snap = {'subagent': False, 'queued': False, 'goal': self.goal,
                'stale_blocked': {'eligible': True}, 'turn': {'turn_id': 'quota'}}
        with patch('relay.live_snapshot', return_value=snap), patch('relay.Relay.config', return_value={
            'enabled': True, 'selected': ['test']}), patch('relay.AppServer') as server:
            self.assertEqual(resume_stale_blocked_goal('test', 'Finish', 10, 'quota')[0], 'skipped')
            server.assert_not_called()


if __name__ == '__main__':
    unittest.main()
