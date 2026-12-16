import DailyPicksPanel from '../components/DailyPicksPanel';
import { useEffect, useState } from 'react';
import { portfolioApi } from '../api/portfolio';
import type { PortfolioTradingPlanResponse } from '../types/portfolio';

const money = (value?: number | null) => value == null ? '-' : `¥${value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const pct = (value?: number | null) => value == null ? '-' : `${value.toFixed(2)}%`;
const actionLabel: Record<string, string> = {
  hold: '持有', observe: '观察', reduce: '建议减仓', exit: '建议退出',
  add_if_confirmed: '条件确认后可加仓', blocked: '已阻止',
};
const riskLabel: Record<string, string> = {
  unknown: '估值待确认', normal: '正常', caution: '警惕', defensive: '防守', drawdown_lock: '回撤锁定',
};

export default function TradingPlanPage() {
  return <><div className="mx-auto max-w-7xl px-4 pt-4 sm:px-6"><DailyPicksPanel compact /></div><PersonalPlan /></>;
}

function PersonalPlan() {
  const [plan, setPlan] = useState<PortfolioTradingPlanResponse | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    portfolioApi.getTradingPlan()
      .then(value => { if (active) setPlan(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : '交易计划加载失败'); });
    return () => { active = false; };
  }, []);

  if (error) return <div className="m-6 rounded-xl border border-danger/30 bg-danger/10 p-5 text-danger">{error}</div>;
  if (!plan) return <p className="p-6 text-secondary-text">正在生成交易计划...</p>;

  const valid = plan.valuationValid !== false;
  const trend: Record<string, string> = {
    sustained_up: '持续上涨', neutral: '中性', sustained_down: '持续下跌', unknown: '样本不足或过期',
  };
  const week = plan.weeklyReview;
  const metrics = [
    ['净资产', valid ? money(plan.totalEquity) : '待确认'], ['当前仓位', valid ? pct(plan.exposurePct) : '待确认'],
    ['目标仓位', pct(plan.targetExposurePct)], ['现金比例', valid ? pct(plan.cashPct) : '待确认'],
    ['净值高点', money(plan.peakEquity)], [valid ? '当前回撤' : '上次有效回撤', pct(plan.drawdownPct)],
  ];
  return <div className="mx-auto max-w-7xl space-y-6 p-4 sm:p-6">
    <section className="rounded-2xl border border-border bg-card p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div><h1 className="text-xl font-semibold">组合交易计划</h1><p className="mt-1 text-sm text-secondary-text">只读风险管理建议，不连接券商、不提供下单入口。</p></div>
        <span className="rounded-full border border-border px-3 py-1 text-sm">风险状态：{riskLabel[plan.riskState] || plan.riskState}</span>
      </div>
      <div className="mt-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{metrics.map(([label, value]) => <div key={label} className="rounded-xl bg-base p-4"><p className="text-xs text-secondary-text">{label}</p><p className="mt-1 text-lg font-semibold">{value}</p></div>)}</div>
      <p className="mt-4 text-xs text-secondary-text">数据日期：{plan.asOf} · 生成时间：{new Date(plan.generatedAt).toLocaleString('zh-CN')}</p>
    </section>

    {plan.marketState && <p className="text-sm text-secondary-text">
      大盘 {trend[plan.marketState] || '待确认'} · {plan.newPositionsAllowed ? '可评估新增仓位' : '暂停新增仓位'}
    </p>}
    {plan.weeklyReduced && <p className="text-sm text-warning">本周风险限制生效，目标仓位上限为 {pct(plan.targetExposurePct)}。</p>}
    {week && <section className="rounded-2xl border border-border bg-card p-5 text-sm">
      <h2 className="font-semibold">本周成交复盘 · {week.start} 至 {week.end}</h2>
      <p className="mt-2 text-secondary-text">按已记录成交计算净股数变化，不含送转。
        {week.riskState && ` 最新有效风险状态为${riskLabel[week.riskState]}。`}</p>
      <div className="mt-3 flex flex-wrap gap-2">{week.netTrades.length ? week.netTrades.map(row =>
        <span className="rounded-lg bg-base px-3 py-2 tabular-nums" key={row.symbol}>
          {row.symbol} · {row.change > 0 ? '+' : ''}{row.change} 股
        </span>) : '本周暂无成交记录'}</div>
    </section>}
    {plan.portfolioBlockingReasons.length ? <section className="rounded-2xl border border-warning/30 bg-warning/10 p-5"><h2 className="font-semibold">组合约束</h2><ul className="mt-2 list-disc space-y-1 pl-5 text-sm">{plan.portfolioBlockingReasons.map(item => <li key={item}>{item}</li>)}</ul></section> : null}

    <section className="overflow-x-auto rounded-2xl border border-border bg-card">
      <table className="min-w-full text-sm"><thead className="border-b border-border text-left text-secondary-text"><tr>{['持仓','仓位/上限','动作','理由','止损/止盈','建议数量','阻止原因'].map(label => <th key={label} className="px-4 py-3">{label}</th>)}</tr></thead>
        <tbody>{plan.items.map(item => <tr key={item.stockCode} className="border-b border-border/60 align-top"><td className="px-4 py-3"><p className="font-medium">{item.stockName}</p><p className="text-xs text-secondary-text">{item.stockCode} · {item.currentQuantity}股 @ {valid ? item.currentPrice : '待确认'}</p></td><td className="px-4 py-3">{valid ? pct(item.currentWeightPct) : '—'} / {pct(item.positionCapPct)}</td><td className="px-4 py-3 font-medium">{actionLabel[item.action] || item.action}</td><td className="max-w-sm px-4 py-3">{item.actionReason}</td><td className="px-4 py-3"><p>止损 {item.stopPrice ?? '-'}</p><p className="text-xs text-secondary-text">止盈 {item.takeProfitLevels.length ? item.takeProfitLevels.join(' / ') : '-'}</p></td><td className="px-4 py-3"><p>最多减 {item.maxReduceQuantity ?? 0}股</p><p className="text-xs text-secondary-text">条件加 {item.maxAdditionalQuantity ?? 0}股</p></td><td className="max-w-xs px-4 py-3">{item.blockingReasons.length ? item.blockingReasons.join('；') : '-'}</td></tr>)}</tbody>
      </table>
      {!plan.items.length ? <p className="p-6 text-secondary-text">当前没有持仓计划。</p> : null}
    </section>
    <section className="rounded-xl border border-border bg-card p-4 text-sm text-secondary-text">{plan.limitations.map(item => <p key={item}>{item}</p>)}</section>
  </div>;
}
