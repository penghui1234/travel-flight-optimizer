# travel-flight-optimizer 约束可扩展机制设计 v2:页面配置层 + 多领域泛化

- 版本:v2.0(设计稿,未实施)
- 日期:2026-11-30
- 范围:纯设计文档,不含代码改动。文中行号基于仓库 commit `8df2003`(与 v1 同一基线,已逐点复核)。
- 前篇:`constraint-extensibility-design.md`(v1.0)。本文在 v1 基础上扩展,不推翻其结论。

---

## 1. v1 结论回顾(保留)

v1 解决「新增一类约束要同步改 11 个文件 15 处」的问题,结论四条:

1. **单一事实源 = 代码内注册表**:每类约束一个自描述 `ConstraintSpec`(pipeline/constraint_types/<name>.py + registry.py),校验、编译、结果解释、Lambda 纠错提示、Harness 提示词、Skill 文档、Web 标签全部从注册表取数(v1 §3)。
2. **推荐方案 A(代码内注册表),否掉纯配置驱动的方案 B**:约束最终要编译成 CP-SAT 数学约束,编译是命令式建模(动态建辅助变量、按数据分组聚合、写条件约束),声明式配置表达不了控制流。配置能表达的只是「参数 schema + 校验规则 + 提示词文本」(v1 §3.5)。
3. **防幻觉策略不变且单点化**:未知 type / 未知 params 字段一律拒绝;新种类规则在类型注册前走 Validator `needs_review` → 审核页 issues → 新类型需求工单的人工兜底(v1 §3.4)。
4. **16 类分四批迁移**,以 `lambda/constraints_template.json` 为行为基线,每批可独立回退(v1 §4)。

v1 遗留的两个问题正是本文的两条需求:

- v1 §3.4 的兜底流程终点是「开发新增一个 spec 模块」——**换一种规则就要重新开发、重新部署**,业务不接受。
- v1 全篇只谈航班排班,而两阶段分配内核(人 + 资源 + 约束)是领域无关的——**酒店等其他排班场景怎么接**,v1 没有回答。

v2 的回答:

- **需求一(页面新增规则)= 参数化模板库**。模板不是「新类型」,而是「已注册 spec 的参数化外壳」:编译语义仍在代码里(v1 方案 A 不变),页面只填参数。这正好落在 v1 §3.5 已划出的方案 B 可用子集内——v1 说「A 为 B 的可用子集留好了形状」,v2 把这个形状做出来。
- **需求二(多领域)= 领域包(domain pack)**。内核(注册表机制、两阶段求解、模板引擎、审核流)领域无关;每个领域一个 pack,声明自己的资源模型、字段字典、适用约束/模板子集、提取素材、UI 文案。

---

## 2. 需求一:参数化模板库 + 页面配置

### 2.1 核心设计点:模板是 spec 的视图,不是第二份契约

v1 已证明配置表达不了编译语义。模板库因此不尝试表达语义:

- **编译语义唯一来源仍是注册表里的 ConstraintSpec(代码)**。模板只做一件事:把某个 spec 的 `params` 里适合业务人员填写的部分暴露为表单槽位,渲染时拼回完整的标准约束条目。
- **新增页面规则 = 选模板 + 填参数 → 渲染成标准 ConstraintIR**(`type` 指向注册表中已存在的 spec),与 LLM 从 rules.xlsx 提取的约束合并,走完全相同的人工审核 + 求解流程。
- 防幻觉白名单不变:页面不能发明 `type`,模板 `target_type` 必须命中注册表;DynamoDB 里存的是「模板 id + 槽位值」,不存任何语义。

这样「换一种规则就要重新开发」被拆成两类情况分别回答:

| 情况 | 处置 | 是否要开发 |
|------|------|------------|
| 新规则属于已有形状,只是参数/人群/阈值不同 | 页面选模板填参数,立即生效 | 否 |
| 新规则是新的编译形状(需要新变量族/新聚合方式) | 走 v1 §3 流程新增一个 ConstraintSpec,**同时包一个模板** | 是,但只发生一次,此后同类规则全部页面化 |

### 2.2 模板形状清单(第一版 5 + 2)

对照现有 16 类(v1 §3.5 已按编译形态分过四组),适合页面化的形状如下。「映射类型」是渲染目标,即 `pipeline/constraints.py` L21–38 `ConstraintType` 的现有成员;「暴露槽位」来自该类型 params 契约(`pipeline/constraint_schema.py` L137–317 各分支)。

**第一版必做(5 种):**

| # | 形状 | 映射类型 | 暴露槽位 | 业务例 |
|---|------|----------|----------|--------|
| 1 | 阈值型 `threshold` | `capacity_ratio` | `max_ratio`(0–1 滑块/数字);二期加 `pool_by` | 「每个航班经济舱售出不超过 85%」 |
| 2 | 时间窗型 `time_window` | `prefer_attr_window` | `direction`(去程/回程)、`field`(抵达/起飞)、`window`(起止时间)、`weight` | 「去程尽量 12:00–18:00 抵达」 |
| 3 | 分组一致型 `group_consistency` | `same_group_same_field` / `prefer_match` | `group_by`(属地城市/城市群)、软硬、`weight` | 「同属地城市的人从同一口岸出发」 |
| 4 | 筛选排除型 `filter_exclusion` | `forbidden_for_subset` | 排除条件(资源字段=值)、例外人群(字段 in 列表)、`only_if_alternative`、`weight` | 「非上海属地不安排廉航,除非无替代」 |
| 5 | 配额型 `quota` | `capacity`(硬) / `pool_capacity_with_tolerance`(容差) | `tolerance`、`pool_by` 固定默认 | 「每口岸每批次总机位不超 +10 人容差」 |

**第一版选做(2 种,机制相同、表单更复杂):**

| # | 形状 | 映射类型 | 暴露槽位 | 业务例 |
|---|------|----------|----------|--------|
| 6 | 资格映射型 `eligibility_mapping` | `cabin_eligibility` | 键值对编辑器(属性→可选值列表) | 「头等舱可坐 F/C,商务舱可坐 C/Y」 |
| 7 | 关联跟随型 `follow` | `linked_assignment` | follower/leader 人群筛选、`link_field` | 「员工跟随同城市 ABO 同航班」 |

第一版只做 1–5,理由:#6 需要嵌套键值对编辑器,前端成本高于其余五种之和;#7 的双人群筛选依赖「人群筛选器」组件,等该组件在 1–5 上验证后再复用。两者机制与 1–5 完全一致,属于模板库的渐进积累(§2.6),不阻塞。

**明确不做成模板的现有类型**(留在 v1 注册表,由 LLM 提取或开发使用,页面不暴露):

- `must_attend`、`same_group_same_assignment`:语义由资源管线内建(`filter_active_persons`,`pipeline/resources.py` L160;`build_units`,L131),没有可填的业务参数。
- `cabin_min`、`nearest_port`、`connection_required`、`avoid_backtracking`、`y_only_port_fallback`:参数空间极小或语义航班特异,页面化收益低;其中 `cabin_min` 可作为 #7 人群筛选器成熟后的候选。

### 2.3 数据结构:模板定义(代码)与规则实例(DynamoDB)

**这条线必须划清:模板定义在代码里,规则实例在数据库里。** 语义(渲染目标、槽位校验、渲染函数)进代码评审;数据(某条实例的参数值、启停)进 DynamoDB。

```python
# 示意,非最终实现;新增 pipeline/templates.py
@dataclass
class Slot:
    key: str                 # 槽位名,对应 target params 的字段路径
    label_zh: str            # 表单标签,如 "比例上限"
    kind: str                # number | ratio | enum | time | time_pair | text | string_list | field_ref | bool
    required: bool = True
    default: Any = None
    minimum: float | None = None
    maximum: float | None = None
    choices: list[str] | None = None     # enum 候选;field_ref 时由领域字段字典提供(§3.2)
    help_zh: str = ""

@dataclass
class RuleTemplate:
    template_id: str         # "threshold_occupancy_ratio"
    label_zh: str            # "机位占用比例上限"
    shape: str               # threshold | time_window | group_consistency | filter_exclusion | quota | ...
    target_type: str         # 注册表中的 ConstraintSpec 名,如 "capacity_ratio"
    description_zh: str      # 页面说明:这个模板管什么、不管什么的
    slots: list[Slot]
    person_filter_slot: Slot | None      # 人群筛选槽;target spec 不支持人群维度时为 None
    default_kind: str = "soft"
    default_weight: int = 100
    description_template: str = ""       # 生成人类可读 description,如 "机位占用不超过 {max_ratio:.0%}"
    render: Callable[[dict], dict] | None = None
        # 槽位值 → target params;缺省 = 槽位与 params 字段同名 1:1 透传
```

`render` 的缺省 1:1 透传能覆盖 §2.2 的 1–5,因为它们的槽位就是 params 的子集。需要重排参数结构时(如把两个槽位拼成 `window: [lo, hi]`)才写自定义 `render`。**渲染产物必须再过一遍 `normalize_constraint_params`**(`pipeline/constraint_schema.py` L137):槽位校验是表单体验,normalize 是信任边界,两道都跑,后者是终裁。这让页面配置规则与 LLM 提取规则过完全相同的校验门。

**人群筛选(适用人群)的设计**:不是每个类型都支持人群维度。现有 16 类里只有 `cabin_min`(`if`)、`forbidden_for_subset`(`exception`)、`linked_assignment`(`follower`/`leader`)带人群子集参数。因此人群筛选不作为全局区块,而是**模板声明 `person_filter_slot` 才暴露**,渲染时写入该 spec 契约规定的参数位置。候选字段来自领域字段字典(§3.2),当前即人员 attrs 的字段集(`pipeline/resource_schema.py` L20–29 `_TEXT_FIELDS` 与 L166–176 活跃人员必填字段)。`capacity_ratio` 这类资源侧类型不提供人群筛选,页面就没有这个区块——诚实地向用户呈现该形状的能力边界。

**规则实例(DynamoDB)**:

```
表:cyts-rule-instances(与 web/app.py L79-80 现有 user_table 同一 DynamoDB)
PK: DOMAIN#<domain>          # v2 先只有 "flight",§3 之后自然扩展
SK: INSTANCE#<instance_id>
GSI1: PK = TEMPLATE#<template_id>, SK = created_at   # 按模板查实例(模板下架前的影响面评估)
属性:
  template_id, template_version      # 指向代码内模板定义及其版本
  slot_values: {key: value}          # 槽位值,JSON
  kind: "hard" | "soft", weight: int # 覆盖模板默认
  label: str                         # 业务自拟名,如 "2026 年会-经济舱 85% 上限"
  enabled: bool
  created_by, created_at, updated_at
```

实例渲染产出的标准约束条目:`{id: "tpl-<instance_id>", kind, type: <template.target_type>, params: render(slot_values), description: <模板串填充>, source: "page-template", weight}`。与 LLM 提取条目的区别只有 `source` 与 id 前缀。

**版本错位防护**:加载实例时 `template_id` 不存在或 `target_type` 未注册(部署回滚、模板下架),该实例拒绝渲染,页面标红「模板已失效」,绝不静默丢弃或降级——与 v1 防幻觉策略同源。

### 2.4 页面配置与审核流程

新增「规则库」页(`web/app.py` 新路由 `/rules` + `web/templates/rules.html`,API 侧加 `/api/rules*`):

1. **列表**:当前领域的启用/停用实例,按模板分组;每条显示渲染出的规则描述预览。
2. **新建**:选模板(目录由模板注册表 + 领域可见子集生成,§3.2)→ 表单由 `slots` 自动生成(ratio→数字+%,enum→下拉,time_pair→双时间框,field_ref→字段字典下拉)→ 实时预览 `description_template` 填充结果 → 保存入 DynamoDB。表单与保存都在 Web Lambda 内完成,不经过 LLM、不经过 Step Functions,**零幻觉面**。
3. **权限**:沿用现有 Cognito + `user_table` 角色体系(`web/app.py` L116–122 `_is_admin`)。第一版:登录用户可建/停/删自己创建的实例,管理员可改任何人的。是否要求管理员审批后生效,见 §6 开放问题。

**与审核流程的关系**:模板实例不是一条平行链路,而是**在人工审核页与 LLM 提取结果汇合**(合并点见 §2.5),审核人看到的是一张完整规则表:LLM 提取的标「规则表提取」,页面配置的标「页面配置」。两者同样可启停、删除、调 kind/weight(现状能力,`web/templates/review_constraints.html` L122–124 的表单结构),确认后一起进入 `constraints.json` → 资源审核 → 求解。模板实例的 `params` 在审核页同样不可手改(与 v1 §3.4 一致:审核页不开放 type/params 编辑),要改参数回规则库页改实例。

**循环重跑兼容**:状态机的「重新调整」回环(`stepfunctions/state-machine.json` WaitForReviewDecision → WaitForConstraintReview)重进审核页时,模板实例重新渲染再合并——用户在两次求解之间改了实例,下一轮自动带上,无需任何额外机制。

### 2.5 与 rules.xlsx 提取链路的合并点

现有链路(`stepfunctions/state-machine.json`):ExtractResources → ExtractConstraints(LLM)→ ValidateConstraints(Validator)→ **WaitForConstraintReview(人工)** → SaveApprovedConstraints → WaitForResourceReview → Solve。

候选合并点三个,决策如下:

| 合并点 | 评价 | 结论 |
|--------|------|------|
| Web 审核页加载时合并(`web/app.py` `review_constraints` GET,L464;API 侧 `_api_constraints`) | 人工确认前合并,审核人看到全集;状态机零改动;`POST` 提交逻辑(逐行重建,L513–535)天然把模板条目一起带进 `constraints.json` | **采用** |
| Solver 加载时合并(`lambda/solver_handler.py` 下载 constraints.json 后) | 绕过人工审核,违背「系统不会自动放宽或改写规则」的既定原则(`pipeline/solver.py` `_diagnose_infeasibility` 提示语亦如此承诺) | 否决 |
| 状态机新增 MergeTemplateRules 状态 | 状态机要感知 DynamoDB,改动面大且无收益——合并是纯数据拼接,Web 层做即可 | 否决 |

具体做法:`review_constraints` GET 与 `_api_constraints` 在取到 `llm_constraints` 后,追加一步:取当前领域 enabled 实例 → 逐个渲染 + `normalize_constraint_params` → 追加进 `constraints` 列表(带 `source: "page-template"`)。POST 侧无需改:模板条目随表格提交进 `constraints.json`,此后对求解器完全透明。循环重审时 `approved or validated or llm` 的优先级逻辑(L470–475)不变——模板条目每次都重新从 DynamoDB 渲染,不依赖上一轮快照。

**模板规则与 LLM 提取的重复**:rules.xlsx 里写的规则,用户可能又在页面配了一条等价的。第一版靠两个现状机制兜住:Validator 的 coverage 账本要求每条业务要求有落点(`pipeline/constraint_schema.py` `_validate_coverage`),重复只会显形为两条近似条目;审核页并排展示,审核人停用其一。第二版(可选):提取提示词注入当前启用模板的描述清单,让 LLM 对被模板覆盖的规则在 coverage 里标 `not_applicable` 并注明「已由页面配置规则 tpl-xxx 覆盖」。这只动提示词生成(`deploy/setup.py` L474 `_EXTRACT_SYSTEM_PROMPT` 已由 setup 拼装),不动链路。

### 2.6 模板库如何渐进积累

1. **起点**:§2.2 的 5 个模板,`render` 全是 1:1 透传,模板引擎(槽位校验、表单生成、实例渲染、版本防护)是这一阶段真正的产出。
2. **积累机制**:业务提出页面配不了的规则 → 走 v1 §3.4 兜底(`needs_review` → 审核页 issues)→ 开发按 v1 §3 新增 ConstraintSpec(一个文件 + 一行注册)→ **同一个 PR 里包一个模板**。spec 是地基,模板是立面;没有 spec 的模板不存在,新 spec 默认配模板(除非它属于 §2.2 末的「不做模板」类)。
3. **需求矿藏**:审核页 `validation.issues` 里反复出现的 `needs_review` 条目,就是下一个模板的需求清单。每月盘点一次(可脚本化:扫 S3 各 session 的 constraints_validated.json 聚合 issues 关键词)。
4. **模板版本**:模板定义加 `version` 字段;槽位变更(加槽位、改默认)升版本,旧实例按旧版本渲染,页面提示「可升级」。第一版只读不写升级逻辑,YAGNI;出现第二次槽位变更时再做。

### 2.7 什么仍然必须写代码(诚实的边界)

模板库不是「业务人员自助一切」。以下情况必须走 v1 的开发流程,页面侧应明示而不是含糊:

1. **新编译语义**:需要新的变量族(如酒店的「间夜」维度变量)、新的目标项、现有 `CompilerContext`(`pipeline/compiler.py` L33–68)里没有的跨资源连接。例:「同一团队拆两个航班但总人数不超 X」——跨候选聚合出新变量,模板表达不了。
2. **编译期控制流**:按资源数据动态建变量、动态决定约束形状。现有样本:`same_group_same_field` 按城市建 `port_chosen` 辅助变量(`pipeline/compiler.py` `_handle_same_group_same_field`);`y_only_port_fallback` 先聚合口岸舱位判定 Y-only 再建 chosen 变量。
3. **资源管线内建语义**:unit 的构造规则(户籍号 → 同住人分组,`pipeline/resources.py` L131)和活跃人员口径(L160)改变,是资源模型变更,不是约束变更。
4. **参数空间不适合表单的**:深度嵌套、列表套映射的参数(如 #6 资格映射在大枚举域上),表单比代码更难用,第一版不做。
5. **类型语义本身的变更**:改某个 spec 的编译行为、normalize 规则,一律走代码评审——模板实例只是数据,数据变更绕过评审的口子一个都不开(v1 §3.5 对 B 的批评在此同样适用)。

边界的一句话表述:**页面配置的是「同一语义的不同参数」,不是「新语义」**;判断标准是「这条规则能否由注册表现有 spec 的某个参数取值表达」。

---

## 3. 需求二:多领域泛化 —— 领域包(domain pack)

### 3.1 现有代码的领域无关内核 vs 航班特异清单

先给结论:**两阶段分配的内核已经存在于代码里,且比预期干净;航班特异性集中在资源模型、编译扩展变量族、成本目标、提取素材和文案五处。**

**领域无关(留在内核,不动)**:

| 内容 | 位置 | 说明 |
|------|------|------|
| 两阶段字典序求解框架 | `pipeline/solver.py` L163 `solve()` | 阶段一最小化便利惩罚 → 固定 → 阶段二最小化成本;与领域无关 |
| 不可行诊断 | `pipeline/solver.py` L52–110 `_feasibility_status` / `_find_minimal_conflict` | 按编译结果工作,不感知类型名与领域 |
| 约束 IR 容器与软硬语义校验 | `pipeline/constraints.py` L46 `ConstraintIR`;`pipeline/constraint_schema.py` L111–134 `_validate_kind_semantics` | 容器与措辞校验均无字段知识 |
| 注册表与模板机制 | v1 方案 + 本文 §2 | 机制本身无领域 |
| x[unit][candidate] 变量骨架 + exactly-one | `pipeline/compiler.py` `compile_model()` L89 起(变量创建段) | 「每个分配单元恰选一个候选」是所有排班的公共骨架 |
| 审核-确认-重跑机制 | `stepfunctions/state-machine.json` 全部等待态;`web/app.py` review 流程 | 机制无关,文案与资源键名相关(见下) |

**航班特异(迁入 flight 领域包)**:

| 内容 | 位置 | 特异点 |
|------|------|--------|
| 资源种类与字段 | `pipeline/resource_schema.py` L17 `RESOURCE_KEYS`、L18 `_FLIGHT_REQUIRED`(口岸/方向/总机位/是否廉航/团队票价/税费/起飞/抵达)、L20–29 `_TEXT_FIELDS`、L30 `_CABINS`、L166–176 活跃人员必填(户籍号/可乘坐舱位/属地城市/城市群/身份)、L196–206 flight_pair 引用校验 | 整个资源 schema |
| 资源 IR 与单元构建 | `pipeline/resources.py` L29–38 `ResourceSet` 五具名列表、L40–52 `Unit`(cabin_demand/identity_mix)、L93–129 舱位映射族(`DEFAULT_CABIN_MAPPING`/`allowed_cabins`/`resolve_cabin`)、L131 `build_units`(户籍号)、L160 `filter_active_persons`(出席意向+国际交通) | 分组键、舱位概念、活跃口径 |
| 编译扩展 | `pipeline/compiler.py` L33–68 `CompilerContext` 的 `cabin_x`/`seats_used`/`pair_port`、L155 `_build_cabin_assignment_vars`(舱位变量族,依赖 cabin_eligibility 参数——v1 耦合点 #5)、`_build_seat_usage_vars` | 舱位变量族与机位用量跟踪是「内核骨架 + 领域扩展变量」的扩展点样本 |
| 16 个约束 handler | `pipeline/compiler.py` L643 `HANDLERS` 全表 | 全部读航班字段;v1 迁移后按 §3.2 划通用形状与航班专属 |
| 成本目标与结果提取 | `pipeline/solver.py` L230 `_build_cost_objective`(团队票价+税费)、L135 `Assignment`(flight_pair/outbound/return/cabin/port)、`_extract_assignments` | 成本来源与结果行结构 |
| 结果解释与 CSV 列 | `pipeline/csv_writer.py` L34 `_evaluate_rule`、L355 `write_solution_csv` 的列 | 输出契约 |
| pandas 提取 | `lambda/mcp_tools.py` L950 `_extract_all_resources`(全部中文列名:出席人姓名/城市群/职级分类/可乘坐舱位/国际交通选择/航空公司代码……)、L830 `_discover_sheet_mapping`(sheet 角色:人员数据源/航司标识表/航班计划表/国内联程表) | 提取素材整体 |
| 提取提示词素材 | `deploy/setup.py` L447 `_EXTRACT_CANONICAL_CONTRACT`、L474/L502 系统提示词中的字段推理段落 | 类型清单已由注册表生成(v1 步骤 4),字段推理素材属领域包 |
| Web 文案与资源键名 | `web/templates/index.html` 上传表单「规则表/航班表」;`session.html` 步骤名;`result.html` 结果列;`web/app.py` L592–616 review 合并逻辑里的 persons/flights/flight_pairs/connections/airlines 键名 | 文案 + 资源键名映射 |

### 3.2 DomainPack 抽象

```python
# 示意,非最终实现;新增 pipeline/domain.py
@dataclass
class DomainPack:
    name: str                     # "flight" | "hotel"
    label_zh: str                 # "航班排班"
    # ── 资源模型(领域特异)──
    resource_keys: tuple[str, ...]                # ("person","flight","flight_pair","connection","airline")
    normalize_resources: Callable[[Any], dict]     # 现 resource_schema.normalize_resources_document
    build_units: Callable                          # 人员 → 分配单元(现按户籍号)
    active_filter: Callable                        # 活跃人员口径
    candidate_key: str                             # x[unit][candidate] 的候选资源 kind:"flight_pair"
    # ── 编译扩展(领域特异,挂在内核骨架上)──
    extra_var_builders: list[Callable]             # 扩展变量族;flight = [舱位变量族+机位用量]
    cost_objective: Callable                       # 阶段二成本项;flight = 团队票价+税费
    assignment_extractor: Callable                 # 求解值 → 结果行
    result_columns: list[str]                      # CSV/结果页列契约
    # ── 约束面(内核机制的领域子集)──
    constraint_specs: list[str]                    # 本领域启用的注册表类型子集
    templates: list[str]                           # 本领域可见模板子集
    # ── 字段字典(三处共用的事实源)──
    field_dictionary: dict[str, FieldInfo]         # 中文字段名 → {资源kind, 类型, 枚举值, 说明}
    # ── 提取素材(领域特异)──
    workbook_roles: list[SheetRole]                # sheet 角色 + 必配表头(现 _discover_sheet_mapping 的角色表)
    extract_resources: Callable                    # pandas 提取(现 _extract_all_resources)
    prompt_fragments: dict[str, str]               # 提示词领域段落(字段推理素材、数据源说明)
    # ── UI 文案(领域特异)──
    ui_copy: UiCopy                                # 上传表单标签、步骤名、审核页标题、结果页措辞
```

抽象边界的四条原则:

1. **骨架在内核,变量族可扩展**。`x[unit][candidate]` + exactly-one 由内核建;领域通过 `extra_var_builders` 追加变量族(航班:舱位 `cabin_x` 与机位 `seats_used`)。这同时消化 v1 耦合点 #5 的 `pre_compile` 钩子——`pre_compile` 就是 flight pack 的一个 var builder 对 cabin_eligibility 参数的读取。
2. **约束分两层归属**。注册表仍全局唯一(类型名不按领域重名);每个 spec 声明 `shapes`(通用形状)或不声明(领域专属)。通用形状型 spec(capacity_ratio、prefer_attr_window、same_group_same_field、forbidden_for_subset、pool_capacity_with_tolerance、capacity)字段访问全部改走 `field_dictionary` 间接寻址,进入所有 pack 的可用集;航班专属 spec(cabin_*、nearest_port、connection_required、avoid_backtracking、y_only_port_fallback、linked_assignment 等)只进 flight pack。**注意:通用化是阶段 2 的真实工作量,现有 handler 全部直接读航班字段(如 `_handle_capacity_ratio` 读「总机位」,`pipeline/compiler.py` L321),改成字段字典寻址是逐 handler 的机械改造 + 逐字节回归。**
3. **字段字典是三处共用的事实源**:模板表单的 `field_ref` 下拉(§2.3)、提取提示词的字段推理素材(`prompt_fragments` 由其生成)、资源审核页的字段说明。当前这些知识散在 `_TEXT_FIELDS`(resource_schema.py L20–29)、pandas 列名(mcp_tools.py L950 起)和提示词字符串(setup.py L474)三处,领域包把它收拢为一处。
4. **领域选择与隔离**:session 创建时定领域(上传页选,或按部署单领域)。`meta.json` 加 `domain` 字段;S3 前缀、DynamoDB PK(§2.3 的 `DOMAIN#<domain>`)天然按领域隔离。第一刀不多租户混部:一个部署实例一个默认领域,酒店独立部署一套,共享代码不共享数据。

### 3.3 酒店领域包长什么样(具体示例)

**业务形状**:一批参会人分酒店房间。每人有入离日期、房型要求;每个房型有协议价和可售间数;要求同组(家庭/同行人)同房或同房型、控制每酒店入住率、ABO 不住吸烟房等。

**资源模型**:

```json
{
  "version": 1,
  "resources": {
    "person": [
      {"id": "张三", "attrs": {"同行组": "G12", "身份": "ABO", "出席意向": "出席",
        "入住日期": "2026-03-14", "离店日期": "2026-03-16", "房型要求": "大床房", "是否吸烟": false}}
    ],
    "room_type": [
      {"id": "希尔顿-大床房", "attrs": {"酒店": "希尔顿", "房型": "大床房", "可住人数": 2,
        "协议价": 620, "可售间数": 40, "是否吸烟房": false}}
    ],
    "stay_option": [
      {"id": "希尔顿-大床房-0314-0316", "attrs": {"room_type": "希尔顿-大床房",
        "check_in": "2026-03-14", "check_out": "2026-03-16", "nights": 2}}
    ]
  }
}
```

`resource_keys = ("person", "room_type", "stay_option")`;`candidate_key = "stay_option"`(候选 = 房型 × 入离区间);`build_units` 按「同行组」分组(对应航班的户籍号);`active_filter` 仍按出席意向;`cost_objective` = Σ(协议价 × nights);无扩展变量族的第一版酒店 pack,`extra_var_builders = []`——只用内核 x 骨架 + 通用 spec 就能跑通,这是检验抽象设计的最小用例。

**资源 schema 校验(hotel pack 的 normalize)**:person 活跃必填 = 同行组/入住日期/离店日期/房型要求;stay_option 引用的 room_type 必须存在(对应 flight 的 flight_pair 引用校验,resource_schema.py L196–206);日期窗合法性(check_in < check_out)。

**约束面**:直接复用 5 个通用形状 spec,字段字典换成酒店字段——

| 通用 spec | 酒店实例(页面模板可配) |
|-----------|--------------------------|
| quota / capacity | 「大床房每晚 ≤ 40 间」 |
| threshold | 「单酒店入住率 ≤ 90%」 |
| time_window | 「入住日期必须在规定抵达窗 3/14–3/15」 |
| group_consistency | 「同组同房型(尽量同酒店)」 |
| filter_exclusion | 「ABO 不安排吸烟房」 |

**酒店专属、必须写代码的**(进 hotel pack 的 spec 目录,不进内核):「连住同房间」——同一 stay_option 的 nights > 1 时房间不更换,若将来建模到「间夜 × 具体房间」粒度,需要间夜变量族 + 连续性约束,这是 §2.7 第 1/2 条的典型样本:新变量族 + 编译期控制流,模板永远表达不了,作为 hotel pack 的专属 spec 开发。

**提取素材**:`workbook_roles` = 人员表(必配表头:姓名/同行组/入住日期/离店日期)、房量价格表(酒店/房型/协议价/可售间数);`extract_resources` 是另一个 pandas 函数,与 `_extract_all_resources`(mcp_tools.py L950)同构不同表。状态机、Harness 机制、审核流零改动。

### 3.4 迁移路径:先抽象再接酒店,还是直接重写

三个选项:

| 选项 | 评价 |
|------|------|
| **A. 先抽象(P2)再接酒店(P3)** —— 推荐 | 抽象动作是纯搬运:把 §3.1 航班特异清单逐项移到 pack 接口后面,每步用 `lambda/constraints_template.json` 回归基线逐字节验证;酒店作为第二个 pack 验证抽象是否过头或不足;航班语义的生产验证价值完整保留 |
| B. 直接在抽象层上重写内核 | 没有第二个真实领域时设计抽象层,只能按想象取舍,必然过度设计;同时丢掉现有回归资产和生产验证过的航班 handler。否决 |
| C. 不抽象,复制仓库改一套酒店版 | 短期最快,但模板库、注册表、审核流的每个后续改进都要做两遍;两条需求的本意都是收敛单点,复制与其背道而驰。否决 |

顺序上还有一点要主动说明:**为什么模板层(P1)排在领域抽象(P2)之前**。模板层依赖的是注册表(单一类型事实源),不是领域包;在唯一真实领域(航班)上先把模板引擎的槽位校验、表单生成、实例渲染、版本防护做扎实,P2 抽象时模板定义随 spec 一起归入 pack,改动只是注册时的归属声明。反过来先做领域抽象,模板引擎就要在一个尚未被第二领域验证的抽象上落地,风险叠加。

---

## 4. 三者如何拼成一张完整图

```
┌─────────────────────────── 代码(git,走评审)───────────────────────────┐
│  领域包 flight pack / hotel pack                                       │
│   ├─ 资源 schema · build_units · active_filter · cost · 提取素材 · 文案 │
│   ├─ 字段字典 field_dictionary ──────────────┐                        │
│   └─ 声明:启用的 spec 子集 + 可见模板子集      │                        │
│                                                                             │
│  约束注册表(v1)ConstraintSpec × N            模板库(v2 §2)RuleTemplate × M │
│   语义唯一事实源:normalize/compile/evaluate ◄── target_type 指向 spec      │
│   error_hint/prompt/SKILL/标签 全部派生        槽位校验 + render + 版本     │
└──────────────────────────────────────┬──────────────────────────────────┘
                                       │ 渲染 = 标准 ConstraintIR(normalize 终裁)
┌──────────────────────────────────────▼──────────────────────────────────┐
│  数据(DynamoDB / S3,不走代码评审)                                        │
│  cyts-rule-instances:模板实例(槽位值)      sessions/*:LLM 提取 + 审核产物  │
└──────────────────────────────────────┬──────────────────────────────────┘
                                       │ 审核页合并(§2.5):source 区分来源
┌──────────────────────────────────────▼──────────────────────────────────┐
│  内核(领域无关)                                                        │
│  x[unit][candidate] 骨架 → compile(注册表分发) → 两阶段 solve → 诊断 → CSV │
└─────────────────────────────────────────────────────────────────────────┘
```

三条原则收口:

1. **语义只活在代码里**。注册表是类型语义的唯一事实源(v1);模板是 spec 的参数化视图(v2 §2);领域包是资源语义的唯一事实源(v2 §3)。数据库里没有任何一处能绕过代码评审改变求解行为。
2. **每个机制只解决一层问题**。注册表解决「类型知识誊写 6 遍」(v1);模板库解决「同形状规则反复开发」(需求一);领域包解决「内核被航班字段渗透」(需求二)。三者互不替代:没有注册表,模板没有渲染目标;没有模板,注册表的新 spec 仍要业务等部署;没有领域包,模板库和注册表在多领域下无法取舍子集。
3. **人工审核是所有来源的汇合点**。LLM 提取、页面配置、未来可能的 API 导入,全部渲染成标准 ConstraintIR、过同一个 normalize、进同一个审核页、由人确认后才进求解。这是系统对外的核心承诺(「系统不会自动放宽或改写规则」),v2 的任何新链路都不绕过它。

---

## 5. 分阶段落地路线图

前置说明:**阶段 0 = v1 §5 的步骤 1–4(注册表落地),是全部后续工作的地基,本文不重复其内容。** 另有一个基线问题须在阶段 0 顺带解决:`tests/` 目录在 initial-import 中只剩 `__pycache__` 字节码缓存(conftest/factories/test_compiler/test_constraints/test_constraint_schema/test_csv_writer/test_mcp_tools/test_resources/test_resource_schema/test_solver),测试源文件未入库,v1 §4 的回归策略(「pytest 全绿」)当前无法执行,需先恢复测试源。

### 阶段 1:模板引擎 + 页面配置(航班单领域)

| 项 | 内容 |
|----|------|
| 目标 | 业务人员在页面完成 §2.2 五种形状的新增规则,零开发、零部署 |
| 新增文件 | `pipeline/templates.py`(RuleTemplate/Slot/渲染/版本防护)、5 个模板定义(可与 spec 同文件)、`web/templates/rules.html` |
| 改动文件 | `web/app.py`(/rules 路由 + `review_constraints`/`_api_constraints` 合并点,L464/L806 区域);`deploy/setup.py`(DynamoDB 表 `cyts-rule-instances` 建表,对齐 L270 现有 dynamodb 用法);`web/templates/base.html`(导航入口) |
| 不改 | 状态机、Lambda、求解器、提取提示词(合并点全在 Web 层) |
| 验证 | ① 5 个模板的渲染产物与手写等价 constraint 逐字节一致(参数契约回归);② e2e:页面建一条 capacity_ratio 85% 实例 → 审核页出现该条目 → 求解结果中对应舱位占用 ≤ 85%;③ 实例指向未知模板/spec 时拒渲染且页面标红;④ 模板条目启停、删除、改 kind/weight 走现有审核表单无回归 |
| 风险 | 模板规则与 LLM 提取重复 → 审核页并排 + coverage 账本缓解(§2.5);表单生成的前端工作量被低估 → 第一版服务端渲染,不上 JS 框架 |

### 阶段 2:领域包抽象(纯搬运,航班成为首个 pack)

| 项 | 内容 |
|----|------|
| 目标 | §3.1 航班特异清单全部移到 DomainPack 接口后,行为逐字节不变 |
| 新增文件 | `pipeline/domain.py`(DomainPack/FieldInfo/SheetRole/UiCopy)、`pipeline/packs/flight/`(资源 schema、resources、cost、提取素材、文案;航班专属 spec 的归属声明) |
| 改动文件 | `pipeline/resource_schema.py` → 拆为内核校验工具 + flight pack schema(L17–30、L166–206 搬走);`pipeline/resources.py` 同上(L29–52、L93–160 搬走);`pipeline/compiler.py`(CompilerContext 扩展点:`extra_var_builders` 挂接,L155 舱位变量族搬入 pack);`pipeline/solver.py`(L230 成本目标、L135 Assignment 改 pack 提供);通用形状 handler 逐一个改字段字典寻址;`lambda/mcp_tools.py`(L830/L950 提取函数搬入 pack);`deploy/setup.py`(提示词领域段落由 pack 生成);`web/app.py` + 模板(L592–616 键名映射、文案由 pack 注入;`meta.json` 加 `domain`) |
| 顺序 | 第一刀:resource_schema + resources + cost(纯数据层);第二刀:compiler 扩展点;第三刀:提取与文案。每刀独立回归 |
| 验证 | ① `constraints_template.json` 求解基线逐字节一致(status/scores/assignments);② 资源文档校验的合法/非法样本集回归;③ 「空 pack」自检:实现 DomainPack 最小桩能通过内核类型检查与一次空求解;④ 阶段 1 的模板 e2e 重跑全绿 |
| 风险 | 抽象边界划错(把通用形状误判为航班专属,或反之)→ 缓解:通用集先按 §2.2 五个形状圈定最小集,宁可初版偏小,酒店接入时按需提升;字段字典寻址的性能与可读性折损 → 逐字节回归兜底,寻址层只做 dict 查表不加逻辑 |

### 阶段 3:酒店领域包接入

| 项 | 内容 |
|----|------|
| 目标 | §3.3 酒店示例端到端跑通:上传人员/房量表 → 提取 → 审核 → 求解 → 结果页 |
| 新增文件 | `pipeline/packs/hotel/`(schema、build_units、提取、文案、hotel 专属 spec 目录)、酒店模板实例数据、演示 session fixture |
| 改动文件 | `web/templates/index.html`(领域选择入口);`deploy/`(酒店独立部署配置,§3.2 原则 4) |
| 不改 | 内核、注册表机制、模板引擎、flight pack(回归验证) |
| 验证 | ① 酒店演示 session 端到端(含一条页面配置的配额型规则:「大床房每晚 ≤ 40 间」);② 航班全量回归不受影响;③ 通用 spec 在酒店字段字典下的参数契约回归 |
| 风险 | 「连住同房」类酒店专属语义开发量被低估 → 动工前先用阶段 1 的机制盘一遍酒店真实规则清单,凡能落入 5 个通用形状的先页面化,剩下的才立项写 spec;日期/间夜的数据类型(date 而非 HH:MM)对 `_validate_time` 等校验工具的适配,属于 hotel pack schema 内部事,预估进开发量 |

### 阶段 4(可选):模板运营化

| 项 | 内容 |
|----|------|
| 目标 | 模板库从「开发维护」转向「业务共建」 |
| 内容 | needs_review 挖掘脚本(S3 聚合 issues → 模板需求清单);模板版本升级路径(§2.6.4);实例的管理员审批流(若 §6 开放问题的答案是「要审批」);模板使用统计(哪些模板常被用、哪些零实例该下架) |
| 验证 | 运营指标看板;审批流 e2e |
| 风险 | 无审批导致实例膨胀、语义重复堆积 → 统计 + 下架机制对冲 |

---

## 6. 风险与开放问题

- **tests 源缺失(新发现,优先级最高)**:initial-import 未包含 `tests/` 源文件,只有 `__pycache__` 缓存。v1 与本文所有「pytest 全绿」验证项以此为前提,阶段 0 动工前必须先恢复。
- **模板实例的生效门槛(开放问题)**:页面配置的规则当前设计为「创建即生效、进入下次审核」。是否需要管理员审批后才进审核页?审批流本身是阶段 4 的内容;阶段 1 上线前需要业务拍板。倾向:第一版不加(审核页本身就是人工关口),运营一个月后再定。
- **通用 spec 的字段字典寻址改造量**:阶段 2 第二刀要逐个改 handler 的字段访问,是全文最机械也最容易引入 subtle 回归的一步;逐字节回归基线(`constraints_template.json`)必须在那之前处于可执行状态(依赖 tests 恢复)。
- **模板与提取的去重**:第一版依赖人工在审核页停用重复项;若实际使用中重复率高,提前做 §2.5 的「提示词注入模板清单」,不必等第二版。
- **多领域部署形态**:本文按「一个部署实例一个默认领域」设计,共享代码不共享数据。若业务要求单实例多领域,`meta.json` 的 `domain` 字段与 DynamoDB/S3 的 domain 前缀已预留,但上传流、权限、Harness 提示词缓存都要再审一遍,不在本路线图内。
- **evaluate 与 compile 的语义重复(v1 遗留)**:v1 §6 已述,注册表收拢后漂移概率下降但未根治;模板库扩大了 spec 的使用面,间接放大了 evaluate 漏写的观察面——模板实例渲染出的条目若其 spec 无 `evaluate`,结果解释列显示「未自动判定」,与现状行为一致,可接受。

---

## 附:关键决策摘要

1. **需求一**:模板 = 已注册 ConstraintSpec 的参数化外壳;模板定义在代码、实例在 DynamoDB(`cyts-rule-instances`);渲染产物过 `normalize_constraint_params` 终裁,在人工审核页与 LLM 提取合并(状态机零改动);第一版 5 种形状(阈值/时间窗/分组一致/筛选排除/配额);新编译语义仍走 v1 开发流程,spec + 模板同 PR 积累模板库。
2. **需求二**:DomainPack 声明资源模型、编译扩展、成本目标、字段字典、spec/模板子集、提取素材、UI 文案;内核保留两阶段求解、诊断、x 骨架、注册表/模板机制、审核流;迁移走「先抽象(flight 成首个 pack)再接酒店」,否决重写与复制仓库。
3. **拼图原则**:语义只活在代码里;每个机制只解决一层问题;人工审核是所有规则来源的汇合点。
4. **路线图**:阶段 0(v1 注册表 + 恢复 tests)→ 1(模板引擎 + 页面配置)→ 2(领域包抽象,纯搬运)→ 3(酒店 pack)→ 4(可选运营化),每阶段独立可发布、可回退。
</text>
