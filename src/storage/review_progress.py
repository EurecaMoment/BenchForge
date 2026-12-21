"""Pure transitions for stage checks and the selected continuation mode."""
from copy import deepcopy

POLICY_VERSION = 1
ROUNDS = 3
WAIT_SECONDS = 60
RELEASED = ('elapsed', 'continued')
CONTINUATION_MODES = ('manual', 'automatic')
LEGACY_CONTINUATION = 'timed'
DEFAULT_CONTINUATION = 'automatic'


# 根据评审状态、轮次和等待期限决定是否需要初检、修复、重试或继续检查。
def check_reason(row, now, *, retry=False):
    if row['policy_version'] != POLICY_VERSION or row['state'] in ('paused', 'needs_input', 'superseded'):
        return None
    progress = row['progress']
    if row['state'] == 'check_failed' and not (retry or progress.get('pending_check')):
        return None
    if progress.get('continue_requested'):
        return 'continue'
    if row['state'] in RELEASED and not progress.get('pending_check'):
        return None
    if not progress.get('rounds'):
        return 'initial'
    if progress.get('pending_check'):
        return 'repair'
    if (progress.get('continuation_mode', LEGACY_CONTINUATION) == LEGACY_CONTINUATION
            and row['state'] == 'waiting_user'):
        return 'release_legacy'
    if retry and row['state'] == 'check_failed':
        return 'repair'
    return None


# 应用真实检查回执并推进评审轮次；新一轮等待从本次检查时间开始计时。
def checked(row, reason, receipt, now):
    """A check never backdates a new wait, even after a long process outage."""
    progress = deepcopy(row['progress'])
    progress['pending_check'] = False
    progress['last_check'] = receipt
    rounds = progress.setdefault('rounds', [])
    deadline = row['deadline']
    if not receipt['passed']:
        progress['failure'] = receipt
        return 'check_failed', deadline, progress
    progress.pop('failure', None)
    mode = progress.get('continuation_mode', LEGACY_CONTINUATION)
    if mode in CONTINUATION_MODES or reason == 'release_legacy':
        if reason == 'release_legacy':
            progress['continuation_mode'] = mode = DEFAULT_CONTINUATION
        if not rounds:
            rounds.append({'number': 1, 'check': receipt})
        else:
            rounds[-1]['last_recheck'] = receipt
    if reason == 'continue':
        progress['continue_requested'] = False
        progress['user_continued'] = True
        return 'continued', deadline, progress
    if mode in CONTINUATION_MODES and progress.get('user_continued'):
        return 'continued', deadline, progress
    if mode == 'manual':
        return 'waiting_user', deadline, progress
    if mode == 'automatic':
        return 'elapsed', now, progress
    if reason == 'advance':
        rounds[-1]['wait_completed_at'] = now
    if not rounds or (reason == 'advance' and len(rounds) < ROUNDS):
        deadline = now + WAIT_SECONDS
        rounds.append({'number': len(rounds) + 1, 'check': receipt,
                       'wait_started_at': now, 'deadline': deadline})
    elif reason == 'repair':
        # A validated repair refreshes evidence, not the user's waiting time.
        rounds[-1]['last_recheck'] = receipt
    complete = sum('wait_completed_at' in item for item in rounds)
    state = 'continued' if progress.get('user_continued') else 'elapsed' if complete == ROUNDS else 'waiting_user'
    return state, deadline, progress


# 计算对外展示的检查轮次、等待次数、失败信息和剩余时间。
def public_progress(row, now):
    progress = row['progress']
    rounds = progress.get('rounds', [])
    mode = progress.get('continuation_mode', LEGACY_CONTINUATION)
    required = ROUNDS if mode == LEGACY_CONTINUATION else 1
    return {
        'policy_version': row['policy_version'], 'rounds_required': required,
        'continuation_mode': mode,
        'round_number': min(required, len(rounds) or 1),
        'checks_completed': min(required, len(rounds)),
        'waits_completed': (sum('wait_completed_at' in item for item in rounds)
                            if mode == LEGACY_CONTINUATION else 0),
        'wait_seconds': WAIT_SECONDS if mode == LEGACY_CONTINUATION else 0, 'rounds': rounds,
        'check_pending': row['policy_version'] == POLICY_VERSION and bool(
            progress.get('pending_check') or not rounds and row['state'] not in RELEASED),
        'last_check': progress.get('last_check'), 'check_failure': progress.get('failure'),
        'remaining_seconds': None if mode == 'manual' else max(0, round(row['deadline'] - now)),
    }
