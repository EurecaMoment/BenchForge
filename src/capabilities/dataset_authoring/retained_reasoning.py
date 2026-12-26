"""Check composition omissions using committed retained-execution receipts."""


def retained_shortcuts(template, record, config, *, dependencies=None):
    from capabilities.dataset_authoring.retained_interaction import execution_dependencies, execution_trace
    from capabilities.dataset_authoring.episode_predicate import execute_episode_program

    gold = {key: record[key] for key in (
        'item_id', 'template_id', 'oracle_version', 'retained_interaction', 'parameters'
    )} | {'protocol_id': template['protocol_id']}
    shortcuts = template['reasoning_contract']['shortcuts']
    alternate = (record['provenance'].get('derivation') or {}).get('shortcut_executions')
    if (not isinstance(alternate, dict) or alternate.keys() != {shortcut['id'] for shortcut in shortcuts}
            or any(not isinstance(value, str) or not value for value in alternate.values())
            or len(set(alternate.values())) != len(alternate)):
        raise ValueError('Provide distinct retained execution receipts for each omitted goal constraint')
    results = []
    for shortcut in shortcuts:
        name = shortcut['id']
        execution_id = alternate[name]
        episode = execution_trace(gold, template, config, execution_id, authored_control=True)
        complete = execute_episode_program(template, gold['parameters'], episode)['success']
        reduced = execute_episode_program(template, gold['parameters'], episode,
                                          program=shortcut['program'])['success']
        if not episode['done'] or not episode['success'] or complete or not reduced:
            raise ValueError(f'Retained omission {name} requires native success, composed failure and reduced success')
        if dependencies is not None:
            dependencies.update(execution_dependencies(config, execution_id))
        results.append({'id': name, 'omits': shortcut['omits'], 'answer': {'success': reduced},
                        'accepted': False, 'scorer': 'omission_episode'})
    return results
