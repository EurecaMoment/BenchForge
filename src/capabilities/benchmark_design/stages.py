"""Stage semantics shared by the planner, runner, preset and workbench."""
import json
from pathlib import Path

CONTRACT = json.loads((Path(__file__).parent / 'resources/production-stages.json').read_text(encoding='utf-8'))
STAGES = tuple(row['id'] for row in CONTRACT['stages'])
COLLECTION_OPERATIONS = frozenset(CONTRACT['collection_operations'])
RECEIPT_OPERATIONS = frozenset(CONTRACT['required_operations']) | COLLECTION_OPERATIONS


def awaits_job(step):
    """Only external job lifecycles use SUCCEEDED/FAILED_FINAL/CANCELED."""
    return step.get('uses') not in RECEIPT_OPERATIONS and bool(step.get('await_terminal'))


# Map production steps to their corresponding benchmark design stages.
def stage_of(step):
    operation = step.get('uses', '')
    required = CONTRACT['required_operations'].get(operation)
    if required:
        return required
    if step.get('review_stage') in STAGES:
        return step['review_stage']
    return CONTRACT['default_operations'].get(operation)


# Return production stages and their work descriptions in the specified language.
def stage_summary(language='zh'):
    return ' → '.join(row['id'] + ' ' + row[language]['name'] for row in CONTRACT['stages'])
