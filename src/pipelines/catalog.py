"""Discover built-in recipes and the catalogs used to compose them."""
import json
from pathlib import Path

from capabilities.benchmark_design.assessment import assessment_template
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.question_writing import contract
from capabilities.task_catalog import benchmark
from capabilities.task_catalog.registry import contract_reference
from pipelines.benchmark.design.production_steps import execution_contract

ROOT = Path(__file__).parent


# Stably read proprietary pipeline recipes from baseline and scene production directories by filename.
def pipeline_files():
    directories = (ROOT / 'benchmark/recipes', ROOT / 'scene_production/recipes')
    files = sorted((path for directory in directories for path in directory.glob('*.json')),
                   key=lambda path: path.name)
    return [json.loads(path.read_text(encoding='utf-8')) for path in files]


# Return catalogs of plan templates, protocols, pipelines, or capability templates along with execution contracts, partitioned by query.
def catalog(args, directory=None, config=None):
    section = args.get('section', 'pipelines')
    if section == 'plan_template':
        return {**assessment_template(), 'execution_contract': execution_contract()}
    if section == 'protocol':
        return benchmark.catalog(args)
    if section == 'pipelines':
        result = {
            'section': section,
            **benchmark.page(pipeline_files(), args),
            'source': benchmark.document()['meta']['version'],
        }
    elif section == 'templates':
        result = production_templates(args)
    elif section in ('capabilities', 'tasks'):
        result = benchmark.catalog(args)
    else:
        raise ValueError('section must be pipelines, capabilities, tasks, templates, protocol or plan_template')
    if section == 'templates':
        result['items'] = [{**row, 'question_authoring': contract(row.get('observation_requirements'))}
                           for row in result['items']]
    return {
        **result,
        'capability_policy': 'Catalog links select candidates; task operation and measurement variant define measured scope.',
        'question_authoring': contract(),
        'execution_contract': execution_contract(),
    }


def production_templates(args):
    """Expose runnable versions before the author commits a formal allocation."""
    from capabilities.task_catalog.execution_support import supports
    from capabilities.task_catalog.measurement_claims import claim_evidence, driver_kind

    executable_only = args.get('executable_only', False)
    if type(executable_only) is not bool:
        raise ValueError('executable_only must be a boolean')
    rows = []
    definitions = {template['id']: template for template in benchmark.selected_templates(args)}
    for template in definitions.values():
        execution = supports(template['id'])
        issue = production_binding_issue(template, execution)
        if executable_only and issue:
            continue
        readiness = {'executable': issue is None, 'driver': driver_kind(template),
                     'measurement': claim_evidence(template)}
        if issue:
            readiness.update(reason=issue, next_action=(
                'Query executable_only=true with this task_id in task_ids, '
                'or use benchforge_template_review to admit a new version.'
            ))
        rows.append({**template, 'execution': execution, 'production_readiness': readiness})
    result = benchmark.page(rows, args)
    # Use the unannotated, frozen definition for admitted and planned contract versions.
    result['items'] = [{**row, **contract_reference(row['id'], template=definitions[row['id']])}
                       for row in result['items']]
    return {'section': 'templates', 'purpose': 'evaluation', **result,
            'source': benchmark.document()['meta']['version']}
