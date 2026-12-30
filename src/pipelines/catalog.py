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
    if section == 'template_inventory':
        return template_inventory(args)
    if section == 'pipelines':
        result = {
            'section': section,
            **benchmark.page(pipeline_files(), args),
            'source': benchmark.document()['meta']['version'],
        }
    elif section == 'templates':
        result = production_templates(args)
    elif section in ('capabilities', 'tasks'):
        result = benchmark.catalog(args, binding_issue=production_binding_issue)
    else:
        raise ValueError('section must be pipelines, capabilities, tasks, templates, template_inventory, protocol or plan_template')
    if section == 'templates':
        from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template
        from capabilities.dataset_authoring.label_domains import native_domain
        from capabilities.task_catalog.observation_contracts import default_observation_requirements

        for row in result['items']:
            requirements = default_observation_requirements(row['id'], row.get('observation_requirements'))
            if requirements is not None:
                row['observation_requirements'] = requirements
            authoring = contract(requirements)
            if row.get('reasoning_contract'):
                authoring['required_fields'].append('difficulty')
            if input_contract := contract_for_template(row['id']):
                authoring['assessment_input_contract'] = input_contract
            if 'operator_program' not in row and row['output_kind'] in ('label', 'label_or_unknown'):
                labels = native_domain(row['id'], {})
                if labels:
                    authoring['native_answer_labels'] = list(labels)
            row['question_authoring'] = authoring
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
    result = benchmark.template_page(rows, args)
    # Use the unannotated, frozen definition for admitted and planned contract versions.
    result['items'] = [{**row, **contract_reference(row['id'], template=definitions[row['id']])}
                       for row in result['items']]
    return {'section': 'templates', **result,
            'source': benchmark.document()['meta']['version']}


def template_inventory(args):
    """Discover every template in one registry, including workspace-scoped versions."""
    from capabilities.task_catalog.execution_support import supports
    from capabilities.task_catalog.registry import resolve_template
    from capabilities.task_catalog.template_admission import approved_templates, planned_templates

    executable_only = args.get('executable_only', False)
    if type(executable_only) is not bool:
        raise ValueError('executable_only must be a boolean')

    pending = set(planned_templates())
    if pending:
        pending -= {template['id'] for template in approved_templates(benchmark.catalog_definitions())}
    rows = {}
    for template in benchmark.all_templates():
        tid = template['id']
        issue = production_binding_issue(template, supports(tid))
        rows[tid] = {
            'id': tid, 'title': template['title'], 'task_id': template['task_id'],
            'capability_ids': [link['id'] for link in template['catalog_capability_links']],
            'binding_status': 'planned' if tid in pending else ('blocked' if issue else 'bindings_ready'),
            **({'binding_issue': issue} if issue else {}),
            **({'world_program': template['world_program']} if template.get('world_program') else {}),
            **contract_reference(tid, template=template),
        }
    planner_available = sum(row['binding_status'] == 'bindings_ready' for row in rows.values())
    selected = {tid if tid in rows else resolve_template(tid)['contract_id'] for tid in args.get('template_ids', [])}
    capabilities = {benchmark.capability_id(value) for value in args.get('capabilities', [])}
    if args.get('capability'):
        capabilities.add(benchmark.capability_id(args['capability']))
    task_ids = set(args.get('task_ids', []))
    matching = [row for _, row in sorted(rows.items())
                if (not selected or row['id'] in selected)
                and (not executable_only or row['binding_status'] == 'bindings_ready')
                and (not capabilities or capabilities.intersection(row['capability_ids']))
                and (not task_ids or row['task_id'] in task_ids)]
    return {
        'section': 'template_inventory', 'source': benchmark.document()['meta']['version'],
        'canonical_contracts': len(rows),
        'workbench_executable_contracts': planner_available,
        'selection_rule': 'For pipeline_plan, choose binding_status=bindings_ready or request executable_only=true.',
        **benchmark.template_page(matching, args),
    }
