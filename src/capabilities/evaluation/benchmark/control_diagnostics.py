"""Role-local counterfactual failures shared by preflight, audit and recovery."""
import re

from capabilities.dataset_authoring.control_files import CONTROL_ROLES


_CAUSES = {
    'repeated_binding': ('distinct evidence or parameter bindings', 'repeats the original'),
    'pair_format': ('Duplicate control field', 'Unexpected field(s)', 'nonempty pair'),
    'wrong_effect': ('expected effect',),
    'measurement_format': ('measurement format',),
    'oracle_mismatch': ('fixed replay',),
    'scene_lineage': ('lineage',),
    'evidence_format': ('UTF-8 JSON',),
    'observation_inputs': ('observation_inputs',),
    'provenance': ('provenance',),
    'question_spec': ('question_spec', 'parameters object'),
    'template_id': ('template_id',),
    'source_item': ('item_id must name', 'exactly one of item_id or path'),
    'role_mismatch': ('kind must agree',),
    'intervention': ('intervention.parameters',),
    'missing_record': ('supply a source-bound replay record',),
}


def control_cause(detail):
    """Project only a safe code and public parameter name from one validation error."""
    if 'provenance.derivation must be an object' in detail:
        return {'code': 'derivation', 'field': 'provenance.derivation'}
    parameter = re.search(r'has unresolved public parameters: ([A-Za-z_]\w{0,63})(?=[,. ]|$)', detail)
    if parameter:
        return {'code': 'public_parameter', 'field': 'parameters.' + parameter[1]}
    for code, phrases in _CAUSES.items():
        if any(phrase in detail for phrase in phrases):
            return {'code': code}
    return {'code': 'source_validation'}


def prior_role_causes(detail):
    """Read old text-only findings. Split at role labels before classifying a cause."""
    pieces = re.split(r'(?<!\w)(?<!inputs )(' + '|'.join(CONTROL_ROLES) + r'):\s+', detail)
    causes = {}
    for role, message in zip(pieces[1::2], pieces[2::2]):
        causes.setdefault(role, control_cause(message))
    if not causes:
        for role in CONTROL_ROLES:
            if role + ' control does not have the expected effect' in detail:
                causes[role] = {'code': 'wrong_effect'}
    return causes
