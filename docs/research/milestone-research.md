# 目标现状摸底与候选里程碑

- 调研时间:2026-11-30(第二版,纳入 GitHub 仓库与 AWS 部署核实)
- 调研对象:长期目标「根据用户给出的业务目标,完成相应的设计和编码工作,直到目标达成。」
- 调研人:travel
- 调研方式:gh / git 只读查看仓库 + AWS CLI 只读核实部署

## 一、项目是什么

仓库:[penghui1234/travel-flight-optimizer](https://github.com/penghui1234/travel-flight-optimizer)(私有)

**Travel Flight Optimizer:旅行乘客与航班分配及约束求解系统。** 业务流程:

1. 用户上传 `rules.xlsx`(规则表)和 `hb.xlsx`(航班表);
2. MCP Lambda 用 pandas 从 Excel 提取人员、航班、往返对、国内联程、航司数据;
3. AgentCore Harness(LLM)把自然语言规则转成 16 类标准约束,另一个 Harness 独立复核;
4. Web 页面两关人工审核(规则审核、资源审核),Step Functions 任务令牌暂停等待;
5. Solver Lambda 用 OR-Tools CP-SAT 两阶段优化(便利性 + 成本)生成分配;
6. 下载 `solution.csv` / `stats.csv`;不满意可回环重新调整。

设计要点:LLM 只做规则结构化,不做求解;求解由确定性 CP-SAT 完成;按 S3 `sessions/{id}/` 前缀隔离会话。

## 二、代码与技术现状

| 项 | 现状 |
| --- | --- |
| 分支 / 提交 | 单分支 `initial-import`,单提交 `8df2003`(2026-11-18) |
| Python 代码量 | 约 6620 行 |
| 主要模块 | `pipeline/`(约束编译+求解,98.6 KB)、`web/`(Flask,139.7 KB)、`lambda/`(MCP 工具+Solver,63.5 KB)、`deploy/setup.py`(109.4 KB)、`skills/`(7 个提取/校验技能) |
| 部署方式 | **自研脚本 `deploy/setup.py`**(非 CloudFormation/CDK/Serverless),按指纹增量创建/更新 11 类资源 |
| 基础设施文档 | `aws-architecture.md` + drawio 图;`INSTALL-cn.md`(部署指南+排障记录) |
| 测试 | **无测试文件**(无 tests/ 目录、无 pytest 用例) |
| CI/CD | **无**(无 `.github/workflows`) |

## 三、AWS 部署现状(只读核实,账户 828414850215)

> ⚠️ **区域更正**:补充信息称部署在 us-east-1,但核实结果为 **ap-northeast-1(东京)**:us-east-1 无任何 cyts Lambda;S3 Bucket 名均含 `ap-northeast-1`。以下均为 ap-northeast-1 实测。

| 资源 | 状态 |
| --- | --- |
| Lambda ×3 | `cyts-solver`、`cyts-mcp-tools`、`cyts-web`(均 python3.11,创建于 2026-11-18) |
| Step Functions | `cyts-scheduling-workflow`(2026-11-18 创建) |
| S3 ×2 | `cyts-scheduling-…-ap-northeast-1`(业务数据)、`cyts-web-…-ap-northeast-1`(静态站点) |
| CloudFront | `dbxjpr4fe5koq.cloudfront.net`,Deployed,备注 "cyts static web distribution" |

**执行历史(功能完成度的直接证据)**:

- 全部执行中 **2 次 SUCCEEDED**(均在 2026-11-18);其后至 11-20 的约 10 次全部 FAILED。
- 最近一次 FAILED(11-20)的执行轨迹显示**完整走通了全部 8 个功能节点**:
  `ExtractResources → ExtractConstraints → ValidateConstraints → WaitForConstraintReview → SaveApprovedConstraints → WaitForResourceReview → Solve → SaveSolveStatus → WaitForReviewDecision → 回环到 WaitForConstraintReview`,最终错误为 **`States.Timeout`** —— 即流程在第二次人工审核等待中超时,不是功能缺陷。
- 结论:**部署形态完整,端到端链路(含求解与回环)已被真实执行触达;当前主要失败模式是人工审核等待超过状态机超时。**

**已知未修复缺陷**(`INSTALL-cn.md` 第 12.4 节明确记录):Harness 执行角色缺少 Bedrock 模型调用权限(`bedrock:InvokeModel*`),需在 `deploy/setup.py` 中永久修复。

## 四、可衡量的东西(基线)

| 指标 | 基线值 |
| --- | --- |
| 代码量 | Python 6620 行 |
| 功能节点触达 | 状态机 8 个功能节点全部触达(是) |
| 端到端成功 | 2 次 SUCCEEDED / 约 12 次执行 |
| 自动化测试 | 0 个 |
| CI 流水线 | 无(否) |
| 部署资源 | 11 类 AWS 资源已创建(是) |
| 已记录未修复缺陷 | 1 个(Harness Role Bedrock 权限) |

## 五、候选里程碑(结合本项目)

### M1:端到端上线验证通过

- **检查方式**:是/否。
- **目标值**:在部署环境(ap-northeast-1)完成一次完整业务操作 —— 上传两份 Excel → 双审核 → 求解 → 下载 `solution.csv`/`stats.csv`,且对应 Step Functions 执行最终状态为 **SUCCEEDED**。
- **现状基线**:最近一次完整链路在审核回环等待中 `States.Timeout`;需一并核查状态机超时配置与人工审核节奏是否匹配。
- **理由**:系统已部署、全链路节点已触达,首个里程碑应证明"业务真正可用",而非仅"资源已创建"。

### M2:求解核心建立测试基线

- **检查方式**:是/否 + 数字。
- **目标值**:`pipeline/`(约束编译与 CP-SAT 求解)存在自动化测试,测试通过率 100%(报告 `X/X 通过`);测试可用一条命令在本地运行。
- **现状基线**:0 个测试。
- **理由**:分配正确性完全由 `pipeline/` 的确定性求解器决定(LLM 不参与求解),它是业务核心;当前无任何回归保护,后续任何需求迭代都无法安全改动该模块。

### M3:已知缺陷修复并建立 CI

- **检查方式**:是/否。
- **目标值**:(1) `INSTALL-cn.md` 12.4 记录的 Harness 执行角色 Bedrock 权限缺陷在 `deploy/setup.py` 中修复(是);(2) 仓库存在 CI 配置(如 `.github/workflows`),提交时自动运行 M2 的测试(是);(3) 修复后重新部署验证通过(是)。
- **理由**:12.4 是项目文档自己记录的技术债,直接阻塞原生 Bedrock 模式部署;无 CI 则 M2 的测试无法持续生效;重部署验证闭环部署链路。

## 六、说明

- 三个里程碑按「先证明能用(M1)→ 再保证改得动(M2)→ 最后补上持续交付能力(M3)」排序,均可独立用 是/否 或数字报告进度。
- 区域以实测为准:ap-northeast-1。若业务确需 us-east-1,重新部署本身可作为追加里程碑。
- 调研快照保存在 scratch 克隆中,会话结束后自动回收;仓库本体未做任何修改(全程只读)。
