"""Compare S2 repair candidates without changing the production acceptance contract."""
import json
import filecmp
import logging
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from storage.files import safe_path
from storage.scene_jobs.repair_history import repair_history


def capture_ref(task_id, revision, token):
    """Use real collection tokens to distinguish retries for the same work item."""
    return {'task_id': task_id, 'revision': revision, 'token': token}


def choose_baseline(history):
    """Advance only along chains confirmed to have improvements, retaining versions that have passed overall acceptance."""
    base = None
    accepted = False
    for row in history:
        ref = capture_ref(row['task_id'], row['revision'], row['token'])
        progress = row['progress'] or {}
        if row['passed'] is True:
            base, accepted = ref, True
        elif not accepted and ((base is None and progress.get('decision') in (None, 'initial')) or
                (base is not None and progress.get('decision') == 'advance' and progress.get('baseline') == base)):
            base = ref
    return base


def load_baseline(store, task, acceptance):
    """Read only existing native graphs and receipts with ownership; proceed with current scenario acceptance even if history is missing."""
    if not acceptance.get('capture_token') or not acceptance.get('scene_brief'):
        return None
    base = None
    try:
        history = repair_history(store.repo.engine, task, acceptance)
        base = choose_baseline(history)
        if base is None:
            return {'ref': None, 'round': 1}
        result = {'ref': base, 'round': len(history) + 1}
        folder = safe_path(store.root, f"{base['task_id']}/revision_{base['revision']}")
        receipt = json.loads(safe_path(folder, 'scene_acceptance.json', must_exist=True).read_text(encoding='utf8'))
        versions = receipt.get('evidence_versions', {})
        if receipt.get('capture_token') != base['token']:
            return result
        images = []
        for name in sorted(versions):
            path = Path(name)
            if path.parent.as_posix() != 'capture' or not path.match('view_*.png') or not path.stem[5:].isdigit():
                continue
            image = safe_path(folder, name, must_exist=True)
            stat = image.stat()
            if versions[name] != [stat.st_size, stat.st_mtime_ns]:
                return result
            images.append(image)
        if images:
            result.update(receipt=receipt, images=images)
        return result
    except (OSError, ValueError, SQLAlchemyError):
        logging.getLogger(__name__).warning('Repair comparison history unavailable for %s', task['id'], exc_info=True)
        return {'ref': base, 'round': None}



def comparison_images(base, current_images):
    """Send an unchanged saved PNG once and record its baseline correspondence."""
    current = {image.name: image for image in current_images}
    additional, reused = [], {}
    for image in base.get('images', []):
        candidate = current.get(image.name)
        try:
            identical = candidate is not None and filecmp.cmp(image, candidate, shallow=False)
        except OSError:
            identical = False
        if identical:
            reused[image.name] = candidate.name
        else:
            additional.append(image)
    return additional, reused

def relation_states(receipt):
    """Align two physical checks using semantic identities of object relationships, preserving unknown items."""
    return {(r['type'], r['source'], r['target']): r['passed']
            for r in receipt.get('native_relation_checks', [])
            if all(isinstance(r.get(k), str) for k in ('type', 'source', 'target')) and type(r.get('passed')) is bool}


def native_changes(before, after):
    """Distinguish between explicit state flips and issues reported for the first time in this round."""
    old, new = relation_states(before), relation_states(after)
    advisory_keys = {(row['type'], row['source'], row['target'])
                     for receipt in (before, after) for row in receipt.get('native_relation_checks', [])
                     if row.get('advisory') is True}
    comparable_keys = (old.keys() & new.keys()) - advisory_keys
    previous_issues = set(before.get('physical_issues', []))
    return {
        'fixed': sorted(key for key in comparable_keys if not old[key] and new[key]),
        'regressed': sorted(key for key in comparable_keys if old[key] and not new[key]),
        'coverage_changed': old.keys() - advisory_keys != new.keys() - advisory_keys,
        'first_reported': [issue for issue in dict.fromkeys(after.get('physical_issues', [])) if issue not in previous_issues],
    }


def comparison_prompt(base, acceptance, *, reused_views=None):
    """Attach baseline image order and differences to be verified to existing visual reviews, without initiating additional model calls."""
    changes = native_changes(base['receipt'], acceptance)
    reference = base['ref']
    return ('\nAll current collection images and design reference images listed above are complete; subsequently attached images are all from the repair baseline, used only for before-and-after comparison.'
            'Acceptance and life_review for the current scene rely solely on current receipts and current real captures. Baseline image order:'
            + json.dumps([p.name for p in base['images'] if p.name not in (reused_views or {})]) +
            '\nBaseline camera positions with PNG bytes identical to the current ones directly share the current image:' + json.dumps(reused_views or {}) +
            '\nBaseline native issues:' + json.dumps(base['receipt'].get('physical_issues', []), ensure_ascii=False) +
            '\nBefore-and-after native differences:' + json.dumps(changes, ensure_ascii=False) +
            '\nAdditionally return repair_comparison, containing baseline_token=' + json.dumps(reference['token']) +
            ', complete (changes and affected areas checked), findings array. Each item includes kind (fixed/regressed/preexisting/uncertain),'
            'before_view, after_view (actual view filenames for each), and observation (specific pre/post facts).'
            'For each item in first_reported, if the baseline already shows the same defect, mark as preexisting and include first_reported_index (0-based).'
            'Compare only fixes and regressions affecting the current task. Place decorative elements, common noise, and minor scene flaws in optional suggestions. Do not confirm true regressions based solely on conservative overlap or partial support measurements.'
            'Use ’uncertain’ when perspective or occlusion prevents reliable judgment of issues with actual impact. Distinguish new findings from newly introduced issues item by item, preserving independent improvements.'
            'Defects confirmed in the current capture that impact the task must also be reflected in the current scene’s acceptable and issues fields.')


def repair_decision(base, candidate, acceptance, review, current_views):
    """Validate comparison baselines; if regression or evidence is insufficient, continue fixing from the retained version."""
    previous = base['ref']
    result = {'candidate': candidate, 'baseline': previous, 'round': base['round']}
    if review['passed']:
        return {**result, 'decision': 'accepted', 'next_base': candidate}
    if not base.get('images'):
        decision = 'initial' if previous is None and base['round'] == 1 else 'uncompared'
        return {**result, 'decision': decision, 'next_base': candidate if decision == 'initial' else previous}
    before = base['receipt'].get('scene_brief') or {}
    after = acceptance.get('scene_brief') or {}
    if before.get('id') != after.get('id'):
        return {**result, 'decision': 'uncompared', 'next_base': None}
    native = native_changes(base['receipt'], acceptance)
    comparison = review.get('repair_comparison')
    if not isinstance(comparison, dict) or comparison.get('baseline_token') != previous['token']:
        comparison = {}
    rows = comparison.get('findings')
    old_views = {p.name for p in base['images']}
    validated = [r for r in rows if isinstance(r, dict) and r.get('kind') in ('fixed','regressed','preexisting','uncertain')
                 and isinstance(r.get('before_view'), str) and r['before_view'] in old_views
                 and isinstance(r.get('after_view'), str) and r['after_view'] in current_views
                 and isinstance(r.get('observation'), str) and r['observation'].strip()] if isinstance(rows, list) else []
    kinds = {r['kind'] for r in validated}
    old_findings = {r['first_reported_index'] for r in validated if r['kind'] == 'preexisting'
                    and type(r.get('first_reported_index')) is int}
    comparable = (comparison.get('complete') is True and isinstance(rows, list) and len(rows) == len(validated)
                  and not native['coverage_changed'] and 'uncertain' not in kinds
                  and set(range(len(native['first_reported']))) <= old_findings)
    decision = 'keep_baseline'
    if native['regressed'] or 'regressed' in kinds:
        decision = 'rollback'
    elif comparable and (native['fixed'] or 'fixed' in kinds) and base['receipt'].get('passed') is not True:
        decision = 'advance'
    elif not comparable:
        decision = 'uncompared'
    return {**result, 'decision': decision, 'next_base': candidate if decision == 'advance' else previous,
            'native': native, 'findings': validated}
