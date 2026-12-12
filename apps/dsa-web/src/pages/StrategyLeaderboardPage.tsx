import { useEffect, useState } from 'react';
import { strategyEvaluationApi, type EvaluationCohort, type EvaluationStatus, type LeaderboardItem } from '../api/strategyEvaluation';

const pct = (value?: number | null) => value == null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
const cohorts: Array<{ value: EvaluationCohort; label: string; description: string }> = [
  { value: 'preopen_previous_close', label: '盘前策略榜', description: '使用上一交易日快照，个股和基准均从当日开盘价起算。' },
  { value: 'opening_0945', label: '开盘策略榜', description: '09:45 记录个股和同期指数，缺少同期价格的批次不排名。' },
  { value: 'intraday_1000', label: '盘中策略榜', description: '10:00 记录个股和同期指数，缺少同期价格的批次不排名。' },
];

function StrategyDetail({ item }: { item: LeaderboardItem }) {
  const comparison = item.factorComparison;
  return (
    <details className="border-t border-border px-5 py-3 text-sm">
      <summary className="cursor-pointer font-medium">
        {item.displayName || item.strategy} · {comparison?.comparisonDays
          ? `动态权重首选相对原首选 ${comparison.topPickDeltaPct?.toFixed(2)} 个百分点（${comparison.comparisonDays} 天）`
          : '动态权重样本积累中'}
      </summary>
      <p className="mt-3 text-secondary-text">
        个股平均收益 {pct(item.avgReturnPct)} · 平均超额 {pct(item.avgExcessReturnPct)} ·
        正收益率 {pct(item.positiveRatePct)} · 跑赢基准 {pct(item.beatBenchmarkRatePct)}
      </p>
      <p className="mt-1 text-secondary-text lg:hidden">
        评分 {item.riskAdjustedScore?.toFixed(2) ?? '—'} · 超额波动 {pct(item.excessVolatilityPct)} ·
        最大不利波动 {pct(item.maxAdverseExcursionPct)} · {item.completeDays} 个完整日 / {item.evaluatedCount} 个样本
      </p>
      {comparison?.factors.map(row => (
        <p key={row.factor} className="mt-2 tabular-nums">
          {row.factor} · Rank IC {row.ic.toFixed(3)} · ICIR {row.icir.toFixed(3)} · {row.days} 天
        </p>
      ))}
    </details>
  );
}

export default function StrategyLeaderboardPage() {
  const [horizon, setHorizon] = useState('5d');
  const [cohort, setCohort] = useState<EvaluationCohort>('preopen_previous_close');
  const [items, setItems] = useState<LeaderboardItem[]>([]);
  const [costBps, setCostBps] = useState<number>();
  const [status, setStatus] = useState<EvaluationStatus | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let active = true;
    Promise.all([strategyEvaluationApi.status(), strategyEvaluationApi.leaderboard(horizon, cohort)])
      .then(([nextStatus, board]) => {
        if (active) {
          setStatus(nextStatus);
          setItems(board.items || []);
          setCostBps(board.costBps);
        }
      })
      .catch((reason) => { if (active) setError(reason instanceof Error ? reason.message : '加载失败'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [cohort, horizon]);

  function changeBoard(nextCohort: EvaluationCohort, nextHorizon: string) {
    if (nextCohort === cohort && nextHorizon === horizon) return;
    setLoading(true);
    setError('');
    setCohort(nextCohort);
    setHorizon(nextHorizon);
  }

  return <div className="mx-auto max-w-7xl space-y-5 p-4 sm:p-6">
    <section className="rounded-2xl border border-border bg-card p-5">
      <h1 className="text-xl font-semibold">策略排行榜</h1>
      <p className="mt-1 text-sm text-secondary-text">
        近 20 个批次 · 至少 5 个完整选股日参与排名
        {status && ` · ${status.enabled ? '已启用' : '未启用'} · 最近批次 ${status.latestRun?.selectionDate || '—'}`}
      </p>
      <div className="mt-4 flex flex-wrap justify-between gap-3">
        <div className="grid w-full grid-cols-3 gap-1 sm:flex sm:w-auto sm:gap-2">{cohorts.map(item => (
          <button type="button" key={item.value} aria-label={item.label} aria-pressed={item.value === cohort}
            onClick={() => changeBoard(item.value, horizon)}
            className={item.value === cohort ? 'btn-primary' : 'btn-secondary'}>
            <span className="sm:hidden">{item.label.slice(0, 2)}</span>
            <span className="hidden sm:inline">{item.label}</span></button>
        ))}</div>
        <div className="flex gap-2">{['1d', '3d', '5d'].map(value => (
          <button type="button" key={value} aria-pressed={value === horizon}
            onClick={() => changeBoard(cohort, value)}
            className={value === horizon ? 'btn-primary' : 'btn-secondary'}>T+{value[0]}</button>
        ))}</div>
      </div>
      <p className="mt-3 text-sm text-secondary-text">{cohorts.find(item => item.value === cohort)?.description}</p>
    </section>
    {error ? <p role="alert" className="text-danger">{error}</p>
      : loading ? <p className="text-secondary-text">正在加载…</p>
      : items.length === 0 ? <p className="text-secondary-text">这个时段暂无评测批次。</p>
      : <>
        <section className="overflow-hidden rounded-2xl border border-border bg-card">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs tabular-nums sm:text-sm lg:whitespace-nowrap">
              <thead className="border-b border-border text-secondary-text">
                <tr>{['排名', '策略', '评分', '净超额', '超额波动', '最大不利波动', '完整天数 / 样本', '状态'].map((label, column) =>
                  <th key={label} className={`${[2, 4, 5, 6].includes(column) ? 'hidden lg:table-cell' : ''} px-2 py-3 sm:px-4`}>{label}</th>)}</tr>
              </thead>
              <tbody>{items.map(item => (
                <tr key={item.strategy} className="border-b border-border/60">
                  <td className="whitespace-nowrap px-2 py-3 sm:px-4">{item.rank ?? '—'}</td>
                  <th scope="row" className="break-words px-2 py-3 font-medium sm:px-4" title={item.strategy}>{item.displayName || item.strategy}</th>
                  <td className="hidden px-4 py-3 font-semibold lg:table-cell">{item.riskAdjustedScore?.toFixed(2) ?? '—'}</td>
                  <td className="px-2 py-3 sm:px-4">{pct(item.netExcessPct)}</td>
                  <td className="hidden px-4 py-3 lg:table-cell">{pct(item.excessVolatilityPct)}</td>
                  <td className="hidden px-4 py-3 lg:table-cell">{pct(item.maxAdverseExcursionPct)}</td>
                  <td className="hidden px-4 py-3 lg:table-cell">{item.completeDays} / {item.evaluatedCount}</td>
                  <td className="px-2 py-3 sm:px-4">
                    {item.sampleStatus === 'ranked' ? '已排名' : item.sampleStatus === 'pending'
                      ? (item.failedDays || item.unavailableDays ? '暂无完整样本' : '等待收益') : '样本不足'}
                    {item.underperforming && <p className="text-warning">最近 3 个完整日均跑输</p>}
                    {!!item.failedDays && <p className="text-warning">{item.failedDays} 批选股失败</p>}
                    {!!item.unavailableDays && <p className="text-warning">{item.unavailableDays} 批缺同期价格或无成交</p>}
                  </td>
                </tr>
              ))}</tbody>
            </table>
          </div>
          <p className="px-5 py-4 text-xs leading-5 text-secondary-text">
            评分 = 日均净超额 − 0.5 × 超额波动。每天入选股票等权，各选股日等权。
            {costBps != null && `每次买卖合计模拟成本 ${(costBps / 100).toFixed(2)}%。`}
            {cohort !== 'preopen_previous_close' && '信号当天只用收盘价估算不利波动，可能低估盘中风险。'}
          </p>
        </section>
        <section className="rounded-2xl border border-border bg-card">
          <div className="p-5">
            <h2 className="font-semibold">原始收益与动态权重对照</h2>
            <p className="mt-1 text-sm text-secondary-text">
              仅在同一批候选中比较首选股。每个因子至少有 10 天已到期的有效排名相关系数后才参与调整。对照结果不改变日常选股。
            </p>
          </div>
          {items.map(item => <StrategyDetail key={item.strategy} item={item} />)}
        </section>
      </>}
  </div>;
}
