## 改动目标
让持仓页（Portfolio）的持仓明细表格显示股票中文名称（如"招商银行"），而不仅仅是代码"600036"。

## 改动范围（4 个文件）

### 1. 后端：`src/services/portfolio_service.py` — `_build_positions` 方法（约 1007 行）
在 position dict 里加 `name` 字段。仿照已有的 `_prefetch_realtime_position_prices` 批量预取模式：
- 在循环开始前（约 1047 行 `realtime_prices` 计算之后），收集所有 active_symbols 调用 `DataFetcherManager().batch_get_stock_names()` 预取名称映射
- 在 `position_rows.append({...})` 的 dict 里（约 1113 行）加 `"name": name_map.get(symbol) or ""`
- 加一个 `_prefetch_position_names` 辅助方法，包 try/except 保证失败不拖垮整个快照

关键点：
- `DataFetcherManager` 已在文件内多处用局部 import（1200、1230 行），保持一致用局部 import
- `batch_get_stock_names` 返回 `{code: name}`，输入接受裸码，portfolio symbol 虽是 `SH600036` 格式但 `batch_get_stock_names` 内部会 normalize，直接传即可
- name 查询失败返回空串，前端容错

### 2. 后端 Schema：`api/v1/schemas/portfolio.py` — `PortfolioPositionItem`（约 152 行）
加一行：`name: Optional[str] = None`
（必须加，否则 Pydantic 默认会丢弃 service 层多出的 name key）

### 3. 前端类型：`apps/dsa-web/src/types/portfolio.ts` — `PortfolioPositionItem`（约 32 行）
在 `symbol: string;` 后加一行：`name?: string | null;`

### 4. 前端表格：`apps/dsa-web/src/pages/PortfolioPage.tsx`
在代码列（1225 行）的 `<td>` 里，在 `row.symbol` 下方加一行显示名称：
```tsx
<td className="py-2 pr-2">
  <div className="font-mono text-foreground">{row.symbol}</div>
  {row.name ? (
    <div className="text-xs text-secondary">{row.name}</div>
  ) : null}
</td>
```
（去掉原来的单行 className，改为上下两行：代码在上，名称在下，紧凑不占额外列宽）

不改表头列数（名称作为代码列的副行显示，不新增独立列），这样：
- 不需要改 `min-w-[860px]` 布局
- 不需要加新的 text 标签（名称没有表头标题）
- 视觉上和 DecisionSignalsPage 的 `stockName || stockCode` 模式一致

## 不做的事
- 不加新的表头列（避免改列宽和布局）
- 不加前端 useStockIndex 查询（后端已经返回 name，前端直接渲染）
- 不改 CSV 导入逻辑（已导入的持仓不受影响）
- 不加 i18n 文案（名称没有表头，无需翻译）

## 验证
1. 后端：`python -m py_compile src/services/portfolio_service.py api/v1/schemas/portfolio.py`
2. 前端：`cd apps/dsa-web && npm run lint && npm run build`
3. 部署到服务器后，调 snapshot API 确认 position 里有 `name` 字段（如 "招商银行"）
4. Web 界面验证持仓表格代码下方显示中文名称

## 风险
- 低：后端加字段是纯追加（`name: Optional[str] = None`），不破坏现有 API 契约
- 低：前端加字段是可选（`name?: string | null`），老版本后端不返回 name 时前端不显示副行
- 中：`batch_get_stock_names` 在极端情况（全市场 fetcher 都不可用）可能返回空映射，此时名称列为空——但这只影响展示，不影响持仓数据本身
- 名称查询会增加一次数据源调用，但 `batch_get_stock_names` 有进程内缓存，且持仓数量通常很少（几只到几十只），性能影响可忽略