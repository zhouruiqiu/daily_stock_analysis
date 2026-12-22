import DailyPicksPanel from '../components/DailyPicksPanel';
import { useEffect, useState } from 'react';
import { strategyEvaluationApi, type EvaluationCohort, type EvaluationStatus, type LeaderboardItem } from '../api/strategyEvaluation';

const pct = (value?: number | null) => value == null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
const cohorts: Array<{ value: EvaluationCohort; label: string; description: string }> = [
  { value: 'preopen_previous_close', label: '盘前策略榜', description: '使用上一交易日快照。行业轮动 1.1 高开 ≥ 3% 跳过，09:35 后模拟入场，其他策略按开盘价。' },
  { value: 'opening_0945', label: '开盘策略榜', description: '09:45 记录个股和同期指数，缺少同期价格的批次不排名。' },
  { value: 'intraday_1000', label: '盘中策略榜', description: '10:00 记录个股和同期指数，缺少同期价格的批次不排名。' },
];

const regimeNames: Record<string, string> = { up: '上涨', down: '下跌', neutral: '震荡', unknown: '未分类' };
const delivery: Record<string, string> = {
  sent: '渠道已接收', partial_failed: '部分渠道失败', digest_buffered: '等待合并', digest_deduped: '已在队列',
  noise_suppressed: '已抑制重复通知', failed: '失败', all_failed: '失败', no_channel: '无可用渠道',
};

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
      <p className="mt-2 text-secondary-text">
        盈亏比 {item.payoffRatio?.toFixed(2) ?? '—'} · 最长连续亏损 {item.longestLossStreak ?? '—'} 个完整日 ·
        日线覆盖率 {pct(item.coveragePct)?.replace('+', '')}
      </p>
      {!!item.marketBreakdown?.length && <p className="mt-2 text-secondary-text">
        不同市场环境的日均净超额 · {item.marketBreakdown.map(row =>
          `${regimeNames[row.regime] ?? '未分类'} ${pct(row.netExcessPct)}（${row.days} 日）`).join(' / ')}
      </p>}
      {comparison?.factors.map(row => (
        <p key={row.factor} className="mt-2 tabular-nums">
          {row.factor} · Rank IC {row.ic.toFixed(3)} · ICIR {row.icir.toFixed(3)} · {row.days} 天
        </p>
      ))}
    </details>
  );
}

export default function StrategyLeaderboardPage() {
  const [requested, setHorizon] = useState('');
  const [windowSize, setWindowSize] = useState(20);
  const [capital, setCapital] = useState<number>();
  const [upcoming, setUpcoming] = useState(0);
  const [simulation, setSimulation] = useState(false);
  const [cohort, setCohort] = useState<EvaluationCohort>('preopen_previous_close');
  const [items, setItems] = useState<LeaderboardItem[]>([]);
  const [costBps, setCostBps] = useState<number>();
  const [status, setStatus] = useState<EvaluationStatus | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const horizons = status?.horizons?.length ? status.horizons : [1, 3, 5];
  const horizon = requested || `${Math.max(...horizons)}d`;
  const review = status?.review;
  const simulated = [...items].sort((a, b) =>
    (a.simulation?.rank ?? Number.MAX_SAFE_INTEGER) - (b.simulation?.rank ?? Number.MAX_SAFE_INTEGER));
  useEffect(() => {
    let active = true;
    strategyEvaluationApi.status()
      .then(result => { if (active) setStatus(result); })
      .catch(reason => {
        if (active) {
          setError(reason instanceof Error ? reason.message : '加载配置失败');
          setLoading(false);
        }
      });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    if (!status) return;
    let active = true;
    strategyEvaluationApi.leaderboard(horizon, cohort, windowSize)
      .then(board => {
        if (active) {
          setItems(board.items || []);
          setCostBps(board.costBps);
          setCapital(board.capital);
          setUpcoming(board.upcomingBatches ?? 0);
        }
      })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : '加载失败'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [cohort, horizon, status, windowSize]);

  function changeBoard(nextCohort: EvaluationCohort, nextHorizon: string) {
    if (nextCohort === cohort && nextHorizon === horizon) return;
    setLoading(true);
    setError('');
    setCohort(nextCohort);
    setHorizon(nextHorizon);
  }

  return <div className="mx-auto max-w-7xl space-y-5 p-4 sm:p-6">
    {status?.dailyPicksEnabled && <DailyPicksPanel />}
    <section className="rounded-2xl border border-border bg-card p-5">
      <h1 className="text-xl font-semibold">策略排行榜</h1>
      <p className="mt-1 text-sm text-secondary-text">
        近 {windowSize} 个到期批次{!loading && !error && upcoming > 0 && ` · 另有 ${upcoming} 批未到期`} · 至少 5 个完整选股日参与排名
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
        <div className="flex flex-wrap gap-2">
          <select aria-label="观察窗口" className="rounded-lg border border-border bg-card px-2 text-sm"
            value={windowSize} onChange={event => {
              setLoading(true);
              setError('');
              setWindowSize(Number(event.target.value));
            }}>
            {[5, 20, 60].map(value => <option key={value} value={value}>最近到期 {value} 批</option>)}
          </select>
          {horizons.map(day => `${day}d`).map(value => (
          <button type="button" key={value} aria-pressed={value === horizon}
            onClick={() => changeBoard(cohort, value)}
            className={value === horizon ? 'btn-primary' : 'btn-secondary'}>T+{value[0]}</button>
        ))}</div>
      </div>
      <p className="mt-3 text-sm text-secondary-text">{cohorts.find(item => item.value === cohort)?.description}</p>
    </section>
    {review && <section className="rounded-2xl border border-border bg-card p-5 text-sm">
      <h2 className="font-semibold">收盘检查 · {review.day}</h2>
      <p className="mt-2 text-secondary-text">
        {review.status === 'running' ? '检查中' : review.status === 'failed' ? '检查失败'
          : review.issues?.length ? review.issues.join(' · ') : '批次与收益检查正常'}
      </p>
      <p className="mt-1 text-secondary-text">
        行情 {review.sources?.join(' / ') || '暂无记录'} · 本次完成收益 {review.counts?.evaluated ?? '—'} 项 ·
        待发消息 {review.pendingMessages} 条 {review.notification && ` · 复盘推送 ${delivery[review.notification] ?? '未确认'}`}
      </p>
      {!!review.underperforming?.length && <p className="mt-2 text-warning">
        连续 3 个完整日跑输基准 · {review.underperforming.join('、')}
      </p>}
      {review.week && <p className="mt-2">周复盘 {review.week.start} 至 {review.week.end ?? review.day} · {review.week.batches} 批 ·
        策略完成 {review.week.completed} 次 · 失败 {review.week.failed} 次</p>}
    </section>}
    <div className="flex gap-2">
      <button className={simulation ? 'btn-secondary' : 'btn-primary'} type="button"
        aria-pressed={!simulation} onClick={() => setSimulation(false)}>策略评分</button>
      <button className={simulation ? 'btn-primary' : 'btn-secondary'} type="button"
        aria-pressed={simulation} onClick={() => setSimulation(true)}>模拟资金榜</button>
    </div>
    {error ? <p role="alert" className="text-danger">{error}</p>
      : loading ? <p className="text-secondary-text">正在加载…</p>
      : items.length === 0 ? <p className="text-secondary-text">这个时段暂无评测批次。</p>
      : <>
        {simulation ? <section className="rounded-2xl border border-border bg-card">
          <div className="overflow-x-auto">
            <table className="block w-full text-left text-sm tabular-nums md:table md:whitespace-nowrap">
              <thead className="hidden md:table-header-group"><tr>{['排名', '策略', '累计收益', '期末权益', '结算最大回撤', '成交 / 资金不足', '完整日'].map(label =>
                <th className="px-4 py-3" key={label}>{label}</th>)}</tr></thead>
              <tbody className="block md:table-row-group">{simulated.map(item => {
                  const account = item.simulation;
                  return <tr key={item.strategy} className="grid grid-cols-2 gap-3 border-t border-border/60 p-4 first:border-0 md:table-row">
                    <td className="hidden md:table-cell md:px-4 md:py-3">{account?.rank ?? '—'}</td>
                    <th className="font-semibold md:px-4 md:py-3">
                      <span className="mr-2 text-secondary-text md:hidden">{account?.rank ?? '—'}</span>
                      {item.displayName || item.strategy}</th>
                    <td className="text-right font-semibold md:px-4 md:py-3 md:text-left">{pct(account?.returnPct)}</td>
                    <td className="md:px-4 md:py-3"><span className="block text-xs text-secondary-text md:hidden">期末权益</span>
                      {account?.endingEquity.toLocaleString('zh-CN', { minimumFractionDigits: 2 }) ?? '—'}</td>
                    <td className="md:px-4 md:py-3"><span className="block text-xs text-secondary-text md:hidden">结算最大回撤</span>
                      {account ? `${account.maxDrawdownPct.toFixed(2)}%` : '—'}</td>
                    <td className="md:px-4 md:py-3"><span className="block text-xs text-secondary-text md:hidden">成交 / 资金不足</span>
                      {account ? `${account.filled} / ${account.skipped}` : '—'}</td>
                    <td className="md:px-4 md:py-3"><span className="block text-xs text-secondary-text md:hidden">完整日</span>
                      {item.completeDays}</td>
                  </tr>;
                })}</tbody>
            </table>
          </div>
          <p className="px-5 py-4 text-xs leading-5 text-secondary-text">
            每种策略独立模拟，初始资金 {capital?.toLocaleString('zh-CN')} 元，分 {Number(horizon[0]) + 1} 份，每批等额分配、按 100 股取整。
            往返成本 {((costBps ?? 0) / 100).toFixed(2)}%。只回放已完整结算的批次，未平仓按成本记账，回撤仅反映结算变化。
            无成交量或缺数据的批次不参与，未模拟涨跌停排队和分红。至少 5 个完整日且有成交才排名。
          </p>
        </section> : <section className="overflow-hidden rounded-2xl border border-border bg-card">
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
                    {item.sampleStatus === 'ranked' ? '已排名' : item.sampleStatus === 'empty' ? '无符合条件的标的'
                      : item.sampleStatus === 'pending'
                        ? (item.pendingDays ? '等待收益' : '暂无完整样本') : '样本不足'}
                    {!!item.emptyDays && <p>{item.emptyDays} 批空选</p>}
                    {!!item.lateDays && <p className="text-warning">{item.lateDays} 批开盘后完成，已排除</p>}
                    {item.coveragePct != null && item.coveragePct < 100 && <p className="text-warning">
                      日线覆盖 {item.coveragePct.toFixed(1)}%
                    </p>}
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
        </section>}
        <section className="rounded-2xl border border-border bg-card">
          <div className="p-5">
            <h2 className="font-semibold">原始收益与动态权重对照</h2>
            <p className="mt-1 text-sm text-secondary-text">
              市场环境按照选股快照涨跌幅中位数划分，±0.5% 以内为震荡。盈亏比按完整日扣费后的平均盈利与平均亏损绝对值计算。仅在同一批候选中比较首选股。每个因子至少有 10 天已到期的有效排名相关系数后才参与调整。对照结果不改变日常选股。
            </p>
          </div>
          {items.map(item => <StrategyDetail key={item.strategy} item={item} />)}
        </section>
      </>}
  </div>;
}
