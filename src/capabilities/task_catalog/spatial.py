"""The 27 source capabilities and executable, independently versioned templates."""
import json
from pathlib import Path
from functools import lru_cache
from copy import deepcopy
from capabilities.task_catalog.registry import resolve_template, synthetic_selection
from capabilities.task_catalog.registry import synthetic_templates as templates

ROOT = Path(__file__).resolve().parent / 'resources'


# Read nodes and associated data from the spatial capability graph.
@lru_cache(maxsize=1)
def _graph():
    return json.loads((ROOT / 'capability_graph.json').read_text(encoding='utf8'))


def graph():
    return deepcopy(_graph())


# Query spatial capability graph or filter templates by capability and text, returning paginated results.
def catalog(args, directory=None, config=None):
    if args.get('section', 'graph') == 'graph':
        return graph()
    capability, query = args.get('capability'), args.get('query', '').casefold()
    if query:
        identities = [row['id'] for row in templates(capability)
                      if query in json.dumps(row, ensure_ascii=False).casefold()]
        rows = synthetic_selection(capability=capability, template_ids=identities) if identities else []
    else:
        rows = synthetic_selection(capability=capability)
    offset, limit = args.get('offset', 0), args.get('limit', 20)
    results = []
    for row in rows[offset:offset+limit]:
        reference = resolve_template(row['id'], purpose='training')
        results.append({**row, **{key: reference[key] for key in
                                  ('contract_id', 'contract_version', 'generation_config')}})
    return {'purpose': 'training', 'templates': results, 'total': len(rows),
            'next_offset': offset+limit if offset+limit < len(rows) else None}
