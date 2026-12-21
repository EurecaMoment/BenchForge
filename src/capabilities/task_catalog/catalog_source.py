"""Load the immutable built-in benchmark measurements."""
import json
from functools import lru_cache
from pathlib import Path


ROOT = Path(__file__).with_name('resources')


# 读取基准模板目录文档。
@lru_cache(maxsize=1)
def document():
    return json.loads((ROOT / 'benchmark_templates.json').read_text(encoding='utf-8'))


# 展开所有任务模板，并补上任务名、操作、能力链接及协议元数据。
def builtin_templates():
    return [{**template, 'task_name': task['name'], 'operation': task['operation'],
             'catalog_capability_links': task['catalog_capability_links'],
             'protocol': task['new_protocol']} for task in document()['tasks'] for template in task['templates']]
