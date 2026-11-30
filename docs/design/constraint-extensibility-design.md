# travel-flight-optimizer 约束类型可扩展机制设计

- 版本：v1.0(设计稿,未实施)
- 日期：2026-11-30
- 范围：纯设计文档,不含代码改动。文中行号基于仓库 commit `8df2003`(initial-import 重置后状态)。

---

## 1. 背景与问题

系统链路:用户上传 rules.xlsx → AgentCore Harness(大模型)把自然语言规则逐条转成结构化约束 JSON → 人工审核 → `pipeline/compiler.py` + `pipeline/solver.py` 用 OR-Tools CP-SAT 两阶段求解。

当前约束类型被硬编码为 **16 类**。每次出现新「种类」的规则,需要在至少 11 个位置同步改代码:校验层一个 16 分支 if 链、IR 层一个 Enum、编译器一个 16 项分发表、结果解释层又一条 16 分支 if 链、Lambda 纠错提示表、Harness 提示词字符串、两个 Skill 文档、Web 审核页标签映射。多处手工同步已经靠注释提醒维持(例如 `lambda/mcp_tools.py` L575 的 "Keep this table aligned with pipeline/constraint_schema.py and skills/extract-constraints/SKILL.md"),这正是漂移和幻觉放行的温床。

**目标:新增一类约束时,改动集中在一处;提取端(LLM 提示词)与求解端(校验/编译)共享同一份契约,不再有第二处手工誊写。**

非目标:

- 不改变现有 16 类的任何求解行为与 JSON 契约(存量 `constraints_validated.json` 无需迁移)。
- 不改变"未知类型/未知参数一律拒绝"的防幻觉策略。
- 不引入新的求解器或第二套建模语言。

---

## 2. 现状耦合点清单

| # | 文件 | 位置 | 耦合形式 | 新增类型时必须做什么 |
|---|------|------|----------|----------------------|
| 1 | `pipeline/constraint_schema.py` | L17–34 | `CONSTRAINT_TYPES` 元组硬编码 16 个类型名 | 往元组里加名字 |
| 2 | `pipeline/constraint_schema.py` | L137–317 | `normalize_constraint_params()` 的 16 分支 if 链,逐类型做参数校验、默认值归一化;L147–148 未知类型拒绝 | 新写一个 if 分支 |
| 3 | `pipeline/constraints.py` | L20–38 | `ConstraintType(str, Enum)` 16 个成员;`ConstraintIR.__post_init__`(L57–58)把 `type` 强转为 Enum,未知名直接 `ValueError` | 给 Enum 加成员 |
| 4 | `pipeline/compiler.py` | `compile_model()` 内 `handler = HANDLERS.get(c.type)` 分发 | 按 Enum 查表调用 handler | 无(但表要加,见 #6) |
| 5 | `pipeline/compiler.py` | `_build_cabin_assignment_vars()` 内遍历 constraints 找 `ConstraintType.CABIN_ELIGIBILITY` 取 mapping | **跨类型的编译期前置耦合**:舱位变量构建依赖某一具体类型的参数 | 新类型若影响变量构建,无处挂接,只能继续写死 |
| 6 | `pipeline/compiler.py` | 文件末尾 `HANDLERS: dict[ConstraintType, Any]` | 16 项类型→handler 硬编码分发表 | 写 `_handle_*` 并登记 |
| 7 | `pipeline/compiler.py` / `pipeline/resources.py` | `_handle_must_attend`、`_handle_same_group_same_assignment` 是空实现,语义实际在 `filter_active_persons()` / `build_units()` | **"资源管线内建语义"型约束**:编译器只是空壳,行为藏在资源预处理 | 新类型若是此类,无显式挂接点 |
| 8 | `pipeline/csv_writer.py` | `_evaluate_rule()` L52–244 | 第二条 16 分支 if 链,把每类语义重新实现一遍用于结果解释(命中/违反/未判定三列) | 新写分支;漏写则静默落入 `return None`(未自动判定) |
| 9 | `lambda/mcp_tools.py` | `_CONSTRAINT_PARAM_HINTS` L577–620;`_normalize_constraint_output()` L524–535 里 `cabin_min` 的"职级分类→职级"别名特例 | 写入 S3 前的纠错提示表,16 类手工 JSON 示例;另有单类型硬编码修正逻辑 | 表里加一行;特例无处声明 |
| 10 | `deploy/setup.py` | `_EXTRACT_CANONICAL_CONTRACT` L447–466;提示词拼装 L480–485 | Harness 提取提示词里的参数契约、16 个类型名枚举,全是字符串字面量 | 手改提示词字符串 |
| 11 | `skills/extract-constraints/SKILL.md` | L3(写死"16 predefined")、L19–38 类型表、L42–59 params 契约、L84–115 正反例 | 提取 Skill 文档,与 #2/#10 内容重复誊写 | 手改 Markdown 多处 |
| 12 | `skills/validate-constraints/SKILL.md` | L33–39 校验要求、L51–69 契约表、L130–149 16 类名单 | 校验 Skill 文档,第三处誊写 | 手改 Markdown 多处 |
| 13 | `lambda/constraints_template.json` | 全文 | 演示/模板数据含 16 类示例 | 可选,但常被遗忘 |
| 14 | `web/templates/review_constraints.html` | L31–44 `type_labels` | 审核页中文标签映射,16 项写死在模板里 | 手改模板;漏改则新类型裸显示英文 type 名 |
| 15 | `pipeline/solver.py` | — | **基本不耦合**:两阶段求解、最小冲突集诊断(`_find_minimal_conflict`)均按 kind/编译结果工作,不感知类型名 | 无 |

**合计 15 个耦合点,分布在 11 个文件。**其中 #1/#2、#3、#6、#8、#9、#10、#11/#12、#14 是"同一份类型知识被誊写 6 遍"的重复;#5、#7 说明类型之间还存在隐式的阶段耦合(变量构建期、资源预处理期),不是简单的"一个类型一个 handler"。

---

## 3. 机制设计:自描述 ConstraintSpec + 注册表

### 3.1 核心抽象

每一类约束一个模块,模块内只有一个自描述对象 `ConstraintSpec`,集中承载该类型的全部知识:

```
pipeline/
  registry.py                    # 注册表(新增)
  constraint_types/              # 每类约束一个文件(新增包)
    __init__.py                  # 显式 import 全部类型模块 → 触发注册
    must_attend.py
    capacity_ratio.py
    ...
```

```python
# 示意,非最终实现
@dataclass
class ConstraintSpec:
    name: str                     # 类型名,如 "capacity_ratio"
    label_zh: str                 # 审核页中文标签,如 "座位比例"
    when_to_use: str              # 给提取 LLM 的用途说明(一句话)
    params_schema: dict           # 参数 JSON Schema(文档/前端/生成提示词用)
    params_contract_zh: str       # 给 LLM 的中文参数契约段(从 schema 生成,可覆盖)
    canonical_example: dict       # 合法 params 示例(提示词与回归测试共用)
    error_hint: str               # 写入失败时的纠错示例(现 _CONSTRAINT_PARAM_HINTS 内容)
    normalize: Callable[[dict], dict]        # 校验+归一化(现 if 链的一个分支)
    compile: Callable[[ctx, ConstraintIR], None]  # CP-SAT 编译(现 _handle_*)
    pre_compile: Callable[[ctx, list[ConstraintIR]], None] | None = None
        # 编译前置钩子:解决耦合点 #5(cabin_eligibility 影响 cabin 变量构建)
    resource_stage: str | None = None
        # "inbuilt":语义由资源管线内建(解决耦合点 #7,空 handler 变为显式声明)
    evaluate: Callable[..., bool | None] | None = None
        # 事后解释(现 csv_writer._evaluate_rule 的一个分支;缺省 None = 未自动判定,与现状一致)
    prompt_snippets: dict         # extract/validate 两个 Skill 各自需要的补充说明
```

`registry.py` 提供:

```python
REGISTRY: dict[str, ConstraintSpec] = {}

def register(spec: ConstraintSpec) -> ConstraintSpec: ...   # 装饰器,重名直接报错
def get(name: str) -> ConstraintSpec | None: ...
def all_specs() -> list[ConstraintSpec]: ...
def render_extract_contract() -> str: ...   # 生成 Harness 提取提示词的契约段
def render_validate_contract() -> str: ...  # 生成校验提示词的契约段
```

### 3.2 各消费点改造

| 现耦合点 | 改造后 |
|----------|--------|
| #1 `CONSTRAINT_TYPES` 元组 | 删除,由 `REGISTRY.keys()` 派生;保留同名别名一个版本周期以免外部 import 破裂 |
| #2 校验 if 链 | `normalize_constraint_params()` 变成:`spec = get(ctype)`;未命中 → `ConstraintParamError("未知约束 type")`(拒绝文案不变);命中 → `spec.normalize(params)`。`_check_keys`/`_string` 等工具函数保留为 spec 模块的公共库 |
| #3 `ConstraintType` Enum | 移除 Enum,`ConstraintIR.type` 改为 `str`,合法性由注册表在 `__post_init__` 校验(错误类型不变)。`c.type.value` 调用点(`compiler._block_candidate`、`csv_writer._rule_ref`)改为直接用字符串 |
| #4/#6 `HANDLERS` 分发表 | `compile_model()` 改为 `spec = get(c.type); spec.compile(ctx, c)`;`HANDLERS` 删除 |
| #5 cabin 变量构建特例 | `_build_cabin_assignment_vars` 改为:先遍历 `all_specs()`,对有 `pre_compile` 的 spec 按序调用;cabin_eligibility 的 mapping 提取逻辑搬进它自己的 `pre_compile` |
| #7 资源管线内建型 | `resource_stage="inbuilt"` 显式标注,`compile` 体保留 `pass` 但语义从"空壳巧合"变成"声明如此";文档化挂接点在 `resources.py` |
| #8 csv_writer if 链 | `_evaluate_rule` 改为 `spec.evaluate(...)`;spec 未提供 `evaluate` → 返回 None(未自动判定),与今天漏写分支的行为完全一致,无回归 |
| #9 Lambda 提示表/别名特例 | `_CONSTRAINT_PARAM_HINTS` 由 `{s.name: s.error_hint}` 生成;cabin_min 的"职级分类→职级"别名修正声明为该 spec 的 `aliases` 字段,`_normalize_constraint_output` 改为遍历注册表应用 aliases |
| #10 setup.py 提示词 | `_EXTRACT_CANONICAL_CONTRACT` 及类型名枚举改为构建期调用 `render_extract_contract()` 生成,消除字符串誊写 |
| #11/#12 两个 SKILL.md | 由注册表生成(构建脚本 `scripts/generate_skill_docs.py` 或 setup.py 的一步),手写部分只保留流程性文字;文档头部加 "GENERATED, DO NOT EDIT" 标记 |
| #13 模板 JSON | 由注册表的 `canonical_example` 组装生成,同时充当回归 fixture(见 §5) |
| #14 Web 标签 | `type_labels` 改为后端从注册表取 `label_zh` 注入模板;未注册类型兜底显示原 type 名(与今天漏改标签的观感一致) |
| #15 solver.py | 不动 |

### 3.3 提取端与求解端契约一致

单一事实源是注册表。三条同步链路全部改为生成:

1. **校验链**:`constraint_schema.normalize_constraint_params` ← `spec.normalize`(运行时,本来就地执行)。
2. **提示词链**:`deploy/setup.py` 的 Harness 提示词 ← `render_extract_contract()`(部署时生成)。
3. **Skill 文档链**:两个 SKILL.md ← 同一份 `params_contract_zh` + `canonical_example` 生成(构建时生成)。

任何一条链路不再允许手工维护类型清单;CI 加一个校验:渲染结果与仓库中 SKILL.md 逐字节一致,不一致则构建失败,防止有人绕过生成器手改。

### 3.4 拒绝策略与未注册类型的兜底

**拒绝策略不变**,且收敛为单点:

- LLM 产出未注册 `type` → `normalize_constraint_params` 抛 `ConstraintParamError("未知约束 type: …")`,`write_extraction` 拒写 S3,错误信息回灌 Harness(现有 `_constraint_write_error` 机制不动)。
- 已注册类型的未知 params 字段 → 各 spec 的 `normalize` 内 `_check_keys` 拒绝,行为逐字保持。
- `confidence`/`tolerance_sign`/`validation_note` 三个跨类型元字段(`_META_KEYS`,constraint_schema.py L29)留在通用层,不进 spec。

**新种类规则在类型注册前的人工兜底流程**(这是业务痛点的常态:规则先于代码到达):

1. 提取 Skill 已有指令:无法可靠分类时用最近类型 + `confidence:"low"`,或保留原文由 Validator 处理(extract-constraints/SKILL.md 步骤 4)。
2. Validator 的 coverage 账本要求每条可执行要求都有落点;无类型可表达时 `constraint_ids` 留空、`status=needs_review` 并写入 `validation.issues`(validate-constraints/SKILL.md 步骤 6)。
3. 人工审核页(`review_constraints.html`)已展示 `validation.issues` 区块;审核人据此看到"这条规则系统还不会表达"。
4. 审核人的处置只有两条合规路径:(a) 删除/停用该条,本次排班不纳入;(b) 登记为新类型需求,开发按 §3 新增一个 spec 模块(一个文件)+ 注册一行,随下个部署生效。**不允许**审核人手工把规则塞进别的类型 —— 审核页只暴露启用/停用、kind、weight,不开放 type 与 params 编辑(现状如此,保持)。

### 3.5 方案 A vs 方案 B

**方案 A:代码内注册表(装饰器注册)。** 新类型仍需改代码,但只新增一个 spec 文件 + 一行 import;其余全部由注册表派生。

**方案 B:配置驱动。** 类型定义放外部配置/数据库,业务人员自助新增。

评估:

| 维度 | A 代码注册表 | B 配置驱动 |
|------|--------------|------------|
| 单点改动 | 一个文件 | 一行配置(理想) |
| 编译语义表达 | 任意 Python,无上限 | **天然上限,见下** |
| 防幻觉边界 | 注册表即白名单,部署即冻结 | 配置与代码可能版本错位,白名单变运行时数据,校验强度下降 |
| 测试/评审 | 走正常代码评审 + pytest | 配置变更绕过代码评审,需要额外建配置的评审/发布流 |
| 适合谁 | 新「种类」规则(低频、需要建模式语义) | 同语义不同参数的运营调整 |

**B 的上限在哪里。** 约束最终要编译成 CP-SAT 数学约束,编译是命令式建模:创建辅助变量、按数据分组聚合、写线性约束。对照现有 16 类:

- **纯参数/阈值型**(语义固定、仅数值可变):`capacity`、`capacity_ratio`、`prefer_attr_window`、`avoid_backtracking`、`nearest_port`、`connection_required`。这类看似适合配置 —— 但它们的"配置"其实就是约束实例的 `params`,**现有机制已经覆盖**(LLM 每条规则填不同的 `max_ratio`/`window`/`weight`),无需新类型,方案 B 对它们是空转。
- **枚举映射型**:`cabin_eligibility`(属性→舱位映射)、`cabin_min`(条件→下限)、`must_attend`(过滤条件)。语义是"查表+禁用变量",理论上可以写一个通用映射解释器类型、把映射表放配置。但解释器本身是代码,配置的只是参数 —— 仍属"实例参数",不是"新类型"。
- **分组聚合+辅助变量型**:`same_group_same_field`(每城市建 `port_chosen` 辅助变量并做 exactly-one)、`pool_capacity_with_tolerance`(按口岸×批次聚池求和)、`y_only_port_fallback`(先聚合端口舱位能力判定 Y-only,再建 chosen 变量并阻断其余候选)。需要按资源数据动态建变量、写条件约束,声明式配置表达不了控制流。
- **关系/建模层型**:`linked_assignment`(跨 unit 的蕴含不等式)、`same_group_same_assignment`(语义在 unit 构建期,`resources.build_units`)。触及建模骨架,离"配置"最远。

结论:**配置能表达的只是"参数 schema + 校验规则 + 提示词文本",表达不了"编译语义"**。要突破这个上限,需要引入一门声明式建模语言(MiniZinc 子集之类)并自研解释器 —— 那是在 CP-SAT 之上再造一个求解建模层,成本远超收益,否决。

**推荐:方案 A,并把 spec 的纯声明式部分(schema、`label_zh`、`when_to_use`、`error_hint`、`canonical_example`)保持为模块顶部的数据类字段,不掺逻辑。** 这样未来若真出现"业务自助调整文案/标签/参数边界"的需求,可以把这些字段整体抽到外部配置而不动机制 —— A 为 B 的可用子集留好了形状,反之不可能。

---

## 4. 现有 16 类的迁移路径

原则:**逐类搬运,每类一次提交,行为逐字节不变。**

1. **搬运顺序先易后难**,分四批:
   - 批 1(验证机制):`must_attend`(handler 为空,声明 `resource_stage="inbuilt"`)+ `capacity`(最简单的真 handler)。
   - 批 2(纯 handler 型):`capacity_ratio`、`prefer_attr_window`、`avoid_backtracking`、`nearest_port`、`connection_required`、`cabin_min`、`forbidden_for_subset`、`prefer_match`。
   - 批 3(辅助变量/聚合型):`same_group_same_field`、`pool_capacity_with_tolerance`、`y_only_port_fallback`、`linked_assignment`。
   - 批 4(特殊耦合):`same_group_same_assignment`(inbuilt)、`cabin_eligibility`(带 `pre_compile` 钩子,最后搬,因为它牵动 `_build_cabin_assignment_vars`)。
2. **每搬一类的动作**:新建 `pipeline/constraint_types/<name>.py`,把 if 链对应分支原样搬进 `normalize`,`_handle_*` 原样搬进 `compile`,`csv_writer` 分支搬进 `evaluate`,`_CONSTRAINT_PARAM_HINTS` 行搬进 `error_hint`;在 `__init__.py` 加 import;从旧位置删除已搬分支。
3. **每批的回归验证**:
   - 现有 pytest 全绿(注意 `tests/` 未直接引用类型名,主要通过公共 API 回归)。
   - 用 `lambda/constraints_template.json` 作 fixture 跑 `solver.solve_from_session`:搬运前后求解结果(status、convenience_score、cost_score、assignments)完全一致。
   - 对 16 类各构造一组合法 params 和一组非法 params,断言 `normalize_constraint_params` 的返回值与异常文案搬运前后逐字一致。
4. **全部搬完后**:删除 `ConstraintType` Enum、`HANDLERS`、旧 if 链;CI 加"SKILL.md 与注册表渲染一致"检查。

---

## 5. 落地路线图

| 步骤 | 内容 | 涉及文件 | 验证 |
|------|------|----------|------|
| 1. 机制骨架 | 新增 `registry.py` + `ConstraintSpec`;`constraint_schema.py` 改为查表(先兼容双轨:查不到时落回旧 if 链);`ConstraintIR.type` 由 Enum 改 str | `pipeline/registry.py`(新)、`pipeline/constraint_schema.py`、`pipeline/constraints.py`、`pipeline/compiler.py`、`pipeline/csv_writer.py`(`.type.value` 调用点) | pytest 全绿;template 回归一致 |
| 2. 批 1+批 2 搬运(10 类) | 10 个 spec 模块;`HANDLERS`/`_CONSTRAINT_PARAM_HINTS` 同步改为注册表派生 | `pipeline/constraint_types/*`(新)、`pipeline/compiler.py`、`lambda/mcp_tools.py` | 逐类参数契约回归(合法/非法各一组);template 回归 |
| 3. 批 3+批 4 搬运(6 类) | 含 `pre_compile` 钩子与 `resource_stage` 声明;cabin_min 别名特例改 `aliases` 字段 | `pipeline/constraint_types/*`、`pipeline/compiler.py`(`_build_cabin_assignment_vars`)、`pipeline/resources.py`(仅注释标注挂接点)、`lambda/mcp_tools.py`(`_normalize_constraint_output`) | 全量回归;删除旧 if 链/Enum/HANDLERS |
| 4. 提示词与文档生成 | `render_extract_contract()`/`render_validate_contract()`;setup.py 提示词改生成;SKILL.md 生成脚本 + CI 一致性检查;模板 JSON 改生成;Web 标签后端注入 | `pipeline/registry.py`、`deploy/setup.py`、`scripts/generate_skill_docs.py`(新)、`skills/*/SKILL.md`、`lambda/constraints_template.json`、`web/`(app 与模板) | CI 渲染一致性检查通过;Harness 提取冒烟(提示词含 16 类契约) |
| 5. 新类型演练 | 挑一条真实出现过的新规则,按"新增一个 spec 文件"走一遍全程,计时并记录触点 | 视演练类型 | 确认触点 = 1 个新文件 + 1 行 import |

每步独立可发布;步骤 1–3 期间新旧机制双轨共存,任何一步出问题可单独回退该步。

---

## 6. 风险与开放问题

- **双轨期漂移**:步骤 1–3 期间注册表与旧 if 链并存,靠"每类搬运即删旧分支"和 CI 一致性检查收口;双轨期控制在两周内。
- **`pre_compile` 顺序**:目前只有 cabin_eligibility 一个用户,按注册顺序调用即可;若未来出现多个前置钩子互相依赖,再加显式 `priority` 字段(现在不加,YAGNI)。
- **`evaluate` 与 `compile` 的语义重复**:csv_writer 的解释逻辑本就是编译语义的第二次实现(现状即如此),注册表把它收进同一模块后,两份实现同文件相邻,漂移概率下降,但并未从根上消除;彻底的方案(从求解器取值回推判定)属于后续优化,不在本机制范围。
- **跨类型元字段**(`confidence` 等)与 `_validate_kind_semantics`(软硬措辞校验,constraint_schema.py L111–134)与类型无关,留在通用层,不进 spec。

---

## 附:关键决策摘要

1. 单一事实源 = `pipeline/constraint_types/` 下的 per-type `ConstraintSpec` + `registry.py`;校验、编译、解释、Lambda 纠错、Harness 提示词、Skill 文档、Web 标签全部从注册表取数。
2. 推荐方案 A(代码内注册表);方案 B 因"配置表达不了 CP-SAT 编译语义"存在天然上限,仅其声明式子集被 A 预留为数据字段。
3. 拒绝策略单点化且文案不变;未注册类型的人工兜底走 Validator `needs_review` → 审核页 issues → 新类型需求工单的既定路径。
4. 16 类分四批迁移,以 `constraints_template.json` 为行为基线,每批可独立回退。
