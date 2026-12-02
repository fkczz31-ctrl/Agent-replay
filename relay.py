#!/usr/bin/env python3
"""AgentRelay: local, selected-thread quota recovery. Python standard library only."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parent
VERSION = '2.8'
HOME = Path.home() / '.codex'
DATA = Path.home() / 'Library/Application Support/AgentRelay'
CLI_CANDIDATES = tuple(Path('/Applications') / app / relative
    for app in ('ChatGPT.app', 'Codex.app')
    for relative in ('Contents/Resources/codex-cli/bin/codex',
                     'Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex',
                     'Contents/Resources/codex'))


def resolve_cli(candidates=None):
    """Resolve an installed desktop CLI on every use, including after app updates."""
    for candidate in CLI_CANDIDATES if candidates is None else candidates:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise RuntimeError('未找到可执行的 Codex 程序，请确认 ChatGPT/Codex 已安装；应用可能正在更新')


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with open(tmp, 'w') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())  # Corrupt state must not reset deduplication.


def connect(path):
    c = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def query(path, sql, args=()):
    for attempt in range(3):
        c = None
        try:
            c = connect(path)
            return [dict(r) for r in c.execute(sql, args)]
        except sqlite3.OperationalError as e:
            if attempt == 2:
                raise RuntimeError('%s: %s; exists=%s readable=%s parent_searchable=%s' %
                    (path, e, path.exists(), os.access(path, os.R_OK), os.access(path.parent, os.X_OK))) from e
            time.sleep(0.3 * (attempt + 1))
        finally:
            if c is not None:
                c.close()


def threads(home=HOME):
    return [r for r in query(home / 'state_5.sqlite',
            "SELECT id, name, cwd, source, updated_at FROM threads WHERE archived=0 ORDER BY updated_at DESC")
            if 'subagent' not in (r['source'] or '')]


def display_name(t):
    return (t.get('name') or '').strip() or ('未命名对话 · ' + t['id'][:8])


def latest(sid, home=HOME):
    rows = query(home / 'thread_history_1.sqlite',
        'SELECT * FROM thread_turns WHERE thread_id=? ORDER BY started_at DESC, turn_id DESC LIMIT 1', (sid,))
    return rows[0] if rows else None


def queued_count(sid, home=HOME):
    return query(home / 'queue_1.sqlite',
        'SELECT COUNT(*) AS n FROM queued_items WHERE thread_id=?', (sid,))[0]['n']


class AppServer:
    def __enter__(self):
        self.process = subprocess.Popen([resolve_cli(), 'app-server'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.responses = queue.Queue()
        self.next_id = 1
        def reader():
            for line in self.process.stdout:
                try:
                    self.responses.put(json.loads(line))
                except ValueError:
                    continue
            self.responses.put(None)
        self.worker = threading.Thread(target=reader, daemon=True)
        self.worker.start()
        self.call('initialize', {'clientInfo': {'name': 'AgentRelay', 'version': VERSION},
            'capabilities': {'experimentalApi': True}})
        self.send({'method': 'initialized'})
        return self

    def __exit__(self, *_):
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.worker.join(timeout=2)
        self.process.stdin.close()
        self.process.stdout.close()

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + '\n')
        self.process.stdin.flush()

    def call(self, method, params=None, timeout=25):
        i = self.next_id
        self.next_id += 1
        self.send({'id': i, 'method': method, 'params': params or {}})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(method + ' 超时')
            try:
                value = self.responses.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(method + ' 超时')
            if value is None:
                raise RuntimeError(method + ' 连接提前关闭')
            if value.get('id') == i:
                if 'error' in value:
                    raise RuntimeError(method + ' 报错: ' + str(value['error'])[:250])
                return value.get('result', {})


def live_snapshot(sid):
    """Current paginated thread history and queue from Codex, not legacy SQLite history."""
    with AppServer() as client:
        meta = client.call('thread/read', {'threadId': sid, 'includeTurns': False})['thread']
        page = client.call('thread/turns/list', {'threadId': sid, 'limit': 1,
            'sortDirection': 'desc', 'itemsView': 'notLoaded'})
        queue_page = client.call('thread/queue/list', {'threadId': sid, 'limit': 1})
        goal = client.call('thread/goal/get', {'threadId': sid}).get('goal')
        evidence = None
        if goal and goal.get('status') == 'blocked' and turns_failed_after_goal(page, goal):
            full = client.call('thread/turns/list', {'threadId': sid, 'limit': 1,
                'sortDirection': 'desc', 'itemsView': 'full'})
            evidence = stale_blocked_evidence((full.get('data') or [{}])[0], goal)
    if meta.get('id') != sid:
        raise RuntimeError('thread/read 返回了不同任务')
    turns = page.get('data') or []
    turn = None
    if turns:
        raw = turns[0]
        turn = {'turn_id': raw['id'], 'status': raw['status'],
                'started_at': raw.get('startedAt'),
                'completed_at': raw.get('completedAt'),
                'error_json': json.dumps(raw.get('error') or {})}
    return {'thread': {'id': sid, 'name': meta.get('name'),
            'updated_at': meta.get('updatedAt') or 0},
            'turn': turn, 'queued': bool(queue_page.get('data')), 'goal': goal,
            'subagent': bool(meta.get('parentThreadId') or meta.get('agentRole') == 'subagent'),
            'stale_blocked': evidence}


def turns_failed_after_goal(page, goal):
    raw = (page.get('data') or [{}])[0]
    started, updated = raw.get('startedAt'), goal.get('updatedAt')
    return (isinstance(started, (int, float)) and isinstance(updated, (int, float))
            and started > updated and limited({'status': raw.get('status'),
                'error_json': json.dumps(raw.get('error') or {})}))


def stale_blocked_evidence(raw, goal):
    """A later human-authorized turn did useful work then hit quota; never infer from prose."""
    result = {'eligible': False, 'reason': '缺少用户在受阻后明确续跑及执行的证据'}
    if goal.get('status') != 'blocked' or not turns_failed_after_goal({'data': [raw]}, goal):
        return result
    pending, authorized, tool_id = set(), None, None
    for item in raw.get('items') or []:
        kind = item.get('type')
        if kind == 'userMessage':
            texts = [c.get('text', '') for c in item.get('content', []) if c.get('type') == 'text']
            for message in texts:
                message = message.strip()
                if message.startswith('<send_user_message_question_reply>'):
                    try:
                        replies = json.loads(message.split('>', 1)[1].split('</send_user_message_question_reply>', 1)[0])
                        for reply in replies:
                            identity = json.loads(reply['questionItemId'])
                            pending.discard((identity[1], identity[2]))
                            answer = reply.get('answer', '').strip()
                            if item.get('clientId') and answer.startswith(('允许', '同意', '已解锁', '已完成', '已开启')):
                                authorized = item.get('id')
                    except (ValueError, KeyError, IndexError, TypeError):
                        result['reason'] = '用户回复格式无法核验'
                        return result
                elif item.get('clientId') and message in ('继续', '继续执行', '继续任务', '继续工作', '继续推进'):
                    authorized = item.get('id')
                elif item.get('clientId') and message in ('暂停', '停止', '先暂停', '先停止', '不要继续'):
                    result['reason'] = '用户明确要求停止'
                    return result
        elif kind == 'agentMessage':
            questions = item.get('questions') or []
            if questions:
                pending.update((item.get('id'), n) for n in range(len(questions)))
            elif item.get('phase') == 'final_answer':
                result['reason'] = '续跑轮次已有最终答复，需核实停止原因'
                return result
        elif authorized and kind in ('commandExecution', 'mcpToolCall') and item.get('status') == 'completed':
            if kind != 'commandExecution' or item.get('exitCode') == 0:
                tool_id = item.get('id')
    if pending:
        result['reason'] = '仍有问题等待用户回答'
    elif authorized and tool_id:
        result.update(eligible=True, reason='用户在旧受阻后明确续跑，工具已执行，随后仅因额度失败',
                      user_message_id=authorized, tool_item_id=tool_id,
                      turn_id=raw.get('id'), goal_updated_at=goal.get('updatedAt'))
    return result


def resume_stale_blocked_goal(sid, objective, updated_at, prior_turn):
    """Recheck user evidence, queue, selected state and exact Goal generation before changing it."""
    snap = live_snapshot(sid)
    goal = (snap or {}).get('goal') or {}
    proof = (snap or {}).get('stale_blocked') or {}
    config = Relay().config()
    if (not config['enabled'] or sid not in config['selected'] or not snap or snap['subagent']
        or snap['queued'] or not proof.get('eligible') or goal.get('objective') != objective
        or goal.get('updatedAt') != updated_at or snap['turn']['turn_id'] != prior_turn):
        return 'skipped', '旧阻塞恢复条件已变化，未操作'
    budget, used = goal.get('tokenBudget'), goal.get('tokensUsed')
    if budget is not None and (not isinstance(budget, (int, float))
            or not isinstance(used, (int, float)) or used >= budget):
        return 'skipped', '目标预算不足，未恢复'
    with AppServer() as client:
        current = client.call('thread/goal/get', {'threadId': sid}).get('goal') or {}
        if (current.get('status') != 'blocked' or current.get('updatedAt') != updated_at
            or current.get('objective') != objective or current.get('tokenBudget') != budget):
            return 'skipped', '目标状态已变化，未恢复'
        client.call('thread/goal/set', {'threadId': sid, 'status': 'active'})
        verified = client.call('thread/goal/get', {'threadId': sid}).get('goal') or {}
    if (verified.get('status') != 'active' or verified.get('objective') != objective
        or verified.get('tokenBudget') != budget):
        return 'unknown', '旧阻塞目标恢复结果未获确认'
    return 'resumed', '已依据用户后续续跑证据恢复旧受阻目标'


def resume_usage_limited_goal(sid, objective):
    """Restore only Codex's quota-paused Goal, never a user-paused Goal."""
    with AppServer() as client:
        current = client.call('thread/goal/get', {'threadId': sid}).get('goal')
        if not current or current.get('status') != 'usageLimited':
            return 'skipped', '目标已变化或不再因额度暂停'
        if current.get('objective') != objective:
            return 'skipped', '目标内容已变化'
        updated = client.call('thread/goal/set', {'threadId': sid, 'status': 'active'}).get('goal')
        verified = client.call('thread/goal/get', {'threadId': sid}).get('goal')
    if not updated or not verified or verified.get('status') != 'active':
        return 'unknown', '目标恢复请求结果未获确认'
    if verified.get('objective') != objective or verified.get('tokenBudget') != current.get('tokenBudget'):
        return 'unknown', '目标属性变化，请人工核查'
    return 'resumed', '目标已恢复为活动'


def observed_state(thread, turn, now=None):
    now = time.time() if now is None else now
    if not turn:
        return '未知：无轮次记录'
    state = turn['status']
    if state == 'interrupted' and turn.get('completed_at') is None:
        updated = thread.get('updated_at') or 0
        if now - updated < 3600:
            return '最近仍有活动；Codex 当前状态待同步'
    if state in ('inProgress', 'queued', 'pending'):
        last = max(thread.get('updated_at') or 0, turn.get('started_at') or 0)
        if now - last > 6 * 3600:
            return '待核实：执行中记录超过 6 小时未更新'
        return '本地记录：执行中（不代表实时连接）'
    if limited(turn):
        return '因额度限制暂停'
    return {'completed': '本轮已完成', 'failed': '其他错误，需手动处理',
            'interrupted': '已中断，不属于额度暂停'}.get(state, '本地状态：' + state)


def limited(turn):
    if not turn or turn['status'] != 'failed':
        return False
    try:
        error = json.loads(turn['error_json'] or '{}')
    except ValueError:
        return False
    # Only structured error values, never arbitrary text containing the keyword.
    def check(x):
        if isinstance(x, str):
            return x in ('usageLimitExceeded', 'usage_limit_exceeded')
        if isinstance(x, dict):
            return any(check(v) for v in x.values())
        if isinstance(x, list):
            return any(check(v) for v in x)
        return False
    return check(error)


def live_quota():
    with AppServer() as client:
        result = client.call('account/rateLimits/read')
    buckets = result.get('rateLimitsByLimitId')
    if buckets is not None:
        if not isinstance(buckets, dict) or 'codex' not in buckets:
            raise RuntimeError('未找到 codex 额度桶，暂停发送')
        return buckets['codex']
    return result['rateLimits']


def available(q):
    if q.get('spendControlReached') or q.get('individualLimit') is not None:
        return False
    if q.get('rateLimitReachedType') not in (None, 'none'):
        return False
    # Fresh server confirmation required for both windows. Time passing is insufficient.
    for name in ('primary', 'secondary'):
        pct = (q.get(name) or {}).get('usedPercent')
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct < 100:
            return False
    return True


def enqueue(sid, message):
    try:
        p = subprocess.run([resolve_cli(), 'queue', '--thread', sid, '--message', message],
                           capture_output=True, text=True, timeout=45)
    except (subprocess.TimeoutExpired, OSError) as e:
        return 'unknown', str(e)[:180]
    if p.returncode == 0:
        return 'queued', (p.stdout or 'CLI accepted queue request')[:250]
    # A nonzero return can occur after server acceptance: never blindly duplicate.
    return 'unknown', (p.stderr or p.stdout or 'queue failed')[:250]


def resume_via_desktop(sid, message):
    """Queue for the desktop writer, open its thread, verify a new turn appears."""
    try:
        before_snapshot = live_snapshot(sid)
        before = before_snapshot['turn']
        before_goal = before_snapshot.get('goal')
        if (before_snapshot['queued'] or not limited(before)
            or (before_goal and before_goal.get('status') != 'active')):
            return 'skipped', '任务、目标或队列已变化，未发送'
        prior_id = before['turn_id'] if before else None
        result = subprocess.run([resolve_cli(), 'queue', '--thread', sid, '--message', message],
            capture_output=True, text=True, timeout=45)
        if result.returncode != 0:
            return 'unknown', (result.stderr or result.stdout or '入队失败')[:250]
        opened = subprocess.run(['/usr/bin/open', 'codex://threads/' + sid],
            capture_output=True, text=True, timeout=15)
        if opened.returncode != 0:
            return 'unknown', '已入队，但无法打开任务: ' + (opened.stderr or opened.stdout)[:200]
        for _ in range(20):
            current = live_snapshot(sid)
            turn = current['turn']
            if turn and turn['turn_id'] != prior_id and not current['queued']:
                return 'started', 'Codex 新轮次 ' + turn['turn_id'] + '，状态 ' + turn['status']
            time.sleep(3)
        return 'unknown', '已入队并打开任务，但 60 秒内未确认新轮次；不会重复发送'
    except Exception as e:
        return 'unknown', str(e)[:250]


def observe_goal_continuation(sid, prior_id, prior_status, snapshot):
    """Wake the desktop owner and look for a native continuation, without queuing text."""
    try:
        opened = subprocess.run(['/usr/bin/open', 'codex://threads/' + sid],
            capture_output=True, text=True, timeout=15)
        if opened.returncode != 0:
            return 'unknown', '目标已激活，但无法打开任务: ' + (opened.stderr or opened.stdout)[:200]
        if prior_status in ('inProgress', 'queued', 'pending'):
            return 'waiting_current_turn', '目标已激活；原轮次仍在执行，等待它结束'
        for _ in range(12):
            current = snapshot(sid)
            goal = current.get('goal') or {}
            if goal.get('status') != 'active':
                return 'unknown', '观察期间目标状态变为 ' + str(goal.get('status'))
            turn = current.get('turn')
            if turn and turn['turn_id'] != prior_id and not current['queued']:
                return 'goal_recovered', '已观察到新轮次 ' + turn['turn_id'] + '，状态 ' + turn['status']
            time.sleep(3)
        return 'active_but_not_continuing', '目标已激活，36 秒内未观察到新轮次；后续巡检检查单次唤醒条件'
    except Exception as e:
        return 'unknown', str(e)[:250]


class Relay:
    def __init__(self, data=DATA, home=HOME, quota=live_quota, sender=resume_via_desktop,
                 snapshot=live_snapshot, goal_resumer=resume_usage_limited_goal,
                 goal_observer=observe_goal_continuation, blocked_resumer=resume_stale_blocked_goal):
        self.data, self.home, self.quota, self.sender, self.snapshot = data, home, quota, sender, snapshot
        self.goal_resumer = goal_resumer
        self.goal_observer = goal_observer
        self.blocked_resumer = blocked_resumer
        data.mkdir(parents=True, exist_ok=True)

    def config(self):
        return read(self.data / 'config.json', {'enabled': False, 'selected': [], 'message': '继续'})

    def save_config(self, c):
        atomic(self.data / 'config.json', c)

    def log(self, event, **fields):
        with open(self.data / 'events.jsonl', 'a') as f:
            f.write(json.dumps({'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'event': event, **fields}, ensure_ascii=False) + '\n')

    def tick(self):
        with open(self.data / 'tick.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            previous = read(self.data / 'status.json', {})
            status = {'version': VERSION, 'checked_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                      'message': '自动续跑未开启', 'targets': [], 'health': 'ok'}
            try:
                self._tick(status)
            except Exception as e:
                status['health'] = 'error'
                status['message'] = '检查失败：' + str(e)
                status['consecutive_errors'] = previous.get('consecutive_errors', 0) + 1
                if previous.get('message') != status['message'] or status['consecutive_errors'] % 60 == 0:
                    self.log('check_error', detail=str(e), consecutive_errors=status['consecutive_errors'])
            if status['health'] != 'error' and previous.get('health') == 'error':
                self.log('check_recovered')
            atomic(self.data / 'status.json', status)

    def _tick(self, status):
        c = self.config()
        if not c['enabled']:
            return
        status['cli_path'] = resolve_cli()
        records = read(self.data / 'state.json', {})
        pending = []
        for sid in c['selected']:
            try:
                snap = self.snapshot(sid)
            except Exception as e:
                raise RuntimeError('无法读取 %s 的当前状态: %s' % (sid[:8], e)) from e
            if not snap or snap['subagent']:
                status['targets'].append({'id': sid, 'state': '已归档或不可用'})
                status['health'] = 'attention'
                continue
            t = snap['turn']
            state = observed_state(snap['thread'], t)
            status['targets'].append({'id': sid, 'name': display_name(snap['thread']), 'state': state})
            goal = snap.get('goal')
            if goal:
                status['targets'][-1]['goal_status'] = goal.get('status')
                # A later tick can confirm a continuation that missed the first observation window.
                for key, record in records.items():
                    if not key.startswith('goal:' + sid + ':') or record.get('objective') != goal.get('objective'):
                        continue
                    if record.get('state') not in ('goal_resuming', 'waiting_current_turn', 'active_but_not_continuing', 'unknown', 'fallback_sending', 'fallback_unknown'):
                        continue
                    if goal.get('status') == 'active' and t and t['turn_id'] != record.get('prior_turn') and not snap['queued']:
                        record.update(state='goal_woken' if record.get('fallback_at') else 'goal_recovered',
                                      detail='后续巡检确认目标活动且出现新轮次', at=time.time())
                        atomic(self.data / 'state.json', records)
                        self.log(record['state'], thread=sid, detail=record['detail'])
                    elif (goal.get('status') == 'active' and record['state'] in ('goal_resuming', 'unknown')
                          and record.get('fallback_at') is None):
                        record.update(state='active_but_not_continuing', detail='目标已激活，尚未看到新轮次', at=time.time())
                        atomic(self.data / 'state.json', records)
                    elif (goal.get('status') == 'active' and record['state'] == 'waiting_current_turn'
                          and t and t['status'] not in ('inProgress', 'queued', 'pending')):
                        record.update(state='active_but_not_continuing', detail='原轮次已结束，尚未看到新轮次', at=time.time())
                        atomic(self.data / 'state.json', records)
                    if goal.get('status') == 'active' and record['state'] in ('active_but_not_continuing', 'unknown', 'fallback_sending', 'fallback_unknown'):
                        status['targets'][-1]['state'] = record['state']
                        status['health'] = 'attention'
                    if (goal.get('status') == 'active' and record['state'] == 'active_but_not_continuing'
                        and record.get('fallback_at') is None and time.time() - record.get('at', time.time()) >= 36
                        and limited(t) and t['turn_id'] == record.get('prior_turn') and not snap['queued']
                        and 'wake:' + sid + ':' + t['turn_id'] not in records and sid + ':' + t['turn_id'] not in records):
                        pending.append(('fallback', sid, t['turn_id'], key, goal['objective']))
                        status['targets'][-1]['state'] = '目标已恢复，等待单次唤醒'
            if snap['queued']:
                status['targets'][-1]['state'] = '已有指令等待 Codex 处理，不再追加'
                status['health'] = 'attention'
                continue
            if state.startswith(('待核实', '未知')) or '待同步' in state:
                status['health'] = 'attention'
            if goal:
                if goal.get('status') == 'blocked':
                    proof = snap.get('stale_blocked') or {}
                    status['health'] = 'attention'
                    status['targets'][-1]['state'] = '目标受阻，未续跑：' + proof.get('reason', '没有可核验的后续用户续跑证据')
                    if proof.get('eligible') and limited(t):
                        key = 'goal:' + sid + ':' + str(goal.get('updatedAt'))
                        old = records.get(key)
                        if not old:
                            status['targets'][-1]['state'] = '旧受阻目标有用户续跑证据，等待额度核验恢复'
                            pending.append(('stale_goal', sid, t['turn_id'], key, goal['objective']))
                        else:
                            status['targets'][-1]['state'] = old['state']
                    continue
                if goal.get('status') != 'usageLimited':
                    if goal.get('status') == 'active' and limited(t) and status['targets'][-1]['state'] == state:
                        status['targets'][-1]['state'] = '目标活动，但最新轮次因额度失败，等待原生续跑'
                        status['health'] = 'attention'
                    continue
                if not t:
                    status['health'] = 'attention'
                    continue
                identity = str(goal.get('updatedAt') or t['turn_id'])
                key = 'goal:' + sid + ':' + identity
                old = records.get(key)
                status['targets'][-1]['state'] = old['state'] if old else '等待额度恢复目标'
                if old:
                    if old['state'] in ('goal_resuming', 'unknown', 'active_but_not_continuing'):
                        status['health'] = 'attention'
                    continue
                pending.append(('goal', sid, t['turn_id'], key, goal['objective']))
                continue
            if not limited(t):
                continue
            key = sid + ':' + t['turn_id']
            old = records.get(key)
            status['targets'][-1].update({'turn': t['turn_id'], 'state': old['state'] if old else '等待额度'})
            if old:
                continue
            pending.append(('turn', sid, t['turn_id'], key, None))
        status['message'] = '守护中；没有新的限额暂停事件'
        if status['health'] == 'attention':
            status['message'] = '巡检已执行；部分对话状态待核实，不能确认正在运行'
        if not pending:
            return
        q = self.quota()
        status['quota'] = {k: q.get(k) for k in ('primary', 'secondary')}
        if not available(q):
            status['message'] = '等待额度恢复；每分钟重新查询'
            return
        for index, (kind, sid, turn, key, objective) in enumerate(pending):
            if index and not available(self.quota()):
                status['message'] = '额度再次受限，剩余任务等待下次检查'
                break
            # Read latest state again after network call; respect pauses and manual resumes.
            current_config = self.config()
            if not current_config['enabled'] or sid not in current_config['selected']:
                continue
            snap = self.snapshot(sid)
            if not snap or snap['subagent'] or snap['queued']:
                continue
            t = snap['turn']
            if not t or t['turn_id'] != turn:
                continue
            goal = snap.get('goal')
            if kind == 'fallback':
                self._wake_goal_once(sid, turn, key, objective, snap, records, status)
                continue
            if kind in ('goal', 'stale_goal'):
                expected_status = 'blocked' if kind == 'stale_goal' else 'usageLimited'
                if not goal or goal.get('status') != expected_status or goal.get('objective') != objective:
                    continue
                if kind == 'stale_goal' and not (snap.get('stale_blocked') or {}).get('eligible'):
                    continue
                if key != 'goal:' + sid + ':' + str(goal.get('updatedAt') or t['turn_id']):
                    continue
                # Intent is durable before the non-idempotent Goal transition.
                records[key] = {'state': 'goal_resuming', 'at': time.time(),
                                'objective': objective, 'prior_turn': turn}
                if kind == 'stale_goal':
                    records[key]['evidence'] = snap['stale_blocked']
                atomic(self.data / 'state.json', records)
                try:
                    outcome, detail = (self.blocked_resumer(sid, objective, goal.get('updatedAt'), turn)
                                       if kind == 'stale_goal' else self.goal_resumer(sid, objective))
                except Exception as e:
                    outcome, detail = 'unknown', str(e)[:250]
                if outcome == 'resumed':
                    self.log('goal_resumed', thread=sid, turn=turn, detail=detail)
                    try:
                        outcome, detail = self.goal_observer(sid, turn, t['status'], self.snapshot)
                    except Exception as e:
                        outcome, detail = 'unknown', '目标已激活，但观察新轮次失败: ' + str(e)[:200]
                elif outcome == 'skipped':
                    outcome = 'goal_skipped'
                records[key].update(state=outcome, at=time.time(), detail=detail)
                atomic(self.data / 'state.json', records)
                self.log(outcome, thread=sid, turn=turn, detail=detail)
                for row in status['targets']:
                    if row['id'] == sid:
                        row['state'] = outcome
                        if outcome in ('goal_recovered', 'active_but_not_continuing', 'waiting_current_turn'):
                            row['goal_status'] = 'active'
                if outcome != 'goal_recovered' and outcome != 'waiting_current_turn':
                    status['health'] = 'attention'
                status['message'] = {
                    'goal_recovered': '目标已激活，并观察到新轮次',
                    'waiting_current_turn': '目标已激活；等待当前轮次结束',
                    'active_but_not_continuing': '目标已激活，等待下次巡检核验后单次唤醒',
                }.get(outcome, '目标恢复结果待核实；不会重复操作')
                continue
            if goal or not limited(t):
                continue
            # Write-ahead intent: an app crash after sending must not cause a duplicate.
            records[key] = {'state': 'sending', 'at': time.time()}
            atomic(self.data / 'state.json', records)
            self.log('sending', thread=sid, turn=turn)
            outcome, detail = self.sender(sid, current_config['message'])
            records[key] = {'state': outcome, 'at': time.time(), 'detail': detail}
            atomic(self.data / 'state.json', records)
            self.log(outcome, thread=sid, turn=turn, detail=detail)
            status['message'] = 'Codex 已启动续跑轮次' if outcome == 'started' else '发送结果不明，请检查日志；不会重复发送'
            for row in status['targets']:
                if row['id'] == sid:
                    row['state'] = outcome

    def _wake_goal_once(self, sid, turn, key, objective, snap, records, status):
        goal = snap.get('goal') or {}
        record = records[key]
        wake_key = 'wake:' + sid + ':' + turn
        budget = goal.get('tokenBudget')
        used = goal.get('tokensUsed')
        if (goal.get('status') != 'active' or goal.get('objective') != objective
            or not limited(snap['turn']) or record.get('fallback_at') is not None
            or wake_key in records or sid + ':' + turn in records
            or (budget is not None and (not isinstance(budget, (int, float))
                or not isinstance(used, (int, float)) or used >= budget))):
            return
        # The observation window and quota query may span a manual pause or new input.
        config = self.config()
        if not config['enabled'] or sid not in config['selected']:
            return
        record.update(state='fallback_sending', fallback_at=time.time())
        records[wake_key] = {'state': 'sending', 'at': time.time(), 'goal_key': key}
        atomic(self.data / 'state.json', records)
        self.log('goal_fallback_sending', thread=sid, turn=turn)
        try:
            outcome, detail = self.sender(sid, config['message'])
        except Exception as e:
            outcome, detail = 'unknown', str(e)[:250]
        record.update(state='fallback_unknown', at=time.time(), detail=detail, fallback_outcome=outcome)
        # Verify both layers after the wake request; a new turn alone is insufficient.
        try:
            after = self.snapshot(sid)
            after_goal = (after or {}).get('goal') or {}
            after_turn = (after or {}).get('turn')
            if (after_goal.get('status') == 'active' and after_goal.get('objective') == objective
                and after_turn and after_turn['turn_id'] != turn and not after['queued']):
                record['state'] = 'goal_woken'
                record['detail'] = '单次唤醒后目标活动，新轮次 ' + after_turn['turn_id'] + '，状态 ' + after_turn['status']
            for row in status['targets']:
                if row['id'] == sid:
                    row['goal_status'] = after_goal.get('status', '待核实')
        except Exception as e:
            record['detail'] += '；恢复后核验失败: ' + str(e)[:150]
        records[wake_key].update(state=record['state'], detail=record['detail'])
        atomic(self.data / 'state.json', records)
        self.log(record['state'], thread=sid, turn=turn, detail=record['detail'])
        for row in status['targets']:
            if row['id'] == sid:
                row['state'] = record['state']
        status['message'] = ('目标活动，单次唤醒后已出现新轮次' if record['state'] == 'goal_woken'
                             else '目标已尝试单次唤醒，结果待核实；不会重复发送')
        if record['state'] != 'goal_woken':
            status['health'] = 'attention'
        elif len(status['targets']) == 1:
            status['health'] = 'ok'


def show(relay):
    c = relay.config()
    print('\nAgentRelay ' + VERSION + ' · 本地自动续跑')
    print('自动续跑：' + ('已开启' if c['enabled'] else '未开启') + ' · 已选择 %d 个任务' % len(c['selected']))
    try:
        names = {t['id']: display_name(t) for t in threads(relay.home)}
    except Exception as e:
        names = {}
        print('对话列表读取失败：', e)
    for sid in c['selected']:
        print('  已选：' + names.get(sid, '已归档或不可用 · ' + sid[:8]))
    s = read(relay.data / 'status.json', {})
    print('上次检查：', s.get('checked_at', '尚未运行'), s.get('message', ''))
    if s and s.get('version') != VERSION:
        print('后台巡检版本：' + str(s.get('version') or '旧版未知') + '（与控制台不同，请重新安装）')
    for t in s.get('targets', []):
        goal_label = {'active': '活动', 'usageLimited': '额度暂停', 'paused': '暂停（非额度状态）',
                      'blocked': '受阻', 'budgetLimited': '预算到限', 'complete': '已完成'}
        goal_status = t.get('goal_status')
        state_label = {'goal_resuming': '正在恢复目标', 'goal_recovered': '目标已恢复，已出现新轮次',
                       'goal_woken': '目标活动，已单次唤醒并出现新轮次',
                       'fallback_sending': '单次唤醒已请求，结果待核实',
                       'fallback_unknown': '单次唤醒结果待核实，不会重复发送',
                       'waiting_current_turn': '目标已恢复，等待当前轮次结束',
                       'active_but_not_continuing': '目标已恢复，但尚未自动续跑，请留意',
                       'goal_skipped': '目标状态已变化，未操作', 'unknown': '结果待核实，请查看日志'}
        print(' ', names.get(t['id'], t['id'][:8]), state_label.get(t['state'], t['state']),
              ('· 目标：' + goal_label.get(goal_status, goal_status)) if goal_status else '')


def menu(relay):
    while True:
        show(relay)
        print('\n1 选择守护任务  2 开启守护  3 暂停守护\n4 立即检查  5 查看日志  6 检查实时额度  0 关闭窗口（后台继续）')
        action = input('选择：').strip()
        c = relay.config()
        if action == '0':
            return
        if action == '1':
            keyword = input('搜索对话名称（例如 首页；留空显示全部）：').strip().strip('《》')
            rows = [t for t in threads(relay.home) if not keyword or keyword.casefold() in display_name(t).casefold()]
            if not rows:
                print('未找到这个名称的对话。')
                continue
            for i, t in enumerate(rows, 1):
                mark = '✓' if t['id'] in c['selected'] else ' '
                print('%2d [%s] 《%s》 | %s | %s' % (i, mark, display_name(t), Path(t['cwd']).name, t['id'][:8]))
            print('输入完整对话名称，或编号（多个编号逗号分隔，将替换原选择）；留空取消，none 清空。')
            raw = input('编号：').strip()
            if not raw:
                continue
            try:
                matches = [i for i,t in enumerate(rows, 1) if display_name(t) == raw.strip('《》')]
                if len(matches) > 1:
                    print('有多个同名对话，请按项目和编号选择。')
                    continue
                nums = matches if matches else ([] if raw == 'none' else [int(v.strip()) for v in raw.split(',')])
                if any(n < 1 or n > len(rows) for n in nums):
                    raise ValueError()
                c['selected'] = list(dict.fromkeys(rows[n-1]['id'] for n in nums))
                relay.save_config(c)
            except ValueError:
                print('编号无效，未更改。')
        elif action in ('2', '3'):
            if action == '2' and not c['selected']:
                print('请先选择任务。')
                continue
            c['enabled'] = action == '2'
            relay.save_config(c)
        elif action == '4':
            relay.tick()
        elif action == '5':
            p = relay.data / 'events.jsonl'
            print('\n'.join(p.read_text().splitlines()[-15:]) if p.exists() else '暂无发送记录。')
        elif action == '6':
            try:
                q = live_quota()
                print(json.dumps(q, ensure_ascii=False, indent=2))
            except Exception as e:
                print('连接失败：', e)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['menu', 'tick', 'status', 'doctor', 'version'], default='menu', nargs='?')
    args = parser.parse_args()
    if args.action == 'version':
        print(VERSION)
        raise SystemExit(0)
    relay = Relay()
    if args.action == 'menu':
        menu(relay)
    elif args.action == 'tick':
        relay.tick()
    elif args.action == 'status':
        show(relay)
    else:
        print(json.dumps(live_quota(), ensure_ascii=False, indent=2))
