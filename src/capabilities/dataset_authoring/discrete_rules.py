"""Replay disclosed actions against scoped predicate state."""

def apply_rules(state, actions, rules):
    if not isinstance(state, (list, tuple, set, frozenset)):
        raise ValueError('parameters.state must be a list of active predicate IDs')
    if not isinstance(rules, dict):
        raise ValueError('parameters.rules must map action IDs to objects with require, add and remove predicate lists')
    if not isinstance(actions, (list, tuple)):
        raise ValueError('An action sequence must be a list of declared action IDs')
    state = set(state)
    for name in actions:
        if not isinstance(name, str) or name not in rules:
            raise ValueError(f'Action {name!r} is absent from parameters.rules')
        rule = rules[name]
        if not isinstance(rule, dict) or any(not isinstance(rule[key], (list, tuple, set, frozenset))
                                             for key in ('require', 'add', 'remove') if key in rule):
            raise ValueError(f'parameters.rules[{name!r}] must be an object with predicate lists')
        if not set(rule.get('require', ())) <= state:
            return None
        state.difference_update(rule.get('remove', ()))
        state.update(rule.get('add', ()))
    return state
