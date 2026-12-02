# 区域供热服务连续性工作台

使用 Python 3 和 SQLite 在本地运行。所有热量均为整数 kWh，所有时刻均为从本地约定原点起算的非负整数分钟。窗口采用左闭右开区间。命令的角色参数用于模拟值班分工。

```sh
python3 -m heatdesk --db duty.sqlite3 demo
python3 -m heatdesk --db duty.sqlite3 query configuration --at 0
python3 -m heatdesk --db duty.sqlite3 query field --at 10 --data '{"window":"morning"}'
python3 -m heatdesk --db duty.sqlite3 do execute --at 10 --role field --key shift-001 --data '{"request":"clinic-heat","measured":45,"reference":"表计记录-001"}'
python3 -m heatdesk --db duty.sqlite3 do finalize --at 20 --role dispatch --key shift-002 --data '{"window":"morning"}'
python3 -m heatdesk --db duty.sqlite3 query meter --at 20 --data '{"district":"clinic","start":10,"end":20}'
python3 -B -m unittest
```

`--data -` 从标准输入读取 JSON 对象。查询按 `--at` 还原当时已记录的事实，`null` 表示尚无结论。写入按记录时刻递增，同一分钟按写入顺序处理。以同一 `--key` 提交相同时间、动作及参数会返回原结果。复用键并更改输入会返回冲突。无效命令退出码为 2，返回 JSON 错误。有效的投运尝试会写入记录，门禁或读数阻塞时通过 `attempt.blockers` 返回原因并保留承诺。`demo` 可在初始化后重复运行。

## 调度员 `dispatch`

| 动作 | `--data` 字段 |
| --- | --- |
| `district` | `id, effective, critical, stored` |
| `source` | `id, effective, capacity, min_off, districts`，其中 `districts` 为可互供片区列表 |
| `branch` | `id, district`，可选 `boundary`，同名共享试运行和封控边界 |
| `window` | `id, start, end, demand, damaged`，其中 `demand` 为片区到需热量的对象，`damaged` 为支路列表 |
| `request` | `id, window, branch, source, heat, order`，可选 `replaces` 指向同窗口同片区已承诺请求 |
| `withdraw` | `request` |
| `commit`, `finalize` | `window`；分批管理片区的 `finalize` 可带 `extra`（片区到调度确认额外用量的整数 kWh 对象） |
| `batch_enable` | `district`，为该片区明确启用编号批次库存 |
| `batch` | `id, district, heat, available_from, available_until`，登记一笔已确认蓄热批次 |
| `reserve` | `id, district, window, heat`，为已登记的未来窗口保留兜底量 |

窗口先按 `order` 升序安排候选，同序优先承接能覆盖更多关键服务缺口的请求，再按请求 ID 排序。每片区在每窗口可保留一项承诺。共享热源的窗口容量与窗口间最小停机分钟数均计入分配。替代获准时原承诺和新承诺原子交换。已实际投运的记录在封账后转为已完成，并继续计入后续窗口的停机间隔。片区配置在引用它的窗口登记后固定，热源配置在相关承诺成立后固定。可登记随后窗口生效的版本。

实测量与弥补缺口所需的蓄热共同组成有效热量。封账后未消耗的蓄热可以带入下一窗口，新的片区配置可录入重新测定的蓄热。前一窗口未封账时，调度预览保守地采用零可结转蓄热。`field` 查询列出候选的排序与资源阻塞、现有承诺、投运尝试，以及各片区的当前和计划缺口。`recoverable` 表示计划可达到关键服务底线。

## 分批管理的蓄热批次

需要分批管库存的片区先由调度员执行 `batch_enable` 明确启用；未启用的片区继续使用 `district.stored` 加历次封账结果的单余额算法，原 `finalize` 入口与历史回放完全不变，已封账的用量和缺热不会因后来登记批次而重算。

- `batch` 登记有编号的已确认批次：整数 `heat` kWh、最早可用分钟 `available_from`、失效分钟 `available_until`（要求 `available_until > available_from`）。窗口为左闭右开，仅当 `available_from <= window.start` 且 `window.end <= available_until` 时，该批次才能供这个窗口。
- `reserve` 为已登记的未来窗口保留兜底量，单笔与同一窗口的在保总量都不得超过该片区在窗口起点的关键服务底线 `critical`。每次接受保留前，都会把当前所有尚未兑现的保留放在一起做整数流量分配，证明它们能由彼此不重复的批次库存同时覆盖；两笔保留虽都能找到同一批、合起来却不足时，后一笔以 `reservation_uncoverable` 退回且不登记。
- 本工作台采用**只承诺可兑现热量、封账时重新分配**的做法：保留不绑定具体批次，后来登记的合格批次可以接替已生效保留。封账时先以本窗保留的兜底量弥补实测后的关键服务缺口（`backstop = min(本窗在保总量, max(0, critical - 实测))`），最多用到已保留量，未用足的本窗保留随封账标记 `released`。
- 若仍有缺口，`query shift` 的 `finalize` 事项带 `decision`，按片区给出 `min_kwh=0` 与当前可接受上限 `max_kwh`（该上限已把所有后续未兑现保留的可兑现性计入）。存在该选择时，不带 `extra` 的原封账以 `extra_decision_required` 退回并附 `options`；`finalize` 提交 `{"window": ..., "extra": {"<district>": kwh}}`。超出上限或整体无法分配时以 `extra_usage_unallocatable` 整笔退回，窗口仍待办、批次扣量为零。
- 封账在任何扣减前先求一组同时覆盖“本窗实际取用（兜底+额外）”和“所有后续保留”的可行分配；通过后才逐批记下实际扣量，并在窗口 `service[district]` 中给出 `batch_allocations`（各批次实际扣量）、`storage_used`、`effective_kwh`、`shortage_kwh`、`critical_shortage_kwh` 与 `batch_remaining_kwh`，窗口行另存 `batch_settlement`。`query meter` 与 `query configuration` 附带 `batch_managed`、`batches`（含 `used_kwh`/`remaining_kwh`）和 `reservations`（含 `status`、`applied_kwh`）。

## 现场组 `field` 与计量组 `meter`

| 角色 | 动作 | `--data` 字段 |
| --- | --- | --- |
| `field` | `permit` | `id, window, branch` |
| `field` | `hold` | `id, branch, reason` |
| `field` | `trial` | `id, permit, deadline` |
| `field` | `evidence` | `id, kind, target, reference, outcome`，部分试运行还须提供 `limit` |
| `meter` | `review` | `evidence, accepted, reference` |
| `field` | `execute` | `request, measured, reference` |
| `field` | `estimate` | `id, district, start, end, households, shortage, reference` |
| `field` | `dispute` | `account, id, reference` |
| `meter` | `reconcile` | `account, reference`，实测复核提供 `windows`，估算修订提供 `shortage`，处理异议时须提供 `dispute` |
| `meter` | `promise` | `account, household, heat, reference` |
| `field` | `payout` | `account, household, heat, receipt`，其中 `receipt` 为唯一凭证号 |

许可绑定支路和执行窗口。受损支路须有该窗口通过复核的试运行结果；部分通过时，实测投运量受审核上限约束。试运行证据使用 `kind=trial`，结论为 `pass`、`partial` 或 `fail`。解除继承的封控须提交 `kind=hold`、`outcome=clear` 的证据并经复核通过。前次试运行未复核时，当前共享范围内的试运行会被拦截，达到截止时刻即标记为超期。接受迟到的复核可解除待定状态，并保留迟到标记。`field` 的 `trial_blockers` 和 `branch_blockers` 分别展示试运行和投运门禁。

补供以指定时段的一组住户为范围。同一片区的补供时段不能重叠。整数缺热量平均分配，余数按住户标识符顺序分配。实测复核依据完整覆盖该时段的连续已封账窗口，`meter` 查询提供可用窗口、送热凭证、估算和复核版本、承诺及实际给付凭证。异议待核时暂停给付。重核后按新额度和历史已付量计算可领余额，已付超额单独显示，既有凭证继续关联原核算版本。

## 交班与补供交接

```sh
python3 -m heatdesk --db duty.sqlite3 query shift --at 20 --data '{"window":"morning"}'
python3 -m heatdesk --db duty.sqlite3 query supplement --at 20 --data '{"district":"clinic","start":10,"end":20}'
```

`shift` 按事项类型和标识符排列，列出在共享边界内仍生效的封控、当前或继承的待复核试运行、未投运的承诺及待封账窗口。`crew` 表示现场组可执行 `next_action`，`waiting` 表示仍有门禁、时间条件或需由计量组或调度员处理，`expired` 表示承诺已过投运时段，仅供追溯。事项附带适用的许可证、证据及复核、历史尝试或送热凭证。查询只读。`finalize` 事项在窗口到点且前窗已封账后给出 `next_action=finalize`；若窗口含启用分批库存且存在调度员可决定的额外用量，事项另带 `decision`（逐片区的 `0..max_kwh` 上限与提交示例）和 `batch_decisions`，需按该选择提交 `extra` 后才能封账；额外上限为零时仍给出普通封账动作。

`supplement` 选取与查询时段相交的补供账，按账期、账 ID、住户 ID 列出整笔住户账。计量确认采用最近的估算复核或实测核算版本。缺少计量确认时额度为 `null`，缺少补供账时返回 `no_account`，缺少承诺或给付凭证时对应列表为空。可交付量受已确认剩余额度和未兑付承诺的共同限制，待核异议暂停交付。给付凭证关联原核算版本。未兑付承诺按逐户承诺总量减历史已付量计算，账本按住户累计核销。
