"""Spatial graph and measurement discovery through the same registered catalog."""

from capabilities.task_catalog import benchmark
from capabilities.task_catalog.registry import graph


def templates(capability=None):
    return benchmark.selected_templates({'capability': capability})


def catalog(args, directory=None, config=None):
    if args.get('section', 'graph') == 'graph':
        return graph()
    result = benchmark.catalog({'limit': 20, **args, 'section': 'templates'})
    return {'templates': result['items'], 'total': result['total'], 'next_offset': result['next_offset']}
