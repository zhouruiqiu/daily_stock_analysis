import apiClient from './index';
import { toCamelCase } from './utils';

export type LeaderboardItem = {
  rank?: number | null;
  strategy: string;
  displayName?: string;
  completeDays: number;
  evaluatedCount: number;
  avgReturnPct?: number | null;
  avgExcessReturnPct?: number | null;
  positiveRatePct?: number | null;
  beatBenchmarkRatePct?: number | null;
  maxAdverseExcursionPct?: number | null;
  netExcessPct?: number;
  excessVolatilityPct?: number | null;
  riskAdjustedScore?: number | null;
  underperforming?: boolean;
  unavailableDays?: number;
  failedDays?: number;
  emptyDays?: number;
  pendingDays?: number;
  lateDays?: number;
  coveragePct?: number | null;
  payoffRatio?: number | null;
  longestLossStreak?: number;
  marketBreakdown?: Array<{ regime: string; days: number; netExcessPct: number }>;
  simulation?: {
    rank?: number; returnPct: number; endingEquity: number; maxDrawdownPct: number;
    filled: number; skipped: number;
  } | null;
  sampleStatus: string;
  factorComparison?: {
    comparisonDays: number;
    topPickDeltaPct: number | null;
    factors: Array<{ factor: string; ic: number; icir: number; days: number }>;
  };
};
export type DailyPicksReport = {
  enabled: boolean; asOf: string; capital: number; pending?: string; pause: string; reduced: boolean;
  jobs: Record<string, string>; warnings: string[];
  openingReview?: { indexPct: number; changes: Record<string, number> } | null;
  curve: Array<{ day: string; nav: number; returnPct: number; dailyPct: number; benchmarkPct: number; drawdownPct: number; verified: boolean }>;
  regimes: Array<{ regime: string; batches: number; netPct: number }>;
  batches: Array<{ day: string; warnings: string[]; reason: string; picks: Array<{
    code: string; name: string; industry: string; score: number; risk: string; strategies: string[]; reason: string;
    news: string; factors: Record<string, number>; watchLow: number; watchHigh: number; breakout: number;
    delayedEntry?: boolean; entry?: number; quantity?: number; skip?: string; exit?: { day: string; reason: string; price: number };
    maxGainPct: number; maxDrawdownPct: number;
    points: Array<{ day: string; close: number; dailyPct: number; netPct: number; rawPct: number; excessPct: number; halted: boolean }>;
  }> }>;
};
export type EvaluationStatus = {
  dailyPicksEnabled?: boolean;
  review?: {
    day: string; status: string; issues?: string[]; sources?: string[]; pendingMessages: number;
    counts?: { evaluated: number; pending: number; unable: number; overdue: number };
    underperforming?: string[]; notification?: string;
    week?: { start: string; end?: string; batches: number; completed: number; failed: number };
  } | null;
  enabled: boolean; time: string; topN: number; horizons: number[]; latestRun?: { selectionDate?: string; status?: string } | null };
export type EvaluationRunList = { items: Array<{ runId: string; selectionDate: string; status: string }>; count: number };
export type EvaluationCohort = 'preopen_previous_close' | 'opening_0945' | 'intraday_1000';
export const strategyEvaluationApi = {
  async dailyPicks() {
    const { data } = await apiClient.get('/api/v1/screening/evaluation/daily-picks');
    return toCamelCase<DailyPicksReport>(data);
  },
  async status() { const { data } = await apiClient.get('/api/v1/screening/evaluation/status'); return toCamelCase(data) as EvaluationStatus; },
  async leaderboard(horizon: string, cohort: EvaluationCohort, window = 20) {
    const { data } = await apiClient.get('/api/v1/screening/evaluation/leaderboard', { params: { horizon, cohort, window } });
    return toCamelCase(data) as { horizon: string; cohort: EvaluationCohort; costBps?: number; capital?: number; upcomingBatches?: number; items: LeaderboardItem[] };
  },
  async runs() { const { data } = await apiClient.get('/api/v1/screening/evaluation/runs', { params: { limit: 10 } }); return toCamelCase(data) as EvaluationRunList; },
};
