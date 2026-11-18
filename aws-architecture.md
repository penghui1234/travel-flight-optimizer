# Travel Flight Optimizer AWS 架构说明

## 架构目标

系统将团体出行 Excel 中的人员、航班和自然语言规则转换为结构化资源与约束。在两次人工审核后，使用 OR-Tools CP-SAT 求解器生成可下载的航班分配结果。系统以会话为单位隔离输入、审核产物和结果。

## 主处理流程

1. 业务人员通过浏览器访问 CloudFront 托管的 Web 页面，并使用 HTTPS 调用 API Gateway。
2. API Gateway 将请求转发至 Flask Web Lambda。Web Lambda 通过 Amazon Cognito 校验 JWT，并在 DynamoDB 查询或维护用户审批状态。
3. 用户上传的 `rules.xlsx` 和 `hb.xlsx`、会话元数据、审核 JSON、求解结果和 CSV 文件统一存入 Amazon S3。
4. Web Lambda 启动 Step Functions。工作流先调用 MCP Lambda 用 pandas 提取人员、航班、往返航班对、国内联程和航司数据。
5. Step Functions 通过 MCP Lambda 调用 AgentCore Gateway 与两个 AgentCore Harness：一个负责从规则表提取 16 类标准约束，另一个独立复核约束与覆盖情况。
6. Web 页面在约束和资源两个关卡暂停工作流，供用户审核、修改并提交结构化 JSON。
7. 审核完成后，Step Functions 调用 Solver Lambda。该 Lambda 从 S3 下载审核后的 `constraints.json` 与 `resources.json`，执行两阶段 CP-SAT 优化。
8. Solver Lambda 将 `solution.csv`、`stats.csv` 和状态摘要写回 S3，Web 页面再展示分配结果。用户可选择结束，或返回约束审核环节重新调整。

## 服务职责

| AWS 服务 | 用途 |
|---|---|
| Amazon CloudFront | 分发 Web 前端入口。 |
| Amazon API Gateway | 提供 HTTPS API，并向 Web Lambda 代理请求。 |
| AWS Lambda（Web） | Flask 页面/API、JWT 校验、上传、人工审核、任务状态及结果下载。 |
| Amazon Cognito | 用户注册、登录和 JWT 令牌签发。 |
| Amazon DynamoDB | 保存用户审批状态与角色。 |
| Amazon S3 | 保存 Excel、会话状态、提取结果、审核结果、Harness 转录和 CSV 结果。 |
| AWS Step Functions | 编排提取、校验、人工审核、求解和重新调整循环。 |
| AWS Lambda（MCP） | Excel 预览、pandas 资源提取、结构化约束读写，以及 Harness 调用封装。 |
| Amazon Bedrock AgentCore | Gateway 暴露 MCP 工具，Harness 执行规则抽取与独立校验 Agent。 |
| Amazon Bedrock / LiteLLM | 为 Harness 提供推理模型。LiteLLM 是可选模型提供方式。 |
| AWS Lambda（Solver） | 运行 OR-Tools CP-SAT，两阶段优化便利性和成本。 |
| AWS Secrets Manager | 可选保存 LiteLLM API Key，供 AgentCore Identity 获取。 |
| Amazon CloudWatch | 保存 AgentCore Runtime 与应用运行日志。 |

## 关键设计决策

- **LLM 不直接求解。** LLM 仅将规则文本转换为受 Schema 约束的 16 类规则，并由独立 Validator 复核。真正的分配由确定性的 CP-SAT 求解器完成。
- **人工审核处于工作流关键路径。** Step Functions 使用任务令牌在约束审核、资源审核和结果决策阶段暂停，避免未经确认的数据进入求解器。
- **以 S3 会话前缀隔离数据。** 每次上传创建独立的 `sessions/{session_id}/` 前缀，归属校验由 Web Lambda 根据用户 Cognito `sub` 实施。
- **不可行结果可解释并可回环。** 求解器输出阻断候选、规则冲突和资源摘要。工作流不直接失败，而是允许用户调整后重新求解。
- **模型提供方可切换。** 部署脚本支持 Amazon Bedrock 或 LiteLLM。使用 LiteLLM 时，明文 API Key 会被写入 Secrets Manager，并转换为 AgentCore Identity 可用的凭证引用。

## 图中边线说明

- 实线表示主请求或主数据处理路径。
- 虚线表示辅助读写、可选凭证或日志路径。
- 图中资源名称为逻辑角色，实际区域、资源前缀和 ARN 由 `CYTS_REGION` 与部署环境变量决定。
