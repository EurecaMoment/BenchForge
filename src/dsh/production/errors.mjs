import {HarnessError} from '@deepseek-ai/dsh-error';

export class ProductionIncompleteError extends HarnessError {
  /** Mark production tasks as continuously ended but incomplete, retaining existing tasks and artifacts for subsequent repair. */
  constructor(message) {
    super(message || 'BenchForge task is incomplete; the model terminated consecutively without progressing to a deliverable or explicitly blocked state. Task and artifacts are preserved; review actual missing items and continue.',
      'BENCHFORGE_PRODUCTION_INCOMPLETE');
  }
}
