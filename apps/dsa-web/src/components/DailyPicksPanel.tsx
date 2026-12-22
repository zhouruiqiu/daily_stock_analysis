import { useEffect, useState } from 'react';
import { strategyEvaluationApi, type DailyPicksReport } from '../api/strategyEvaluation';

const pct = (n: number) => `${n > 0 ? '+' : ''}${n.toFixed(2)}%`;
const regimes: Record<string, string> = { up: '上涨', neutral: '震荡', down: '下跌', unknown: '未分类' };
const factors: Record<string, string> = {
  history: '历史', technical: '技术', flow: '资金', sector: '板块', financial: '财务', news: '消息', market: '市场',
};

function EquityCurve({ curve }: Pick<DailyPicksReport, 'curve'>) {
  const values = curve.flatMap(p => [p.returnPct, p.benchmarkPct]);
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
  const y = (v: number) => 112 - (v - min) * 100 / (max - min || 1);
  const points = (key: 'returnPct' | 'benchmarkPct') => curve.map((p, i) =>
    `${i * 600 / (curve.length - 1)},${y(p[key])}`).join(' ');
  if (curve.length < 2) return null;
  return <div className="mt-4 rounded-xl bg-base p-3 text-xs text-secondary-text">
    <div className="flex justify-between"><span>{pct(max)}</span>
      <span><span className="text-cyan-500">━ 模拟组合</span><span className="ml-4 text-amber-500">┄ 沪深300</span></span></div>
    <svg className="h-32 w-full" viewBox="0 0 600 124" preserveAspectRatio="none" role="img" aria-label="模拟组合和沪深300累计收益曲线">
      <path d={`M0 ${y(0)}H600`} stroke="currentColor" opacity=".4" />
      <polyline points={points('benchmarkPct')} fill="none" stroke="currentColor" strokeDasharray="5 4" strokeWidth="2" className="text-amber-500" />
      <polyline points={points('returnPct')} fill="none" stroke="currentColor" strokeWidth="2.5" className="text-cyan-500" />
    </svg>
    <div className="flex justify-between"><span>{pct(min)} · {curve[0].day}</span><span>{curve[curve.length - 1].day}</span></div>
  </div>;
}

export default function DailyPicksPanel({ compact = false }: { compact?: boolean }) {
  const [data, setData] = useState<DailyPicksReport | null>(null);
  const [failed, setFailed] = useState(false);
  const [history, setHistory] = useState(false);
  useEffect(() => {
    let active = true;
    strategyEvaluationApi.dailyPicks().then(result => { if (active) setData(result); })
      .catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, []);
  if (failed) return <p role="alert" className="p-4 text-sm text-warning">模拟推荐暂时无法读取</p>;
  if (!data?.enabled) return null;
  const latest = data.curve[data.curve.length - 1];
  const today = data.batches.find(b => b.day === data.asOf);
  const visible = history ? data.batches : data.batches.slice(0, 6);
  return <section className="space-y-4 rounded-2xl border border-border bg-card p-5 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-lg font-semibold">每日模拟推荐</h2>
      <span className="text-xs text-secondary-text">{data.asOf} · 09:15 发布 · 仅模拟</span>
    </div>
    <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
      {[
        ['模拟净值', (latest?.nav ?? data.capital).toLocaleString('zh-CN', { minimumFractionDigits: 2 })],
        ['组合累计', latest ? pct(latest.returnPct) : '—'], ['沪深300', latest ? pct(latest.benchmarkPct) : '—'],
        ['当前回撤', latest ? pct(latest.drawdownPct) : '—'],
      ].map(([label, value]) => <div key={label} className="rounded-xl bg-base p-3">
        <p className="text-xs text-secondary-text">{label}</p><p className="mt-1 text-lg font-semibold tabular-nums">{value}</p>
      </div>)}
    </div>
    {latest && <p className="text-xs text-secondary-text">截至 {latest.day} · 当日 {pct(latest.dailyPct)} · {latest.verified ? '已复核' : '初算'}</p>}
    {data.pause && <p className="text-warning">{data.pause}{data.pending && ` · ${data.pending}`}</p>}
    {data.reduced && <p className="text-warning">本周按 40% 总仓位上限控制新开仓。</p>}
    {Object.values(data.jobs).includes('failed') && <p className="text-warning">今日有任务未成功，请检查行情或推送记录。</p>}
    {!!data.warnings.length && <details className="text-xs text-warning">
      <summary className="cursor-pointer">{data.warnings[data.warnings.length - 1]}</summary>
      {data.warnings.slice(0, -1).map(w => <p key={w}>{w}</p>)}
    </details>}
    {!compact && <EquityCurve curve={data.curve} />}
    <div>
      <h3 className="font-semibold">今日名单</h3>
      {data.openingReview && <p className="mt-2 text-xs text-secondary-text">09:45 复核 · 沪深300 {pct(data.openingReview.indexPct)}</p>}
      {!today?.picks.length && <p className="mt-2 text-secondary-text">{today?.reason || '今日尚无发布记录'}</p>}
      {!!today?.warnings.length && <p className="mt-2 text-xs text-warning">{today.warnings.join(' · ')}</p>}
      <div className="mt-2 grid gap-3 lg:grid-cols-3">{today?.picks.map(p =>
        <div className="min-w-0 space-y-2 rounded-xl border border-border p-3" key={p.code}>
          <div className="flex justify-between gap-2"><strong>{p.name} {p.code}</strong><span>{p.score.toFixed(1)} 分</span></div>
          <p>{p.industry} · 风险{p.risk} · {p.strategies.join('、')}</p>
          <p className="text-xs">观察 {p.watchLow}–{p.watchHigh} · 突破参考 {p.breakout}</p>
          {data.openingReview?.changes[p.code] != null && <p>09:45 涨跌 {pct(data.openingReview.changes[p.code])}</p>}
          {p.delayedEntry && <p className="text-xs text-secondary-text">高开 ≥ 3% 跳过 · 09:35 后模拟</p>}
          <p>{p.skip || (p.entry ? `模拟入场 ${p.entry} · ${p.quantity} 股` : '待确认入场')}</p>
          <details><summary className="cursor-pointer text-secondary-text">入选依据与消息</summary>
            <div className="mt-2 space-y-2 break-words text-xs"><p>{p.reason}</p><p>{p.news}</p>
              <p>{Object.entries(p.factors).map(([k, v]) => `${factors[k] || k} ${v}`).join(' · ')}</p></div>
          </details>
        </div>)}</div>
    </div>
    {!compact && <>
      <div className="flex items-center justify-between gap-2">
        <h3 className="font-semibold">{history ? '历史批次' : '近六批 · 含到期日'}</h3>
        {data.batches.length > 6 && <button type="button" className="btn-secondary" onClick={() => setHistory(!history)}>
          {history ? '收起历史' : '查看历史'}</button>}
      </div>
      <p className="text-xs text-secondary-text">每格上行为持续持有收益，下行为风控净收益。T+0 从模拟入场价算起，后续按交易日计算。点击股票查看详情。</p>
      <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-right text-xs tabular-nums">
        <thead><tr className="text-secondary-text"><th className="py-2 text-left">推荐日期 / 股票</th>
          {[0, 1, 2, 3, 4, 5].map(i => <th key={i} className="px-2">T+{i}</th>)}<th>持有超额 / 退出</th></tr></thead>
        <tbody>{visible.map(b => b.picks.length ? b.picks.map(p => {
          const last = p.points[p.points.length - 1];
          return <tr key={b.day + p.code} className="border-t border-border">
            <td className="py-3 text-left"><details><summary className="cursor-pointer">{b.day} · {p.name}</summary>
              <div className="mt-2 max-w-60 space-y-1 whitespace-normal text-secondary-text">
                <p>{p.code} · {p.score} 分 · {p.strategies.join('、')}</p><p>{p.reason}</p><p>{p.news}</p>
                {p.entry && <p>{p.delayedEntry ? '09:35 后入场' : '开盘'} {p.entry} · 最高收益 {pct(p.maxGainPct)} · 最大收盘回撤 {pct(p.maxDrawdownPct)}</p>}
                {p.points.map(pt => <p key={pt.day}>{pt.day} 收 {pt.close} · 当日 {pct(pt.dailyPct)} {pt.halted && '停牌'}</p>)}
                {p.exit && <p>{p.exit.day} · {p.exit.reason} {p.exit.price}</p>}
              </div></details></td>
            {[0, 1, 2, 3, 4, 5].map(i => <td key={i} className="px-2">{p.points[i]
              ? <>{pct(p.points[i].rawPct)}<br /><span className="text-secondary-text">{pct(p.points[i].netPct)}</span></> : '—'}</td>)}
            <td>{last ? pct(last.excessPct) : '—'}<br />{p.skip || p.exit?.reason || (p.entry ? '跟踪中' : '待确认')}</td>
          </tr>;
        }) : <tr key={b.day}><td colSpan={8} className="border-t border-border py-2 text-left text-secondary-text">{b.day} · {b.reason}</td></tr>)}</tbody>
      </table></div>
      {!!data.regimes.length && <p className="text-xs text-secondary-text">按盘前环境统计 T+5 各批平均风控收益 · {data.regimes.map(r =>
        `${regimes[r.regime]} ${r.batches} 批 ${pct(r.netPct)}`).join(' · ')}</p>}
    </>}
  </section>;
}
