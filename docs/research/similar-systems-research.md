# 类似需求系统调研报告:规则多变场景下的「业务人员自助配置」怎么做

> 调研日期:2026-11-30
> 调研对象:旅行乘客与航班/酒店等资源的分配排班系统(LLM 提取规则 + 人工审核 + OR-Tools CP-SAT 求解,设计方向为「参数化模板库 + 页面配置」)
> 核心问题:别人是怎么解决「规则多变、业务人员自助配置」的?有没有人已经做了「LLM 提取自然语言规则 + 约束求解」的组合?

---

## 结论速览(TL;DR)

1. **「参数化模板库 + 页面配置」是已被验证的主流路线,最接近的参照是 Timefold Employee Shift Scheduling**:把约束做成固定目录,每条规则提供 REQUIRED(硬)/ PREFERRED(软)两个版本,业务侧只填参数(如 `minutesWorkedLimit`)和权重,再按目标组合成「配置档案(configuration profile)」。我们的模板库设计与其同构,可直接对标。
2. **航空机组排班呈明显的能力光谱**:Jeppesen 用完整 DSL(RAVE,需专职开发)、Merlot.aero 用「业务规则库 + 可视化规则叙述界面」、Deputy/UKG 用「预置规则库 + 参数表单」。规律是:规则越复杂多变,产品越倾向把规则外置为「数据/配置」;业务自助程度与规则表达力成反比,业界的解法是分层——模板参数给业务,模板本身给专家。
3. **「LLM 提取自然语言规则 + 人工审核 + 约束求解」的完整链路目前没有成熟商业产品**:学术界(Text2Zinc、CP-Bench、Gala、MCP-Solver、RAGDYS)一致认为 LLM 生成约束模型「还不是按一下就成的技术」;商业侧只有 Gurobi Intelligence(辅助建模)、DecisionRules MCP(BRMS 规则管理,非排班求解)、Fair AI Schedule(创业产品,尚未上线)等局部尝试。我们的链路设计具有稀缺性,且「人工审核」环节恰好踩中学术界指出的最大风险点。

---

## 一、机组/员工排班(crew scheduling / rostering)

### 1.1 Jeppesen(Boeing)Crew Pairing / Rostering —— 规则语言路线(RAVE)

- **规则引擎**:RAVE 是 Jeppesen(原 Carmen Systems)机组与网络运营产品中的**声明式建模语言(DSL),用于建模成本与合法性规则**;求解端是 Carmen 的优化求解器。规则不是硬编码在主程序里,而是外置为 RAVE 规则文件,这正是 Jeppesen 能服务上百家航司、每家规则不同的根基。([EverybodyWiki: Rave language](https://en.everybodywiki.com/Rave_language),[Jeppesen Crew Pairing 官网](https://ww2.jeppesen.com/airline-crew-optimization-solutions/airline-crew-pairing/))
- **业务人员自助程度:低,需「规则工程师」**。证据:Qantas 的系统分析师岗位要求「用 Python 和 RAVE 开发、分析机组排班与班表应用,把业务需求翻译成技术规格」([Qantas 招聘帖](https://builtin.com/job/systems-analyst/10654694));社区甚至有 VSCode 的 Rave 语法高亮插件([VSCode Marketplace](https://marketplace.visualstudio.com/items?itemName=AusbelDev.vscode-rave)),Jeppesen 自己也按「规划员/专家用户/开发员」分级开设培训课程([Jeppesen 培训页](https://ww2.jeppesen.com/training-and-pilot-supplies/product-training-for-flight-planning-and-crew-solutions/product-training-crew-solutions/))。航司选型时把「RAVE 带来的灵活性」列为采购理由([Aegean 案例](https://news.jeppesen.com/aviator-articles/frm-news-flash-october-2019/))。
- **学术佐证**:查尔姆斯理工有专门论文研究 RAVE 这类「机组配队高级规则建模语言」([ResearchGate](https://www.researchgate.net/publication/252347688_High_Level_Rule_Modeling_Language_for_Airline_Crew_Pairing));2018 年另一篇 Jeppesen 指导的硕士论文已经在探索「用语义分析辅助排班优化」,即 NLP 解析规则文本([Chalmers ODR](https://odr.chalmers.se/bitstreams/13daed0e-974d-4a04-a345-acc936bb19c4/download))——说明连 Jeppesen 也只在研究层面做过自然语言→规则的尝试。
- **对我们的借鉴**:RAVE 证明「规则外置为可读资产」是支撑多客户、多变规则的正确架构;但它把成本转嫁给了客户(要养规则工程师)。我们的「LLM 提取 + 模板库」本质上是在用 AI 替代 RAVE 规则工程师,把 Jeppesen 模式的表达力保留、把门槛打掉。

### 1.2 Merlot.aero —— 业务规则库 + 可视化规则界面

- **规则配置方式**:官方描述为「内置合规逻辑与机组算法……**一套完整的业务规则库(business rule library),配易于理解的可视化规则叙述/界面(visual rules narrative/interface)**,便于适配合规条例」([Microsoft Marketplace](https://marketplace.microsoft.com/en-us/product/merlotaero_2998360.merlot_aero))。优化端同样做 pairing/roster 情景计算([Crew Optimization 页](https://marketplace.microsoft.com/en-in/product/web-apps/merlotaero_2998360.merlot_aero_for_airline_crew_optimization?tab=Overview))。
- **业务人员自助程度:中高**——「可视化规则叙述」的卖点就是让规则对非开发人员可读可改,无需写 DSL。
- **对我们的借鉴**:证明在航空严肃场景,「规则库 + 可视化配置」可以替代 DSL 成为商品化卖点;规则的可读叙述(narrative)本身就是交付物,与我们「LLM 提取结果要给人审核」的形态一致。

### 1.3 Sabre / Amadeus / IBS / PDC —— 约束内置 + 集成路线

- **Sabre AirVision Crew Manager**:把资质(qualification)与有效期(currency)检查直接内嵌进 pairing 与 roster 生成,即约束是产品内置能力而非用户可写语言([ZipDo 评测](https://zipdo.co/best/flight-crew-rostering-software/))。
- **Amadeus SkySYM**:定位是航班时刻稳健性仿真(多人协同模拟),不是机组规则配置工具([Amadeus 官网](https://amadeus.com/en/airlines/products/skysym))。
- **IBS iFlight Crew**:SaaS 化机组管理平台,强调微服务/API-first、模块化「按需裁剪」,规则以平台内置合规模块交付([IBS 官网](https://www.ibsplc.com/solutions/iflight))。
- **PDC FlightCrew**:提供 Pairing Optimiser 与 Roster Optimiser,产出「合法、均衡、可证明公平」的班表([PDC Optimisers](https://www.pdc.com/airline-solution/optimisers/),[FlightCrew](https://www.pdc.com/airline-solution/flightcrew/))。
- **对我们的借鉴**:这一梯队说明「把常见约束(资质、疲劳、法规)做成开箱即用的内置项」是行业基线;我们的模板库上线时应预置一批航空/酒店领域常见规则模板,而不是让用户从零配置。

---

## 二、通用排班 SaaS(员工班表)

### 2.1 Deputy —— 「Stress Profile」模板化疲劳规则

- **规则配置方式**:疲劳/工时规则做成 **Stress Profile(压力档案)**:系统提供默认档案列表,管理员选一个套到员工头上即可;档案限定排班工时上限、班次间隔休息等,触发时给经理发告警([设置 Stress Profile](https://help.deputy.com/hc/en-au/articles/4658226793999-Set-up-stress-profiles-and-fatigue-management),[企业版说明](https://help.deputy.com/hc/en-au/articles/4755140064911-Enterprise-Stress-profiles-and-employee-set-up))。薪酬规则(Pay Conditions)同理,自定义档案属于「专业服务」交付([Deputy 博客](https://www.deputy.com/blog/how-much-do-you-really-know-about-u-s-wage-and-hour-laws))。资质用 training tags 在排班时校验([Deputy 帮助中心](https://help.deputy.com/hc/en-au/articles/16996662827279-Viewing-employee-information-on-the-Schedule-tab-BETA))。
- **配置形态**:模板选择 + 参数 + 告警开关,无规则语言。
- **对我们的借鉴**:「档案(profile)= 一组规则的命名集合,按人/部门套用」是非常符合业务人员心智的抽象;我们的模板库也可以支持「规则包/档案」级别的启用与绑定。

### 2.2 UKG(Kronos)—— 预置法规规则库

- **规则配置方式**:UKG Shiftboard 内置**疲劳规则库**,覆盖最大班时长、班间休息,以及 API RP 755、PHMSA 等行业标准,排班全周期自动做规则校验、只让合格员工被排入([UKG Shiftboard 疲劳排班](https://www.ukg.com/learn/resources/product-info/ukg-shiftboard-safety-centric-workforce-scheduling),[工会合规](https://www.ukg.com/glossary/how-ukg-shiftboard-helps-union-compliance));UKG TeleStaff 用「基于规则的自动化」对齐资质、证书、工会与 HR 政策([UKG TeleStaff 产品单](https://www.ukg.com/sites/default/files/2025-12/PS0335_UKGTeleStaffCloudforLawEnforcement_v5.pdf))。
- **业务人员自助程度:中**——管理员配置规则参数与适用范围,规则逻辑本身由厂商随法规更新维护(劳动法变化由厂商跟进,这是 SaaS 的核心卖点)。
- **对我们的借鉴**:「厂商/平台方维护模板、客户填参数」的分工模式值得采用——模板库由我们(或领域专家)预置并版本化,业务人员只实例化。

### 2.3 When I Work / Sling —— 轻量开关 + 阈值告警

- When I Work:Scheduling Settings 里提供排班规则(如每周必需休息)以「满足本地法规」,超限/超工时只给告警图标([Scheduling Settings](https://help.wheniwork.com/articles/scheduling-settings/),[Overtime Visibility](https://help.wheniwork.com/articles/overtime-visibility/))。
- Sling:在 Settings > Labor Cost 里开启加班计量与告警([Sling 帮助中心](https://support.getsling.com/en/articles/660998-how-do-i-measure-overtime))。
- **对我们的借鉴**:轻量产品的规则是「开关 + 阈值 + 告警」而非求解约束,适合非关键规则;我们的模板可以分级:硬约束(参与 CP-SAT 求解)与软提醒(页面告警),避免所有规则都进求解器拖慢求解。

---

## 三、优化引擎 / 求解器产品化

### 3.1 Timefold(原 OptaPlanner)—— 与本设计最同构的参照

Timefold 有两层产品,正好对应我们「代码层」与「配置层」的关系:

- **求解器层(开发者)**:Constraint Streams,用 Java/Kotlin 代码声明约束([官方文档](https://docs.timefold.ai/timefold-solver/latest/constraints-and-score/score-calculation));复杂劳动法规则要用「滚动窗口分组 + 条件罚则」等模式手写([Timefold 博客:劳动法→可扩展约束](https://timefold.ai/blog/complex-labor-laws-to-scalable-conditional-constraints))。这一层等价于我们用 OR-Tools CP-SAT 写模板实现。
- **产品层(Employee Shift Scheduling model)**:把排班约束做成**固定目录的托管模型**,用户通过 JSON 输入数据集启用规则:
  - 每条规则有**固定的约束级别**,很多规则提供 **REQUIRED(硬)与 PREFERRED(软)两个版本**,选哪个版本就是选软硬;
  - 参数化:如周工时规则填 `minutesWorkedLimit`(40h=2400 分钟软上限 + 48h=2880 分钟硬上限两版本同开);
  - 软约束之间用**权重**竞争,权重为 0 等于关闭该约束;
  - 多套目标组合保存为**配置档案(configuration profile)**,求解时选用;
  - 依赖可选输入的约束,数据里没给就不生效。
  ([Constraints and weights FAQ](https://docs.timefold.ai/employee-shift-scheduling/latest/faq/constraints-and-weights),[Getting started](https://docs.timefold.ai/employee-shift-scheduling/latest/getting-started-with-employee-scheduling))
- **业务人员自助程度**:配置面是结构化 JSON/表单,懂业务的实施顾问可自助;新约束种类(目录里没有的)仍需厂商开发。
- **对我们的借鉴(最直接)**:
  1. 模板 = 固定目录 + 每模板硬/软双版本;
  2. 参数即表单字段(`minutesWorkedLimit` 式命名直白);
  3. 权重与配置档案是现成的「多目标管理」答案;
  4. 「数据缺则约束不生效」是优雅的降级策略;
  5. 短板也正是我们的机会:它的规则目录是封闭的,新规则种类不能由用户自助新增——我们用「LLM 提取 → 新模板」补这一环。

### 3.2 Gurobi —— 求解器厂商的 LLM 化尝试

- 传统面:workforce scheduling 只提供 Jupyter/Python 建模示例和在线 demo,约束是代码([Gurobi workforce 示例](https://www.gurobi.com/jupyter_models/workforce-scheduling/),[demo](https://www.gurobi.com/resources/demos/workforce-scheduling-demo))。
- 新面:**Gurobi Intelligence Hub** 已把 LLM 辅助建模产品化——含 Modeler(自然语言描述→优化模型)、Explainer、Gurobot、MCP Server;其教程里就有「我运营一个小团队、要做两周班表」的自然语言 workforce 示例([Gurobi Intelligence: workforce](https://docs.gurobi.com/projects/intelligence/en/current/examples/classic/workforce.html))。
- **对我们的借鉴**:求解器厂商自己也才把「NL→模型」做到「辅助建模助手」级别(面向建模者提效,不是面向业务人员的生产规则库),且落地在 MIP 而非排班专用领域——说明通用 NL→求解路线尚嫩,领域化(我们做的)更有可行性。

### 3.3 OR-Tools 生态

- OR-Tools 是纯开源库(CP-SAT 等),**没有任何官方的规则配置产品层**;生态内与 LLM 的结合主要出现在学术评测(CP-Bench 用 OR-Tools CP-SAT 的 Python 接口作为三档目标之一,见 4.1)。即:选 OR-Tools 意味着「模板库 + 页面配置」这层必须自建,没有现成生态位可占。

### 3.4 BRMS(Drools / DecisionRules)—— 业务人员维护规则的成熟模式

- **Drools / Red Hat Decision Manager**:技术侧用 DRL 自由书写;业务侧提供**引导式规则(guided rules)、引导式规则模板(guided rule templates)、决策表(含 Excel 上传)**,编译为 DRL 执行([引导式规则](https://docs.redhat.com/en/documentation/red_hat_decision_manager/7.1/html-single/designing_a_decision_service_using_guided_rules/index),[规则模板](https://docs.redhat.com/en/documentation/red_hat_process_automation_manager/7.0/html-single/designing_a_decision_service_using_guided_rule_templates/index),[决策表上传](https://docs.redhat.com/en/documentation/red_hat_process_automation_manager/7.0/html-single/designing_a_decision_service_using_uploaded_decision_tables/index))。**「模板 + 决策表」正是 BRMS 二十年验证下来的业务自助模式**:开发者定义模板结构(字段、条件骨架),业务分析师在表格里填行。
- **DecisionRules**:云原生 BRMS,决策表「用起来像 Excel」,业务团队直接维护规则,内置测试与版本管理([Decision Table 产品页](https://www.decisionrules.io/en/product/decision-table/),[Rule Engine](https://www.decisionrules.io/en/product/rule-engine/));并提供 MCP Server,让 ChatGPT/Claude 直接读写、测试规则([DecisionRules MCP Server](https://www.decisionrules.io/en/articles/decision-rules-mcp-server-build-and-manage-business-rules-from-chat-gpt-claude-and-copilot/))。
- 第三方对比的共识:Drools 适合有深厚规则工程能力的 Java 团队,DecisionRules 让「工程 + 部分可视化编写」提速,真正的业务自助还要配治理(RBAC、审计、maker-checker 双人复核)([Nected 对比文](https://www.nected.ai/us/blog-us/drools-vs-decisionrules))。
- **对我们的借鉴**:
  1. 「规则模板(开发定骨架)+ 决策表/表单(业务填参数)」的分工可直接搬到 CP-SAT 模板库;
  2. 规则的**版本管理、测试执行、双人复核(maker-checker)**是业务自助的必备治理件——正好与我们「人工审核」环节契合;
  3. 但 BRMS 本质是 if-then 决策引擎,不解决「全局最优分配」;我们是「BRMS 的规则管理体验 + CP-SAT 的求解能力」,两者拼起来才是完整答案。

---

## 四、「LLM 提取规则 + 约束求解」组合的稀缺性确认

### 4.1 学术界:活跃但一致认为「未成熟」

| 工作 | 内容 | 对我们的意义 |
|---|---|---|
| Text2Zinc 数据集([arXiv 2503.10642](https://arxiv.org/html/2503.10642v1)) | 跨领域 NL→MiniZinc 建模基准 | 基线评测结论:强 LLM 也「还不是按一下即成的技术」 |
| text2model([GitHub skadio/text2model](https://github.com/skadio/text2model)) | LLM 建模副驾,目标 MiniZinc,可对接 CP-SAT/Gurobi 等 | 证明多求解器后端可行 |
| CP-Bench([arXiv 2506.06052](https://arxiv.org/pdf/2506.06052v1)) | 评测 LLM 生成 MiniZinc / CPMpy / **OR-Tools CP-SAT** 代码的能力 | 直接评测了我们用的求解器,错误率仍可观 → 人工审核不可省 |
| Gala([arXiv 2509.08970](https://arxiv.org/html/2509.08970v1)) | 按「全局约束类型」拆分多 LLM Agent 协同建模 | 提示我们的 LLM 提取也可按约束模板类型分工 |
| MCP-Solver([arXiv 2501.00539](https://arxiv.org/html/2501.00539v1)) | 用 MCP 协议让 LLM 创建/编辑/校验约束模型 | 「LLM + 求解器工具调用」的标准接口形态 |
| RAGDYS([arXiv 2405.06697](https://arxiv.org/pdf/2405.06697v1.pdf)) | RAG + LLM 把自然语言新约束加进既有排班模型,无需优化专家 | 与我们「已有模板库 + 新规则种类」场景最接近的学术原型 |
| Jeppesen 语义分析论文(2018,[Chalmers ODR](https://odr.chalmers.se/bitstreams/13daed0e-974d-4a04-a345-acc936bb19c4/download)) | NLP 解析规则文本辅助排班优化 | 行业领导者 7 年前就研究过,未见产品化 |

### 4.2 商业侧:只有局部尝试,无完整对标

- **Gurobi Intelligence(Modeler)**:NL→优化模型的建模助手,面向建模者而非业务规则库(见 3.2)。
- **DecisionRules MCP Server**:LLM 可读写 BRMS 规则,但 BRMS 不做全局优化排班(见 3.4)。
- **Fair AI Schedule([fairaischedule.com](https://www.fairaischedule.com/))**:「用大白话描述排班规则,AI 解析成结构化、可执行的规则」——定位与我们最像,但官网标注 **Coming Soon**,未上线。
- **RosterElf / Xytech AI 等「AI 排班」**:是 LLM 直接生成/修改班表草稿([RosterElf](https://www.rosterelf.com/blog/chatgpt-vs-claude-for-staff-rostering),[Xytech on AWS](https://aws.amazon.com/blogs/media/how-xytech-ai-cut-media-production-scheduling-from-hours-to-minutes-with-aws/)),**没有经过「规则提取→人审→约束求解」的可审计链路**,合规严肃场景不可用。

**结论:把「LLM 规则提取 + 人工审核 + 参数化模板 + CP-SAT 求解」串成生产链路的商业产品,目前没有搜到;最接近的是学术原型(RAGDYS)和一个未上线的创业公司。链路稀缺性确认。** 同时学术界的共识错误率也反证:人工审核不是可选项,是这条链路的立身之本。

---

## 五、对我们「模板库 + 页面配置」设计的借鉴清单

1. **规则分层是行业共识**:DSL(Jeppesen RAVE)→ 可视化规则库(Merlot.aero)→ 参数模板(Timefold/Deputy/UKG)→ 开关告警(Sling/WIW),表达力与门槛成反比。我们选参数模板层,同时保留「LLM 生成新模板」作为通向 DSL 层表达力的通道。
2. **模板双版本设计**:同一业务规则提供硬/软两个版本(Timefold 的 REQUIRED/PREFERRED),业务人员选版本+填参数,不必理解软硬约束的工程含义。
3. **配置档案(configuration profile)**:把「一组模板+参数+权重」打包成命名档案,按场景(旺季/淡季、航班/酒店)启用——Deputy 的 Stress Profile、Timefold 的 profile 都验证了这一抽象。
4. **权重即业务语言**:软约束间用权重表达优先级,权重 0 = 关闭;调权重的正确姿势是「跑代表性数据 → 对比指标 → 迭代」(Timefold 的方法论),我们需要配套提供「试算 + 指标对比」页面。
5. **治理照搬 BRMS**:模板/规则的版本管理、测试执行、maker-checker 双人审核(我们的人工审核环节)、审计日志,是业务自助的前置条件,不是锦上添花。
6. **优雅降级**:数据缺失时约束自动不生效(Timefold),避免因输入不全导致整单不可解;硬约束宁少勿多,否则大量工作无法分配(Timefold 明确警告)。
7. **LLM 提取按模板类型分工**:Gala 的「按约束类型拆 Agent」思路可用于提高提取准确率;提取结果必须落进「模板 + 参数」的结构,而不是自由文本,才进得了求解链路。
8. **预置领域模板包**:航空(资质/疲劳/休息)、酒店(班次/资质/法规)各预置一批常见模板,客户开箱即用——Sabre/IBS/PDC 的内置约束、UKG 的法规库都是这个打法。

---

## 附:主要信息来源

- Jeppesen:[Crew Pairing 官网](https://ww2.jeppesen.com/airline-crew-optimization-solutions/airline-crew-pairing/) · [Aegean 选 RAVE 的案例](https://news.jeppesen.com/aviator-articles/frm-news-flash-october-2019/) · [RAVE 语言说明(EverybodyWiki)](https://en.everybodywiki.com/Rave_language) · [Qantas 招聘(RAVE 开发岗)](https://builtin.com/job/systems-analyst/10654694) · [RAVE 建模语言论文](https://www.researchgate.net/publication/252347688_High_Level_Rule_Modeling_Language_for_Airline_Crew_Pairing) · [Jeppesen 语义分析研究(2018)](https://odr.chalmers.se/bitstreams/13daed0e-974d-4a04-a345-acc936bb19c4/download)
- 其他航空:[Merlot.aero(Microsoft Marketplace)](https://marketplace.microsoft.com/en-us/product/merlotaero_2998360.merlot_aero) · [Sabre/ZipDo 评测](https://zipdo.co/best/flight-crew-rostering-software/) · [Amadeus SkySYM](https://amadeus.com/en/airlines/products/skysym) · [IBS iFlight](https://www.ibsplc.com/solutions/iflight) · [PDC Optimisers](https://www.pdc.com/airline-solution/optimisers/)
- 通用排班:[Deputy Stress Profile](https://help.deputy.com/hc/en-au/articles/4658226793999-Set-up-stress-profiles-and-fatigue-management) · [UKG Shiftboard 疲劳规则库](https://www.ukg.com/learn/resources/product-info/ukg-shiftboard-safety-centric-workforce-scheduling) · [UKG TeleStaff](https://www.ukg.com/sites/default/files/2025-12/PS0335_UKGTeleStaffCloudforLawEnforcement_v5.pdf) · [When I Work Scheduling Settings](https://help.wheniwork.com/articles/scheduling-settings/) · [Sling 加班设置](https://support.getsling.com/en/articles/660998-how-do-i-measure-overtime)
- 求解器/规则平台:[Timefold ESS Constraints & Weights](https://docs.timefold.ai/employee-shift-scheduling/latest/faq/constraints-and-weights) · [Timefold Constraint Streams](https://docs.timefold.ai/timefold-solver/latest/constraints-and-score/score-calculation) · [Timefold 劳动法博客](https://timefold.ai/blog/complex-labor-laws-to-scalable-conditional-constraints) · [Gurobi workforce 示例](https://www.gurobi.com/jupyter_models/workforce-scheduling/) · [Gurobi Intelligence Hub](https://docs.gurobi.com/projects/intelligence/en/current/examples/classic/workforce.html) · [Red Hat 引导式规则模板](https://docs.redhat.com/en/documentation/red_hat_process_automation_manager/7.0/html-single/designing_a_decision_service_using_guided_rule_templates/index) · [DecisionRules 决策表](https://www.decisionrules.io/en/product/decision-table/) · [DecisionRules MCP Server](https://www.decisionrules.io/en/articles/decision-rules-mcp-server-build-and-manage-business-rules-from-chat-gpt-claude-and-copilot/) · [Drools vs DecisionRules(Nected)](https://www.nected.ai/us/blog-us/drools-vs-decisionrules)
- LLM×约束求解:[Text2Zinc](https://arxiv.org/html/2503.10642v1) · [text2model](https://github.com/skadio/text2model) · [CP-Bench](https://arxiv.org/pdf/2506.06052v1) · [Gala](https://arxiv.org/html/2509.08970v1) · [MCP-Solver](https://arxiv.org/html/2501.00539v1) · [RAGDYS](https://arxiv.org/pdf/2405.06697v1.pdf) · [Fair AI Schedule](https://www.fairaischedule.com/) · [RosterElf AI rostering](https://www.rosterelf.com/blog/chatgpt-vs-claude-for-staff-rostering) · [Xytech AI(AWS)](https://aws.amazon.com/blogs/media/how-xytech-ai-cut-media-production-scheduling-from-hours-to-minutes-with-aws/)

> 说明:各厂商规则界面的细节以其官方文档/市场页公开描述为准,未做产品实测;Merlot.aero 的方案 PDF 因格式限制未逐字核对,描述引自 Microsoft Marketplace 官方条目。
