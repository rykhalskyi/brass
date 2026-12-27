import { activeRunCount, runStatusTone } from './monitor.page';
import type { RunList } from '../api/api-client';

describe('Monitor helpers', () => {
  it('maps run statuses to visual tones', () => {
    expect(runStatusTone('completed')).toBe('ok');
    expect(runStatusTone('running')).toBe('neutral');
    expect(runStatusTone('waiting_approval')).toBe('warn');
    expect(runStatusTone('failed')).toBe('bad');
    expect(runStatusTone('cancelled')).toBe('bad');
    expect(runStatusTone('unknown')).toBe('neutral');
  });

  it('counts active and waiting runs only', () => {
    const runs = {
      total: 4,
      items: [
        { status: 'running' },
        { status: 'waiting_approval' },
        { status: 'cancelling' },
        { status: 'completed' },
      ],
    } as RunList;
    expect(activeRunCount(runs)).toBe(3);
    expect(activeRunCount(null)).toBe(0);
  });
});
