import assert from 'node:assert/strict';
import {mkdtemp, writeFile, rm, rename} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {jsonLines} from './json_lines.mjs';

test('shared JSONL iteration preserves indices and closes on early return, bad input and abort', async t => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'benchforge-jsonl-'));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const file = path.join(directory, 'rows.jsonl');
  await writeFile(file, '\n{"value":1}\n\n{"value":2}\n');
  const records = [];
  for await (const row of jsonLines(file)) records.push(row);
  assert.deepEqual(records, [{row: {value: 1}, index: 0}, {row: {value: 2}, index: 1}]);
  const early = jsonLines(file);
  await early.next();
  await early.return();
  await rename(file, file + '.moved');
  await writeFile(file, '{"value":1}\n{broken}\n');
  const invalid = jsonLines(file);
  await invalid.next();
  await assert.rejects(invalid.next(), SyntaxError);
  const controller = new AbortController();
  const cancelled = jsonLines(file, controller.signal);
  await cancelled.next();
  controller.abort();
  await assert.rejects(cancelled.next(), {name: 'AbortError'});
});
