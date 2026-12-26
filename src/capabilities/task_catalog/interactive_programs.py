"""Catalog bindings for supported closed-loop programs."""

LONG_HORIZON_STRUCTURED_SCHEMA = "benchforge.long-horizon/v2"

SYMBOLIC_EPISODES = {
    'C70-T01': 'Public pipe board; derivation.actions and turn.',
    'C77-T01': 'Public category and budget; derivation.seed, actions and turn; STOP at a matching instance.',
    'C78-T01': 'Public historical region clue and budget; derivation.seed, actions and turn.',
    'C79-T01': 'Public demonstrations and a new object; derivation.seed, actions and turn.',
    'C80-T01': 'Public spatial query and budget; derivation.seed, actions and turn; STOP needs observed evidence.',
    'P005-T01': 'Six region grid and public factual ledger; derivation.seed, actions and turn.',
    'P006-T01': 'Public object, attribute and budget; derivation.seed, actions and turn; STOP needs observed evidence.',
}


NATIVE_EPISODES = {
    'C81-T01': 'Run gripper and translation actions in an isolated CPU PhysX scene; verify held lift, release and stable placement.',
    'C82-T01': 'Drive the articulated drawer with CPU PhysX and measure joint displacement and hold time.',
    'C83-T01': 'Run a gripper and articulated lid in CPU PhysX; verify stable containment before lid closure.',
}
INTERACTIVE_PROGRAM_IDS = SYMBOLIC_EPISODES.keys() | NATIVE_EPISODES.keys()


def controller_id(template):
    """Return the registered execution adapter, preserving historic template aliases."""
    return template.get('controller_id') or template.get('base_template_id') or template['id']
