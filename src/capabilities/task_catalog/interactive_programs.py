"""Catalog bindings for supported closed-loop programs."""

LONG_HORIZON_STRUCTURED_SCHEMA = "benchforge.long-horizon/v2"

PIPE_IDS = frozenset({'C70-T01', 'C70-T02', 'C70-T03'})
INFORMATION_IDS = frozenset({'P005-T01', 'P005-T02', 'P005-T03'})

SYMBOLIC_EPISODES = {
    'C70-T02': 'Board, locked [row,col] cells, budget and rotate(row,col,k) API. Locked attempts consume a step.',
    'C70-T03': 'Board and budget. Rotate using {row,col,k}; explicitly submit {action:STOP} after connection.',
    'P005-T02': 'Seeded 7x5 grid. closure_rule lists region IDs closed after proposal one. Closed attempts cost one step.',
    'P005-T03': 'Seeded 7x5 grid. update_rule lists [region,objects/exits] facts given free after proposal one.',
    'C70-T01': 'Public pipe board; derivation.actions and turn.',
    'C77-T02': 'Match target_reference.png against local cell views using cardinal moves and STOP.',
    'C80-T03': 'Front image along +Y. Use side to project +Y rightward, then STOP with nearer color and evidence.',
    'C77-T03': 'Historical visit list history_cue ends at goal. First recall(region), then navigate and STOP.',
    'C80-T02': 'Navigate to a region, open the container, STOP with region and zero-based open evidence index.',
    'P006-T02': 'Question What color/shape is target? Fixed costs north/south 2, east/west 1, observe 3, STOP 1.',
    'P006-T03': 'Question What color/shape is target? Move, observe, STOP with answer and evidence indices.',
    'C77-T01': 'Public category and budget; derivation.seed, actions and turn; STOP at a matching instance.',
    'C78-T02': 'History lists two successive confirmed target regions. Reach the latest and STOP.',
    'C78-T03': 'History lists the unavailable marker region. Reach the other marker and STOP.',
    'C79-T02': 'Examples pair successful and failed placements by id and shape. Place goal {id,shape}.',
    'C79-T03': 'source_history demonstrates bin placement by shape. Use a new goal {id,shape,material} in 8 actions.',
    'C78-T01': 'Public historical region clue and budget; derivation.seed, actions and turn.',
    'C79-T01': 'Public demonstrations and a new object; derivation.seed, actions and turn.',
    'C80-T01': 'Public spatial query and budget; derivation.seed, actions and turn; STOP needs observed evidence.',
    'P005-T01': 'Six region grid and public factual ledger; derivation.seed, actions and turn.',
    'P006-T01': 'Public object, attribute and budget; derivation.seed, actions and turn; STOP needs observed evidence.',
}


NATIVE_EPISODES = {
    'C82-T02': 'Drive a hinged door about +Z and hold below the angular threshold for 0.5 seconds.',
    'C83-T02': 'Open a sliding lid, lift the enclosed cube, release on the external pad, then close.',
    'C81-T02': 'CPU PhysX placement relative to the blue anchor, checking lift, release and stable retention.',
    'C81-T03': 'CPU PhysX placement with a frozen target displacement after the second action.',
    'C82-T03': 'CPU PhysX drawer opening with travel limits checked at each physics tick.',
    'C83-T03': 'CPU PhysX closed-lid workflow. Open before insertion and retract before closing.',
    'C81-T01': 'Run gripper and translation actions in an isolated CPU PhysX scene; verify held lift, release and stable placement.',
    'C82-T01': 'Drive the articulated drawer with CPU PhysX and measure joint displacement and hold time.',
    'C83-T01': 'Run a gripper and articulated lid in CPU PhysX; verify stable containment before lid closure.',
}
INTERACTIVE_PROGRAM_IDS = SYMBOLIC_EPISODES.keys() | NATIVE_EPISODES.keys()


def controller_id(template):
    """Return the registered execution adapter, preserving historic template aliases."""
    return template.get('controller_id') or template.get('base_template_id') or template['id']
