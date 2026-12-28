"""Validate the planned theme quotas and compare them with accepted layouts."""

from collections import defaultdict
import re

from capabilities.scene_authoring.catalog.themes import scene_themes


_STATE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')


def _state_keys(values):
    return (isinstance(values, list) and bool(values)
            and all(isinstance(item, str) and _STATE.fullmatch(item) for item in values)
            and len(set(values)) == len(values))


def scene_plan_issues(scenes):
    quotas = scenes.get('theme_quotas')
    designs = scenes.get('designs') or []
    if quotas is None and not any(isinstance(row, dict) and ('theme_ids' in row or 'state_key' in row) for row in designs):
        return []
    known = scene_themes()
    issues = []
    seen = set()
    if 'theme_quotas' in scenes and (not isinstance(quotas, list) or not quotas):
        issues.append(('theme_quotas', 'must contain one or more theme quotas'))
    quota_rows = quotas if isinstance(quotas, list) else []
    for index, quota in enumerate(quota_rows):
        path = f'theme_quotas[{index}]'
        if not isinstance(quota, dict) or set(quota) != {'theme_id', 'layout_count', 'state_keys'}:
            issues.append((path, 'requires theme_id, layout_count and state_keys'))
            continue
        theme = quota['theme_id']
        if not isinstance(theme, str) or theme not in known or theme in seen:
            issues.append((path + '.theme_id', 'must identify a unique theme in the scene catalog'))
        else:
            seen.add(theme)
        if type(quota['layout_count']) is not int or quota['layout_count'] < 1:
            issues.append((path + '.layout_count', 'must be a positive integer'))
        if not _state_keys(quota['state_keys']):
            issues.append((path + '.state_keys', 'must list distinct state keys'))
    design_states = defaultdict(set)
    for index, design in enumerate(designs):
        if not isinstance(design, dict):
            continue
        path = f'designs[{index}]'
        themes = design.get('theme_ids')
        valid_themes = (isinstance(themes, list) and bool(themes)
                        and all(isinstance(theme, str) and theme in known for theme in themes)
                        and len(set(themes)) == len(themes))
        if 'theme_ids' in design and not valid_themes:
            issues.append((path + '.theme_ids', 'must list unique themes from the scene catalog'))
        if 'state_key' in design and not _state_keys([design['state_key']]):
            issues.append((path + '.state_key', 'must identify the planned state'))
        if _state_keys([design.get('state_key')]):
            matched_themes = themes if valid_themes else ()
            if 'theme_ids' not in design and len(seen) == 1:
                matched_themes = seen
            for theme in matched_themes:
                design_states[theme].add(design['state_key'])

    # Shared scene versions are verified and counted by the trusted S1 supply pass.
    if scenes.get('selected_scenes') or scenes.get('selection_path'):
        return issues
    for index, quota in enumerate(quota_rows):
        if (not isinstance(quota, dict) or not isinstance(quota.get('theme_id'), str)
                or quota['theme_id'] not in known):
            continue
        states = quota.get('state_keys')
        if not _state_keys(states):
            continue
        missing = [state for state in states if state not in design_states[quota['theme_id']]]
        if missing:
            issues.append((f'theme_quotas[{index}].state_keys',
                           'each required state must have a matching designs[] state_key for the same theme; missing: '
                           + ', '.join(missing)))
    return issues


def match_scene_states(states, required):
    """Match requested roles to distinct physical state fingerprints."""
    assigned = {}

    def place(key, visited):
        for fingerprint in sorted(states.get(key, set()) - visited):
            visited.add(fingerprint)
            if fingerprint not in assigned or place(assigned[fingerprint], visited):
                assigned[fingerprint] = key
                return True
        return False

    for key in required:
        place(key, set())
    return {key: fingerprint for fingerprint, key in assigned.items()}


def question_group_scene_supply(accepted, groups):
    """Find one compatible layout and partition for each cross-state recipe."""
    if not groups:
        return []
    by_layout = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    for scene in accepted:
        if (scene.get('authority') != 'production-service-task-record'
                or scene.get('state') != 'accepted' or not scene.get('capture_token')
                or not all(scene.get(key) for key in ('layout_id', 'state_id', 'state_key', 'state_fingerprint'))):
            continue
        by_layout[scene['layout_id']][scene.get('split')][scene['state_key']].add(scene['state_fingerprint'])

    supplies = []
    for layout, partitions in sorted(by_layout.items()):
        unpartitioned = partitions.get(None, {})
        for split in sorted(key for key in partitions if key is not None) or [None]:
            assigned = partitions[split]
            states = {key: assigned.get(key, set()) | unpartitioned.get(key, set())
                      for key in assigned.keys() | unpartitioned.keys()}
            supplies.append((layout, split, states))

    progress = []
    for group in groups:
        required = [member['state_key'] for member in group['members']]
        layout, split, best = None, None, {}
        for layout_id, candidate_split, states in supplies:
            matched = match_scene_states(states, required)
            if len(matched) > len(best):
                layout, split, best = layout_id, candidate_split, matched
                if len(best) == len(required):
                    break
        missing = [key for key in required if key not in best]
        progress.append({'group_id': group['id'], 'template_id': group['template_id'],
                         'layout_id': layout, 'split': split, 'required_state_keys': required,
                         'accepted_state_keys': [key for key in required if key in best],
                         'missing_state_keys': missing, 'shortfall': len(missing)})
    return progress


def quota_progress(accepted, quotas):
    """Only a layout with every requested, distinct accepted state fills its quota."""
    layouts = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    for scene in accepted:
        if scene.get('layout_basis') in (None, 'task') or not scene.get('state_fingerprint'):
            continue
        for theme in scene['theme_ids']:
            layouts[theme][scene['layout_id']][scene['state_key']].add(scene['state_fingerprint'])

    progress = []
    themes = scene_themes() if quotas else {}
    for quota in quotas:
        theme, required, keys = quota['theme_id'], quota['layout_count'], quota['state_keys']
        found = layouts[theme]
        complete = sum(len(match_scene_states(states, keys)) == len(keys) for states in found.values())
        progress.append({'theme_id': theme, 'theme_name': themes.get(theme, {}).get('name', theme),
                         'required_layouts': required, 'accepted_layouts': complete,
                         'observed_layouts': len(found), 'required_states': list(keys),
                         'shortfall': max(0, required - complete),
                         'layouts': [{'layout_id': layout, 'accepted_state_keys': sorted(key for key, values in states.items() if values)}
                                     for layout, states in sorted(found.items())]})
    return progress
