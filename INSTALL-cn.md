# 航班分配系统部署指南（中文）

本文说明如何在 AWS 东京区域（`ap-northeast-1`）的 Amazon Linux 2023 Arm64 EC2 上，手工执行本项目自带的部署脚本。

> 本文的“手工部署”是指由部署人员在 EC2 上逐步执行命令；基础设施资源由 `deploy/setup.py` 自动创建或复用。
>
> 部署会创建或更新 S3、IAM、Amazon Bedrock AgentCore、Lambda、Step Functions、Cognito、DynamoDB、API Gateway、CloudFront、CloudWatch Logs 和可选的 Secrets Manager 资源。请使用具备相应权限的测试账号或受控部署角色。

## 1. 部署前提

### 1.1 推荐运行环境

| 项目 | 建议值 |
| --- | --- |
| AWS 区域 | `ap-northeast-1`（东京） |
| 操作系统 | Amazon Linux 2023 |
| CPU 架构 | Arm64 |
| EC2 实例类型 | `c7g.xlarge` |
| 磁盘 | 至少 30 GiB gp3 |
| 登录方式 | 优先使用 Systems Manager Session Manager；如使用 SSH，只允许受信任来源访问 |
| 网络 | EC2 需要访问 GitHub、PyPI、Amazon ECR Public 和 AWS 服务端点的出站网络 |

项目默认按 `arm64` 构建 Lambda。不要在 Windows 主机上直接执行部署脚本：脚本会调用 Docker 构建 Lambda Linux 依赖层，并依赖 Linux 的 UID/GID 语义。

### 1.2 部署身份权限

推荐为部署 EC2 附加专用 Instance Profile，避免在服务器保存长期访问密钥。部署身份至少需要管理下列服务：

```text
IAM、STS、S3、Lambda、Step Functions、Bedrock、Bedrock AgentCore、
API Gateway、Cognito、DynamoDB、CloudFront、CloudWatch Logs、Secrets Manager
```

首次验证可在隔离测试账号中使用受控的高权限部署角色。生产环境应收敛为最小权限，并通过权限边界、CloudTrail 和资源标签限制风险。

### 1.3 项目源码

以下命令假设项目放在 `/opt/travel-flight-optimizer`。请根据实际目录调整路径。

#### 第一步：配置 GitHub 只读 Deploy Key

新部署机默认没有任何 GitHub 凭证，直接 clone 私有仓库会被拒绝（见 10.2）。先在部署机上生成一对部署专用密钥（不设口令，直接回车）：

```bash
ssh-keygen -t ed25519 -C "cyts-deploy" -f ~/.ssh/cyts_deploy_ed25519 -N ""

cat ~/.ssh/cyts_deploy_ed25519.pub
```

复制打印出的整行公钥，添加到 GitHub：仓库 `penghui1234/travel-flight-optimizer` → **Settings → Deploy keys → Add deploy key**，Title 填部署机标识（如 `cyts-ec2-tokyo`），保持只读即可。

> 仓库属于组织时，也可以把公钥添加到拥有该仓库 Read 权限的 GitHub 账号（Settings → SSH and GPG keys）。

让 ssh 访问 GitHub 时默认使用这把密钥：

```bash
mkdir -p ~/.ssh
cat >> ~/.ssh/config <<'EOF'
Host github.com
  IdentityFile ~/.ssh/cyts_deploy_ed25519
EOF
chmod 600 ~/.ssh/config
```

验证连通（首次连接会提示确认 GitHub 主机指纹，输入 `yes`）：

```bash
ssh -T git@github.com
```

期望输出：`Hi <用户名>! You've successfully authenticated, but GitHub does not provide shell access.`

> 不能或不方便配置 Deploy Key 时，也可以在其他机器上把源码打包，用 `scp` 上传到部署机后解压（需先 `sudo yum install -y unzip`）。

#### 第二步：克隆仓库

```bash
sudo mkdir -p /opt/travel-flight-optimizer
sudo chown "$USER":"$USER" /opt/travel-flight-optimizer

git clone git@github.com:penghui1234/travel-flight-optimizer.git \
  /opt/travel-flight-optimizer
```

确认下载成功：

```bash
export PROJECT_DIR=/opt/travel-flight-optimizer
cd "$PROJECT_DIR"
git status
git log -1 --oneline
```

## 2. 安装部署依赖

### 2.1 Docker、Git 与 Python 3.11

```bash
sudo yum update -y
sudo yum install -y git python3.11 python3.11-pip docker

sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
newgrp docker

docker version
python3.11 --version
git --version
```

如果系统仓库中没有 Docker 包，可使用 Docker CE 仓库安装：

```bash
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf install -y docker
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
newgrp docker
```

`docker version` 必须同时显示 Client 和 Server 信息。若没有 Server 信息，请先确认 Docker daemon 已启动。

### 2.2 Python 虚拟环境与项目依赖

```bash
export PROJECT_DIR=/opt/travel-flight-optimizer
cd "$PROJECT_DIR"

python3.11 -m venv "$PROJECT_DIR/.venv"
source "$PROJECT_DIR/.venv/bin/activate"

python -m pip install --upgrade pip
python -m pip install -r "$PROJECT_DIR/requirements.txt"
```

> 注意：旧版英文安装说明中的 `pip install -r agentcore-step-cyts/requirements.txt` 已失效。当前仓库不存在 `agentcore-step-cyts` 目录，应使用项目根目录的 `requirements.txt`。

验证文件和 Python 语法：

```bash
test -f "$PROJECT_DIR/deploy/setup.py"
test -f "$PROJECT_DIR/stepfunctions/state-machine.json"
test -f "$PROJECT_DIR/lambda/mcp_tools.py"
test -f "$PROJECT_DIR/lambda/solver_handler.py"
test -f "$PROJECT_DIR/web/static/index.html"
test -f "$PROJECT_DIR/web/static/app.js"

python -m py_compile "$PROJECT_DIR/deploy/setup.py"
```

## 3. 配置 AWS 凭证与区域

### 3.1 使用 EC2 Instance Profile

如果 EC2 已附加部署角色，SDK 会自动通过实例元数据获取短期凭证：

```bash
unset AWS_PROFILE
export CYTS_REGION=ap-northeast-1

aws sts get-caller-identity
aws configure get region
```

### 3.2 使用命名 Profile 或 IAM Identity Center

使用访问密钥 Profile：

```bash
aws configure --profile cyts-deploy
export AWS_PROFILE=cyts-deploy
```

使用 IAM Identity Center：

```bash
aws configure sso --profile cyts-deploy
aws sso login --profile cyts-deploy
export AWS_PROFILE=cyts-deploy
```

设置东京区域并验证：

```bash
export CYTS_REGION=ap-northeast-1

aws sts get-caller-identity --profile "$AWS_PROFILE"
aws --version
```

## 4. 部署前只读预检

执行以下命令不会创建项目资源，用于检查 AWS CLI、AgentCore API、Bedrock 目录和默认 Web Adapter Layer：

```bash
export CYTS_REGION=ap-northeast-1

aws bedrock-agentcore-control help >/dev/null
echo "AgentCore CLI command is available"

aws bedrock-agentcore-control list-harnesses \
  --region "$CYTS_REGION" \
  --max-results 1

aws bedrock list-foundation-models \
  --region "$CYTS_REGION" \
  --query 'modelSummaries[0].[modelId,modelName]' \
  --output table

aws lambda get-layer-version-by-arn \
  --arn "arn:aws:lambda:ap-northeast-1:753240598075:layer:LambdaAdapterLayerArm64:25" \
  --region "$CYTS_REGION" \
  --query 'LayerVersionArn' \
  --output text

docker version
```

判断标准：

- `list-harnesses` 返回空列表是正常的；命令不存在、区域不支持或 `AccessDenied` 需要先处理。
- `list-foundation-models` 应至少能返回模型信息。
- Layer 查询应返回 ARN。若失败，需要为东京区域提供兼容 Python 3.11 和 Arm64 的 `CYTS_WEB_ADAPTER_LAYER_ARN`。
- 如果没有 `bedrock-agentcore-control` 子命令，请升级到支持 AgentCore 的 AWS CLI v2。

## 5. 配置部署参数

先设置通用参数：

```bash
export CYTS_REGION=ap-northeast-1
export CYTS_PROJECT=cyts
export CYTS_LAMBDA_ARCHITECTURE=arm64
export WEB_URL_AUTH=AWS_IAM

# 请替换为实际管理员邮箱。
# 首次完成邮箱验证并登录后，该邮箱会自动成为 active + admin 管理员。
export CYTS_DEFAULT_ADMIN_EMAIL="your-admin@example.com"
```

> 注意：当前脚本要求 `CYTS_DEFAULT_ADMIN_EMAIL`。旧版英文安装说明中的 `DEFAULT_ADMIN_EMAIL` 变量名不能通过脚本校验。

### 5.1 方式 A：使用 LiteLLM（与英文安装说明一致）

若你拥有可用的 LiteLLM 兼容端点和 API Key，可使用以下配置。模型 ID 与端点是项目当前示例值，应以你的实际访问权限为准。

```bash
export CYTS_MODEL_PROVIDER=litellm
export CYTS_MODEL_ID="openai/openai.gpt-oss-120b"
export CYTS_LITELLM_API_BASE="https://bedrock-mantle.ap-northeast-1.api.aws/v1"

export CYTS_VALIDATOR_MODEL_PROVIDER=litellm
export CYTS_VALIDATOR_MODEL_ID="openai/zai.glm-5"
export CYTS_VALIDATOR_API_BASE="https://bedrock-mantle.ap-northeast-1.api.aws/v1"
```

请交互式输入 API Key，避免把密钥写入命令历史、Shell 脚本、Git 或配置文件：

```bash
read -rsp "输入规则提取模型 API Key: " CYTS_LITELLM_API_KEY
echo
export CYTS_LITELLM_API_KEY

read -rsp "输入规则复核模型 API Key: " CYTS_VALIDATOR_API_KEY
echo
export CYTS_VALIDATOR_API_KEY
```

部署脚本会将明文 API Key 写入 AWS Secrets Manager，并创建 AgentCore 可使用的凭证引用。不要将 API Key 发送给他人或提交到仓库。

### 5.2 方式 B：直接使用 Amazon Bedrock

若不使用 LiteLLM，请先在 Bedrock 控制台确认目标模型或推理配置文件在东京区域已获准访问，再设置真实可用的模型 ID：

```bash
export CYTS_MODEL_PROVIDER=bedrock
export CYTS_MODEL_ID="<东京区域可用的模型ID或推理配置文件ID>"

export CYTS_VALIDATOR_MODEL_PROVIDER=bedrock
export CYTS_VALIDATOR_MODEL_ID="<东京区域可用的模型ID或推理配置文件ID>"

unset CYTS_LITELLM_API_BASE
unset CYTS_LITELLM_API_KEY
unset CYTS_LITELLM_API_KEY_ARN
unset CYTS_VALIDATOR_API_BASE
unset CYTS_VALIDATOR_API_KEY
unset CYTS_VALIDATOR_API_KEY_ARN
```

直接 Bedrock 路径不需要 API Key，但部署角色与 AgentCore Harness 执行角色必须有对应模型或推理配置文件的调用权限。

## 6. Solver Layer 配置

项目默认使用 Docker 自动构建 Python 3.11、Arm64 兼容的 OR-Tools Solver Layer：

```bash
unset CYTS_SOLVER_LAYER_ARN
```

首次部署时，脚本会使用 Lambda Python 3.11 基础镜像构建依赖并发布 Layer。后续部署会自动复用已有的兼容版本。

如果已存在同区域、同架构、兼容 Python 3.11 的 Layer，可显式指定：

```bash
export CYTS_SOLVER_LAYER_ARN="arn:aws:lambda:ap-northeast-1:<账号ID>:layer:<Layer名称>:<版本号>"
```

## 7. 执行部署

确认已选择一种模型提供方式，并检查管理员邮箱后执行：

```bash
export PROJECT_DIR=/opt/travel-flight-optimizer
cd "$PROJECT_DIR"
source "$PROJECT_DIR/.venv/bin/activate"

python "$PROJECT_DIR/deploy/setup.py"
```

首次运行会依次创建或复用：

```text
1. S3：业务数据 Bucket 和静态网站 Bucket
2. Solver Layer：OR-Tools、NumPy、pandas 依赖层
3. IAM：Harness、Gateway、Lambda、Step Functions、Web 所需角色与策略
4. AgentCore Harness：规则提取与规则复核 Harness
5. Lambda：MCP Tools、Solver、Web Lambda
6. AgentCore Gateway：MCP 工具 Gateway 与 Lambda Target
7. Step Functions：资源提取、规则提取、人工审核、求解和回环状态机
8. Cognito：User Pool、应用客户端、登录域，以及 Managed Login v2 中文品牌样式（logo 与配色，登录页经 `lang=zh-CN` 固定中文）
9. DynamoDB：用户审批和角色表
10. API Gateway：JWT 鉴权 API
11. CloudFront：静态站点分发，`/api/*` 路由到 API Gateway
```

首次部署通常需要 15 至 45 分钟。Harness、Gateway、Lambda 和 CloudFront 都存在异步创建或更新过程。部署进行时不要重复运行同一命令。

完成后终端会输出：

```text
CloudFront Web 地址
Cognito 登录域
兼容用的 Lambda Function URL
```

脚本还会在 `deploy/config.json` 写入实际资源 ARN、URL、Bucket 名称、架构和部署指纹。该文件不包含模型 API Key，但包含环境资源标识，不应提交到 Git：

```bash
chmod 600 "$PROJECT_DIR/deploy/config.json"
```

## 8. 登录与业务验证

1. 在浏览器打开终端输出的 CloudFront Web 地址。
2. 使用 `CYTS_DEFAULT_ADMIN_EMAIL` 注册账号。
3. 在邮箱中获取验证码并完成确认。
4. 使用该账号登录。首次已验证登录会自动初始化为管理员。
5. 在首页上传规则表和航班表。
6. 等待“数据准备中”完成。
7. 在“核对规则”页面确认或调整规则的启用状态、硬/软约束属性和权重。
8. 在“核对资源”页面检查、编辑、删除或新增人员、航班、航班组合、联程和航司数据。
9. 点击“确认并开始分配”，等待 CP-SAT 求解完成。
10. 查看已分配人数、便利度和总费用，下载 `solution.csv` 与 `stats.csv`。
11. 如果结果不可行或不满意，选择“重新调整”，系统会回到规则审核并允许重新求解；满意时选择“完成任务”。

页面第二个上传字段名是 `hb`，但本地文件名不强制叫 `hb.xlsx`。旧说明中的 `aero.xlsx` 可作为航班表上传，只要文件内的 Sheet 与字段结构满足资源提取要求。

## 9. 部署后控制台检查

| AWS 服务 | 核查项 |
| --- | --- |
| CloudFront | Distribution 为 `Deployed`；默认源站为静态 Web S3 Bucket；`/api/*` 指向 API Gateway。 |
| Cognito | User Pool、App Client、管理员用户均存在。 |
| API Gateway | HTTP API 的业务路由使用 Cognito JWT Authorizer。 |
| Lambda | MCP Tools、Solver、Web 三个 Function 均为 Active。 |
| Step Functions | 执行历史可看到规则审核、资源审核和结果决策三个等待节点。 |
| AgentCore | 两个 Harness 与 MCP Gateway/Target 均处于可用状态。 |
| S3 | 业务 Bucket 出现 `sessions/<session-id>/`；Web Bucket 包含静态页面和 `app-config.json`。 |
| DynamoDB | 用户表中包含管理员账户记录。 |
| CloudWatch Logs | 可查询 Web、MCP、Solver、Step Functions 与 AgentCore 的运行日志。 |

## 10. 常见问题

### 10.1 `agentcore-step-cyts/requirements.txt` 不存在

使用：

```bash
cd /opt/travel-flight-optimizer
pip install -r requirements.txt
```

不要创建 `agentcore-step-cyts` 目录。

### 10.2 GitHub HTTPS clone 提示密码认证不支持

GitHub 不支持使用账号密码执行 HTTPS Git 操作。推荐改用 SSH：

```bash
git clone git@github.com:penghui1234/travel-flight-optimizer.git \
  /opt/travel-flight-optimizer
```

SSH Key 必须添加到有该私有仓库读取权限的 GitHub 账号；仓库属于组织时，账号还需拥有组织或仓库的 Read 权限。Deploy Key 的完整生成与添加步骤见 1.3 节。

### 10.3 Docker 不可用

确认：

```bash
sudo systemctl status docker
sudo systemctl enable --now docker
docker version
```

如果当前用户加入 Docker 用户组后仍无权限，请退出 EC2 重新登录，或执行 `newgrp docker` 后再试。

### 10.4 AgentCore 命令不存在或出现权限拒绝

- 升级部署机 AWS CLI v2，确保包含 `bedrock-agentcore-control`。
- 确认 `CYTS_REGION=ap-northeast-1`。
- 确认部署身份有 AgentCore 控制面权限和 `iam:PassRole`。
- 查看报错中具体被拒绝的 Action 与 Resource，再按最小权限原则补充。

### 10.5 模型调用失败

- 检查模型 ID、模型提供方和 API Base URL 是否匹配。
- 直接 Bedrock 模式下，确认东京区域已为账户启用模型访问权限。
- LiteLLM 模式下，确认 API Key 没有过期，并且 API Base URL 可从部署 EC2 访问。
- 不要将 API Key 写入 Git、Lambda 环境变量或 CloudWatch 日志。

### 10.6 CloudFront 页面未更新

部署脚本会对 `/*` 发起缓存失效。若仍显示旧页面，请等待 CloudFront Invalidation 完成后再强制刷新浏览器缓存。

## 11. 后续更新

修改项目源代码后，在相同部署主机重新执行：

```bash
export PROJECT_DIR=/opt/travel-flight-optimizer
cd "$PROJECT_DIR"
source "$PROJECT_DIR/.venv/bin/activate"

python "$PROJECT_DIR/deploy/setup.py"
```

脚本会使用部署指纹判断哪些资源需要更新。只有在确实需要强制重建或重新上传时，才设置：

```bash
export CYTS_FORCE_DEPLOYMENT=1
# 或仅强制重新打包并更新 Lambda
export CYTS_FORCE_LAMBDA_UPDATE=1
```

请勿在不清楚影响范围时使用强制更新参数。部署结束后应取消这些变量，避免下一次部署重复执行不必要的更新：

```bash
unset CYTS_FORCE_DEPLOYMENT
unset CYTS_FORCE_LAMBDA_UPDATE
```

## 12. 测试数据兼容与 Bedrock Runtime 排障记录

本节记录一次使用旧版差旅测试数据、原生 Amazon Bedrock Runtime 和全局推理配置文件进行端到端验证时的处理流程。它适用于出现资源提取失败或 `ConstraintExtractionMissing` 的部署环境。

### 12.1 问题一：旧版航班计划表无法被资源提取器识别

#### 现象

任务在 `ExtractResources` 失败，并报告航班计划表缺少以下标准字段：

```text
航班号、航司、口岸、出发城市、到达城市
```

#### 原因

旧版航班计划表一行包含去程和回程两个航段，使用以下列名：

```text
去程日期、去程航班号、去程出发城市、去程到达城市
回程日期、回程航班号、回程出发城市、回程到达城市
```

当前资源提取器要求一行只表示一个航段，因此不会自动猜测去程、回程字段的业务含义。

#### 处理方式

根据旧数据生成两份标准输入文件：

| 上传项 | 生成文件 | 生成规则 |
| --- | --- | --- |
| 规则表 | `航班分配demo-规则表.xlsx` | 保留人员数据 Sheet；将规则 Sheet 的非空文本按行整理为单列 `规则文本`。 |
| 航班表 | `航班分配demo-航班表.xlsx` | 将每行旧版往返计划展开为一条去程航班和一条回程航班，并保留国内联程表和航司标识表。 |

生成后的航班计划表应至少包含：

```text
航班号、航司、口岸、出发城市、到达城市、日期、起飞时间、抵达时间
```

航班资源文件还必须包含以下可唯一识别的 Sheet：

```text
航司标识表：航空公司代码、航空公司名称、是否廉航
国内联程表：出发城市、到达口岸、交通工具、耗时(h)、价格(元/人)
```

#### 验证

重新上传标准化文件后，如果 S3 会话目录中已生成 `people_llm.json`、`flights_llm.json`、`connections_llm.json` 和 `lcc_llm.json`，说明资源提取阶段已经通过。

### 12.2 问题二：`ConstraintExtractionMissing`

#### 现象

资源提取成功后，工作流在规则提取阶段失败：

```text
ConstraintExtractionMissing: Harness 未生成 constraints_llm.json，禁止进入空规则审核。
```

这个提示是状态机的保护性错误，不是根因。它只说明规则提取 Harness 没有把有效规则写入 S3。

#### 排查顺序

1. 不要重复创建任务。先检查当前任务是否已经生成 Harness 转录文件：

```bash
export SID=<失败任务ID>
export REGION=<部署区域>
export BUCKET=<业务数据Bucket名称>

aws s3 ls "s3://$BUCKET/sessions/$SID/harness_logs/constraints/" \
  --recursive \
  --region "$REGION"
```

2. 读取 MCP Lambda 中 Harness 的真实异常。以下命令只筛选包装层异常，避免输出包含人员数据的完整提示词：

```bash
aws logs tail "/aws/lambda/cyts-mcp-tools" \
  --since 20m \
  --region "$REGION" \
  --format short | grep '\[MCP\] InvokeHarness wrapper failed' | tail -3
```

3. 根据日志中的异常类型处理：

| 日志特征 | 处理方向 |
| --- | --- |
| `AccessDeniedException` | 检查 Harness 执行角色的 Bedrock Runtime 权限。 |
| `CONSTRAINT_SCHEMA_ERROR` | 检查 Harness 写入的 `constraints` JSON 是否符合项目的 16 类约束 Schema。 |
| `ValidationException` | 检查模型 ID、推理配置文件 ID、Harness 参数和模型访问状态。 |
| `ModelTimeoutException` | 检查模型响应时间、Harness 超时和数据规模。 |

### 12.3 问题三：Harness 缺少 Bedrock Runtime 权限

#### 原因

原生 Bedrock Runtime 模式下，真正调用模型的是 `agentcore-harness-execution-role`，不是 MCP Lambda Role。

如果该角色缺少 `bedrock:InvokeModelWithResponseStream`，Harness 在调用 ConverseStream 时会失败，随后状态机只会显示 `ConstraintExtractionMissing`。

#### 最小权限要求

Harness 执行角色需要以下 Action：

```text
bedrock:InvokeModel
bedrock:InvokeModelWithResponseStream
```

对于推理配置文件，还应同时授权：

1. 推理配置文件 ARN。
2. 对应区域的 Foundation Model ARN。
3. 当使用 `global.` 全局推理配置文件时，对应的无区域 Foundation Model ARN。

通用策略模板如下。请将尖括号中的值替换为实际值：

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream"
      ],
      "Resource": [
        "arn:aws:bedrock:<region>:<account-id>:inference-profile/<profile-id>",
        "arn:aws:bedrock:<region>::foundation-model/<model-id>",
        "arn:aws:bedrock:::foundation-model/<model-id>"
      ]
    }
  ]
}
```

第三条资源仅在使用 `global.` 推理配置文件时需要。日志中如果出现无区域 ARN，例如 `arn:aws:bedrock:::foundation-model/<model-id>`，则必须加入该项；区域 ARN 无法覆盖全局模型资源。

IAM 策略更新后需要等待短暂传播。失败的 Step Functions 执行不能恢复，应新建任务并重新上传文件验证。

> 数据驻留说明：`global.` 推理配置文件可能将推理路由到多个商业 AWS 区域。存在严格区域边界时，应选择符合数据驻留要求的区域或地理范围受限推理配置文件。

### 12.4 永久修复要求

当前部署脚本为 MCP Lambda Role 配置了 Bedrock 调用权限，但 Harness 执行角色仅配置 S3、Gateway、Memory 和可观测性权限。使用原生 Bedrock Runtime 部署前，应在 `deploy/setup.py` 的 Harness Role 策略中加入模型调用权限。

修复应遵循以下原则：

- 不使用 `Resource: "*"` 授权模型调用。
- 从部署配置解析实际模型或推理配置文件 ARN。
- 对普通区域模型授权区域 Foundation Model ARN。
- 对 `global.` 推理配置文件额外授权无区域 Foundation Model ARN。
- 同时授予非流式和流式调用 Action，以覆盖 `Converse` 和 `ConverseStream`。

### 12.5 本次端到端验证结果

完成输入文件标准化和 Harness Runtime 权限补齐后，任务成功进入“核对规则”页面，说明以下链路已验证：

```text
上传规则表和航班表
→ 资源提取
→ 规则文本读取
→ AgentCore Harness 调用 Bedrock Runtime
→ MCP write_extraction 写入 constraints_llm.json
→ Step Functions 进入人工规则审核
```

## 13. 资源删除（teardown）

仓库提供 `deploy/teardown.py`，用于删除 `deploy/setup.py` 创建的全部云上资源。脚本与部署脚本读取同一组环境变量（`CYTS_REGION` 必填，`CYTS_PROJECT` 等命名覆盖变量保持一致），默认 **dry-run 只读**；只有显式加 `--yes` 并二次输入项目名确认后才会真正删除。

> 警告：删除会清空 S3 业务数据、DynamoDB 用户表，并强制删除 Secrets Manager 密钥（无恢复期），操作不可恢复。执行前请确认不再需要任何会话数据与用户数据。

### 13.1 第一步：dry-run 查看将删除的资源清单

```bash
export PROJECT_DIR=/opt/travel-flight-optimizer
cd "$PROJECT_DIR"
source "$PROJECT_DIR/.venv/bin/activate"

export CYTS_REGION=ap-northeast-1
export CYTS_PROJECT=cyts

python "$PROJECT_DIR/deploy/teardown.py"
```

dry-run 只做 describe/list/get 只读调用，按类别列出每类资源是否存在，打印「将删除」清单和合计项数，不执行任何删除。请逐项核对清单，确认只包含本项目资源。

### 13.2 第二步：确认后执行真实删除

```bash
python "$PROJECT_DIR/deploy/teardown.py" --yes
```

脚本会再次打印完整清单，然后要求交互输入项目名（`cyts`）二次确认；输入不匹配或中断输入即取消，不执行任何删除。确认后按依赖顺序删除：

```text
1. CloudFront：先禁用 Distribution，等待部署完成（最长 30 分钟），再删除，最后删除 OAC
2. S3：先清空两个 Bucket 的全部对象与版本，再删桶
3. API Gateway：删除 HTTP API
4. AgentCore：Gateway Target -> Gateway -> Memory -> Agent Runtime -> Harness -> Identity Provider
5. Step Functions：删除状态机
6. Lambda：删除三个函数，再删除 Solver Layer 全部版本
7. Cognito：先删除 User Pool Domain，再删除 User Pool
8. DynamoDB：删除用户表
9. IAM：先删除各角色内联策略并分离托管策略，再删除五个角色
10. Secrets Manager：强制删除 LiteLLM API Key 密钥（无恢复期）
11. CloudWatch Logs：删除 Runtime 日志 delivery、Lambda/状态机/Runtime 日志组
```

每步打印结果；资源不存在时自动跳过不报错，结尾给出「已删除 / 已跳过 / 失败」汇总。存在失败项时脚本以非零状态退出，可按错误信息手工处理后重复执行；重复执行是幂等的。

> 注意：AgentCore Runtime 日志组（`/aws/bedrock-agentcore/runtimes/...`）按当前存在的 Runtime 推导；若 Runtime 已删除但日志组残留，请在控制台按该前缀手工清理。

### 13.3 删除后重新部署

teardown 完成后，按第 7 章「执行部署」重新运行部署脚本即可重建全部资源：

```bash
python "$PROJECT_DIR/deploy/setup.py"
```

注意以下两点：

- Secrets Manager 密钥是被强制删除的。LiteLLM 模式下需在重新部署前重新设置 `CYTS_LITELLM_API_KEY` 与 `CYTS_VALIDATOR_API_KEY`（见第 5.1 节）。
- 本地 `deploy/config.json` 仍保留旧的资源 ARN 与部署指纹。全新部署建议先删除该文件，避免旧指纹影响判断：

```bash
rm -f "$PROJECT_DIR/deploy/config.json"
```
