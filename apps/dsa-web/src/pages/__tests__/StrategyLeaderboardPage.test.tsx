import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import StrategyLeaderboardPage from '../StrategyLeaderboardPage';

const { status, leaderboard } = vi.hoisted(() => ({
  status: vi.fn(),
  leaderboard: vi.fn(),
}));

vi.mock('../../api/strategyEvaluation', () => ({
  strategyEvaluationApi: { status, leaderboard },
}));

beforeEach(() => {
  vi.clearAllMocks();
  status.mockResolvedValue({ enabled: true, latestRun: { selectionDate: '2026-08-31' } });
  leaderboard.mockResolvedValue({ items: [] });
});

it('loads separate cohort boards and switches to opening board', async () => {
  render(<StrategyLeaderboardPage />);

  await waitFor(() => expect(leaderboard).toHaveBeenCalledWith('5d', 'preopen_previous_close'));
  fireEvent.click(screen.getByRole('button', { name: '开盘策略榜' }));

  await waitFor(() => expect(leaderboard).toHaveBeenLastCalledWith('5d', 'opening_0945'));
  expect(screen.getByText(/09:45/)).toBeInTheDocument();
});

it('shows simulated costs, missing observations and the held-out comparison', async () => {
  leaderboard.mockResolvedValue({ costBps: 15, items: [{
    strategy: 'alpha', completeDays: 12, evaluatedCount: 36, sampleStatus: 'ranked', rank: 1,
    netExcessPct: 1.22, unavailableDays: 2, underperforming: true,
    factorComparison: { comparisonDays: 2, topPickDeltaPct: 0.41, factors: [] },
  }] });
  render(<StrategyLeaderboardPage />);
  expect(await screen.findByText('+1.22%')).toBeInTheDocument();
  expect(screen.getByText(/模拟成本 0.15%/)).toBeInTheDocument();
  expect(screen.getByText(/2 批缺同期价格/)).toBeInTheDocument();
  expect(screen.getByText(/0.41 个百分点/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'T+5' }));
  expect(screen.getByText(/最近 3 个完整日均跑输/)).toBeInTheDocument();
});
