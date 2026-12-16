import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import StrategyLeaderboardPage from '../StrategyLeaderboardPage';

const { status, leaderboard, dailyPicks } = vi.hoisted(() => ({
  status: vi.fn(),
  dailyPicks: vi.fn(),
  leaderboard: vi.fn(),
}));

vi.mock('../../api/strategyEvaluation', () => ({
  strategyEvaluationApi: { status, leaderboard, dailyPicks },
}));

beforeEach(() => {
  vi.clearAllMocks();
  status.mockResolvedValue({ enabled: true, latestRun: { selectionDate: '2026-08-31' } });
  leaderboard.mockResolvedValue({ items: [] });
});

it('loads separate cohort boards and switches to opening board', async () => {
  render(<StrategyLeaderboardPage />);

  await waitFor(() => expect(leaderboard).toHaveBeenCalledWith('5d', 'preopen_previous_close', 20));
  fireEvent.click(screen.getByRole('button', { name: '开盘策略榜' }));

  await waitFor(() => expect(leaderboard).toHaveBeenLastCalledWith('5d', 'opening_0945', 20));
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


it('uses enabled horizons and presents the cash replay separately', async () => {
  status.mockResolvedValue({ enabled: true, horizons: [1, 3], review: {
    day: '2026-12-14', status: 'completed', pendingMessages: 0,
    week: { start: '2026-12-07', end: '2026-12-11', batches: 15, completed: 82, failed: 3 },
  } });
  leaderboard.mockResolvedValue({ capital: 100000, upcomingBatches: 3, items: [{
    strategy: 'alpha', completeDays: 5, sampleStatus: 'ranked', lateDays: 1,
    simulation: { rank: 1, endingEquity: 101000, returnPct: 1, maxDrawdownPct: 2, filled: 7, skipped: 2 },
  }] });
  render(<StrategyLeaderboardPage />);
  expect(await screen.findByText(/1 批开盘后完成/)).toBeInTheDocument();
  expect(screen.getByText(/另有 3 批未到期/)).toBeInTheDocument();
  expect(screen.getByText(/周复盘 2026-12-07 至 2026-12-11/)).toBeInTheDocument();
  expect(leaderboard).toHaveBeenCalledWith('3d', 'preopen_previous_close', 20);
  expect(screen.queryByRole('button', { name: 'T+5' })).toBeNull();
  fireEvent.change(screen.getByLabelText('观察窗口'), { target: { value: '60' } });
  await waitFor(() => expect(leaderboard).toHaveBeenLastCalledWith('3d', 'preopen_previous_close', 60));
  fireEvent.click(screen.getByRole('button', { name: '模拟资金榜' }));
  expect(await screen.findByText('101,000.00')).toBeInTheDocument();
  expect(screen.getByText('7 / 2')).toBeInTheDocument();
});

it('keeps T+5 holding and simulated exit returns distinct on the daily panel', async () => {
  status.mockResolvedValue({ enabled: true, dailyPicksEnabled: true });
  dailyPicks.mockResolvedValue({
    enabled: true, asOf: '2026-12-15', capital: 100000, warnings: [], jobs: {}, curve: [], regimes: [],
    batches: [{ day: '2026-12-08', warnings: [], picks: [{
      code: '600036', name: '招商银行', score: 80, strategies: ['趋势'], news: '公告', reason: '筛选结果',
      points: Array.from({ length: 6 }, (_, i) => ({
        day: String(i), rawPct: i * 2, netPct: i ? -5.15 : 0, excessPct: i, dailyPct: 0,
      })),
      exit: { day: '2026-12-09', reason: '止损', price: 19 },
    }] }],
  });
  render(<StrategyLeaderboardPage />);
  expect(await screen.findByText('每日模拟推荐')).toBeInTheDocument();
  expect(screen.getByText('今日尚无发布记录')).toBeInTheDocument();
  expect(screen.getByRole('columnheader', { name: 'T+5' })).toBeInTheDocument();
  expect(screen.getByText('+10.00%')).toBeInTheDocument();
  expect(screen.getAllByText('-5.15%')).toHaveLength(5);
});
