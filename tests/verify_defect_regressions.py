"""Verify that every known defect has a passing test in the CI receipts."""
import argparse
import json
from pathlib import Path
from xml.etree.ElementTree import parse

ROOT = Path(__file__).resolve().parents[1]


def cases(path):
    for case in parse(path).getroot().iter('testcase'):
        title = case.get('name', '')
        classname = case.get('classname', '')
        file = case.get('file')
        if file:
            file = Path(file).as_posix()
            module = Path(file).with_suffix('').as_posix().replace('/', '.')
            prefix = next((candidate + '.' for candidate in
                           (module, classname.split('.')[0] + '.' + Path(file).stem)
                           if classname.startswith(candidate + '.')), '')
            scope = classname.removeprefix(prefix).split('.') if prefix else []
        else:
            parts = classname.split('.')
            for end in range(len(parts), 0, -1):
                file = '/'.join(parts[:end]) + '.py'
                if (ROOT / file).is_file():
                    break
            else:
                continue
            scope = parts[end:]
        passed = all(case.find(tag) is None for tag in ('failure', 'error', 'skipped'))
        yield file, '::'.join([*scope, title]), passed


def verify(manifest, receipts, python_only=False):
    observed = [case for receipt in receipts for case in cases(receipt)]
    missing = []
    for defect, required in manifest.items():
        for test in required:
            file, _, name = test.partition('::')
            if python_only and not file.endswith('.py'):
                continue
            outcomes = [
                passed for actual, title, passed in observed
                if (actual == file or actual.endswith('/' + file))
                and (not name or title == name or (file.endswith('.py') and title.startswith(name + '[')))
            ]
            if not outcomes or not all(outcomes):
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
