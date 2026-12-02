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
| `commit`, `finalize` | `window` |
| `link_plan` | `id, window`，为窗口创建联动复供安排（同一窗口同时只能有一个未取消的安排） |
| `link_group` | `id, plan, required, minimums, requests`；把必须同班恢复的片区编成一组，`minimums` 为各片区约定最低实送 kWh，`requests` 引用窗口内**尚未承诺**的候选申请，同一片区可给多条候选线路 |
| `link_scenario` | `id, plan, sealed`；提交一种明确封控情景，`sealed` 为该情景下同时封控的支路列表 |
| `link_confirm` | `plan`；逐情景做全组联合求解，全部情景都能让所有组同时履约才确认 |
| `link_cancel` | `plan`；取消安排并释放预留（已有组投运后不可取消） |

窗口先按 `order` 升序安排候选，同序优先承接能覆盖更多关键服务缺口的请求，再按请求 ID 排序。每片区在每窗口可保留一项承诺。共享热源的窗口容量与窗口间最小停机分钟数均计入分配。替代获准时原承诺和新承诺原子交换。已实际投运的记录在封账后转为已完成，并继续计入后续窗口的停机间隔。片区配置在引用它的窗口登记后固定，热源配置在相关承诺成立后固定。可登记随后窗口生效的版本。

实测量与弥补缺口所需的蓄热共同组成有效热量。封账后未消耗的蓄热可以带入下一窗口，新的片区配置可录入重新测定的蓄热。前一窗口未封账时，调度预览保守地采用零可结转蓄热。`field` 查询列出候选的排序与资源阻塞、现有承诺、投运尝试，以及各片区的当前和计划缺口。`recoverable` 表示计划可达到关键服务底线。

## 联动复供安排（同班组恢复）

诊疗区与消毒站必须在同一班恢复供热才能对外接诊。调度员在巡检前用 `link_plan`/`link_group`/`link_scenario` 把必须一起恢复的片区编成组（`required=true` 为必保组，`false` 为可选组），每组引用若干尚未承诺的候选申请作为候选线路，同一片区可以有多条线路但一次只能选一条；再提交若干明确的封控情景，每个情景列出会同时封控的支路。情景之外的支路仍受现有许可、试运行和封控规则约束。

`link_confirm` 对每个情景运行精确的联合分配（回溯求解，而非各组各自贪心）：为每个组的每个片区选一条候选线路，要求候选申请的计划热量不低于该组约定的最低送热量，所有已接受组在同一情景下合用各热源容量，并把现有 `committed`/`running`/`completed` 承诺计入容量，同时保留接入片区限制与跨窗口最小停机间隔。任一情景下全量组不能同时履约时，只接受在所有情景下都有完整联合依据的必保组，可选组标记为未接受并说明原因；若连必保组都无法在每个情景下成立，命令返回 `link_confirmation_impossible`（退出码 2，`details` 含逐情景诊断），不确认任何组。被接受的组在每个情景下都存有一份完整分配（`query link` 可查）。

确认后，组内候选申请仍保持 `candidate`，由联动流程统一派工：普通 `commit` 不会把这些申请单独承诺（决策带 `linked_group_reserved`），对其他候选申请的普通承诺也会先复核所有情景在新增占用后仍可联合履约，否则返回 `linked_arrangement_capacity`，因此后来的普通 `commit` 不能抢走已确认安排所需容量。没有联动安排的窗口完全沿用原流程。

巡检登记实际封控（`hold`）后，`query shift` 对联动窗口输出 `kind=link_group` 的整组事项：`disposition=crew` 时 `next_action=group_execute`，`routes` 给出按当前封控、试运行结果和实际热源占用联合选出的配套线路；已投运的组显示 `running`/`completed` 及其实际线路与凭证，并继续以其实际选定热源的占用参与剩余组的安排。若某组所有获准组合都走不通，事项为 `waiting`，`blockers` 与 `route_checks` 指出挡住整组的门禁（如每条候选支路的 `active_hold`），不会把组内某一片区单独派给 `execute`；旧的单笔 `execute` 对联动组引用的申请一律以 `linked_group_dispatch_required` 拒绝。

成组投运走现有 `do group_execute`（`--role field`），一次提交整组各片区的实测量与凭证；不传 `routes` 时按办理时刻的现场门禁与实际占用重新联合选线。办理时重查线路候选身份、门禁、试运行上限、组内下限、申请上限与热源容量；任一片区不达标则整组返回 `status=blocked` 且不写任何送热记录（阻塞尝试仍记录在申请的 `attempts` 中以便追溯），全部通过时各片区申请原子转为 `running` 并各写一条带同一 `group` 标记的送热凭证。命令键的幂等与重开库重试规则与其他命令一致。

本地离线回归：`python3 -B -m unittest tests.test_linked_recovery` 覆盖第 10–20 分钟 A/B/C 预留边界、两种独立封控初态与班次实际可兑现线路、坏读数整组拒绝、新键成对生效、旧 `execute` 拦截、投运后新封控、第 20 分钟封账核账、重开重试不增记录、普通 `commit` 容量保护与联合容量陷阱。等价的命令行端到端脚本为 `python3 scripts/linked_recovery_check.py`（纯临时库、无子进程外依赖）。

## 现场组 `field` 与计量组 `meter`

| 角色 | 动作 | `--data` 字段 |
| --- | --- | --- |
| `field` | `permit` | `id, window, branch` |
| `field` | `hold` | `id, branch, reason` |
| `field` | `trial` | `id, permit, deadline` |
| `field` | `evidence` | `id, kind, target, reference, outcome`，部分试运行还须提供 `limit` |
| `meter` | `review` | `evidence, accepted, reference` |
| `field` | `execute` | `request, measured, reference` |
| `field` | `group_execute` | `group, readings`，`readings` 为 `{片区: {measured, reference}}`；可选 `routes` 显式指定每片区选用的候选申请 |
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

`shift` 按事项类型和标识符排列，列出在共享边界内仍生效的封控、当前或继承的待复核试运行、未投运的承诺及待封账窗口。`crew` 表示现场组可执行 `next_action`，`waiting` 表示仍有门禁、时间条件或需由计量组或调度员处理，`expired` 表示承诺已过投运时段，仅供追溯。事项附带适用的许可证、证据及复核、历史尝试或送热凭证。查询只读。

使用联动复供安排的窗口额外列出 `kind=link_group` 的整组派工事项：`crew` 时 `next_action=group_execute` 并附当前可走的配套线路（含许可与试运行状态），`waiting` 时给出挡住整组所有组合的门禁；联动组不再生成可单独执行的单笔 `commitment` 事项。已投运组以 `running`/`completed` 事项显示实际线路与凭证，其热源占用计入剩余组的联合安排。

`supplement` 选取与查询时段相交的补供账，按账期、账 ID、住户 ID 列出整笔住户账。计量确认采用最近的估算复核或实测核算版本。缺少计量确认时额度为 `null`，缺少补供账时返回 `no_account`，缺少承诺或给付凭证时对应列表为空。可交付量受已确认剩余额度和未兑付承诺的共同限制，待核异议暂停交付。给付凭证关联原核算版本。未兑付承诺按逐户承诺总量减历史已付量计算，账本按住户累计核销。
