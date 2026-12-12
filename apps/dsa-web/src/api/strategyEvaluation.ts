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
  sampleStatus: string;
  factorComparison?: {
    comparisonDays: number;
    topPickDeltaPct: number | null;
    factors: Array<{ factor: string; ic: number; icir: number; days: number }>;
  };
};
export type EvaluationStatus = { enabled: boolean; time: string; topN: number; horizons: number[]; latestRun?: { selectionDate?: string; status?: string } | null };
export type EvaluationRunList = { items: Array<{ runId: string; selectionDate: string; status: string }>; count: number };
export type EvaluationCohort = 'preopen_previous_close' | 'opening_0945' | 'intraday_1000';
export const strategyEvaluationApi = {
  async status() { const { data } = await apiClient.get('/api/v1/screening/evaluation/status'); return toCamelCase(data) as EvaluationStatus; },
  async leaderboard(horizon: string, cohort: EvaluationCohort) { const { data } = await apiClient.get('/api/v1/screening/evaluation/leaderboard', { params: { horizon, cohort, window: 20 } }); return toCamelCase(data) as { horizon: string; cohort: EvaluationCohort; costBps?: number; items: LeaderboardItem[] }; },
  async runs() { const { data } = await apiClient.get('/api/v1/screening/evaluation/runs', { params: { limit: 10 } }); return toCamelCase(data) as EvaluationRunList; },
};
