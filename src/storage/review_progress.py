"""Pure transitions for stage checks and the selected continuation mode."""
from copy import deepcopy

POLICY_VERSION = 1
ROUNDS = 3
WAIT_SECONDS = 60
RELEASED = ('elapsed', 'continued')
CONTINUATION_MODES = ('manual', 'automatic')
LEGACY_CONTINUATION = 'timed'
DEFAULT_CONTINUATION = 'automatic'


# Determine the need for initial checks, fixes, retries, or continued inspection based on review status, rounds, and deadlines.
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
    if retry and row['state'] == 'check_failed':
        return 'repair'
    return None


# Apply genuine check receipts and advance review rounds; timing for new round waits starts from the current check time.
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
    mode = progress.get('continuation_mode', 'manual')
    if not rounds:
        rounds.append({'number': 1, 'check': receipt})
    else:
        rounds[-1]['last_recheck'] = receipt
    if reason == 'continue':
        progress['continue_requested'] = False
        progress['user_continued'] = True
    if progress.get('user_continued'):
        return 'continued', deadline, progress
    if mode == 'automatic':
        return 'elapsed', now, progress
    return 'waiting_user', deadline, progress


# Calculate inspection rounds, wait counts, failure information, and remaining time for external display.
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
