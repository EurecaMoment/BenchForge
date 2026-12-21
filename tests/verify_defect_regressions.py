"""Verify that every known defect has a passing test in the CI receipts."""
import argparse
import json
from pathlib import Path
from xml.etree.ElementTree import parse

ROOT = Path(__file__).resolve().parents[1]


def cases(path):
    for case in parse(path).getroot().iter('testcase'):
        if any(case.find(tag) is not None for tag in ('failure', 'error', 'skipped')):
            continue
        if case.get('file'):
            file = Path(case.get('file')).as_posix()
            yield file, case.get('name', '')
        else:
            module = case.get('classname', '').split('.')
            module = module[:-1] if len(module) > 1 and not (ROOT.joinpath(*module).with_suffix('.py')).is_file() else module
            yield '/'.join(module) + '.py', case.get('name', '')


def verify(manifest, receipts, python_only=False):
    passed = [case for receipt in receipts for case in cases(receipt)]
    missing = []
    for defect, required in manifest.items():
        for test in required:
            file, *parts = test.split('::')
            if python_only and not file.endswith('.py'):
                continue
            name = parts[-1] if parts else None
            if not any((actual == file or actual.endswith('/' + file))
                       and (name is None or title == name or title.startswith(name + '['))
                       for actual, title in passed):
                missing.append(f'{defect}: {test}')
    return missing


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipts', nargs='+', type=Path)
    parser.add_argument('--python-only', action='store_true')
    args = parser.parse_args()
    manifest = json.loads((ROOT / 'tests/defect_regressions.json').read_text())
    missing = verify(manifest, args.receipts, args.python_only)
    if missing:
        raise SystemExit('Regression receipts missing or unsuccessful:\n' + '\n'.join(missing))
    print(f'All applicable regression receipts verified ({len(manifest)} defect entries).')
