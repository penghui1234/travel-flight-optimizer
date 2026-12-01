# pipeline 核心测试基线

本目录是 travel-flight-optimizer 的 pipeline 核心测试套件,作为后续注册表改造的安全网。
全部测试断言真实业务语义(可分配性、舱位、费用、惩罚分、阻断原因),不接受空转测试。

## 运行方法

```powershell
# 仓库根目录,使用自带 .venv(含 ortools/pandas/pytest)
.venv\Scripts\python.exe -m pytest
```

`pytest.ini` 已配置 `testpaths = tests`,在仓库根目录直接执行即可。
当前基线:213 个测试,全部通过(约 2 秒,小样本 CP-SAT 模型求解为毫秒级)。

## 目录结构

- `conftest.py` — 把仓库根目录加入 `sys.path`(pipeline / lambda 包的导入前提)
- `factories.py` — 小型样例工厂:人员/航班/航班对/联程/约束 IR 的构造器,
  以及 `demo_resources()`/`demo_constraints()` 标准样例(与 `solver-demo/demo_solver.py` 同构)
- `test_constraint_schema.py` — 16 类约束参数校验
- `test_constraints.py` — ConstraintIR 与 load/save
- `test_resource_schema.py` — resources.json 文档校验
- `test_resources.py` — 舱位映射、单元聚合、活跃人员过滤
- `test_compiler.py` — 编译器:变量结构、候选阻断与原因记录、各处理器模型语义
- `test_solver.py` — 两阶段求解端到端(小样本)
- `test_csv_writer.py` — 分配/统计/不可行三种 CSV 输出
- `test_mcp_tools.py` — lambda/mcp_tools 纯逻辑(boto3 在导入时用 stub 隔离)

## 覆盖范围

### pipeline/constraint_schema.py(16 类约束参数校验)
- 全部 16 类约束的归一化默认值(空 params 补全为显式契约,并有防漏测覆盖断言)
- 37 组边界/类型拒绝:未知字段、错误类型、越界取值、布尔非数字、舱位/方向/时间格式
- hard/soft kind 与 description 措辞一致性:主句判定、软硬混排、"如必须…"条件分句
- 文档级校验:必填字段、kind 取值、version 缺省、validation.coverage
  (引用不存在的规则、covered 必须有 constraint_ids、status 取值)

### pipeline/resource_schema.py
- 航班必填字段、总机位/团队票价三键齐全、时间格式(含 HH:MM+N 跨日)、
  方向/廉航/非负数值、批次整数、ID 唯一性与空值字符串拒绝
- 航班对引用完整性、顶层 outbound/return 旧写法兼容
- 活跃人员(出席+公司安排)必填字段与舱位取值;非活跃人员跳过校验
- 存在活跃人员时必须有航班对

### pipeline/resources.py
- 舱位映射:可降舱不可升舱(头等舱→F/C/Y,商务舱→C/Y,经济舱→Y),中英文别名,自定义 mapping
- build_units 按户籍号聚合:舱位需求统计、城市/身份集合、无户籍号回退人员 ID
- filter_active_persons 只留 出席+公司安排
- save_resources → load_resources 完整 schema 链路往返

### pipeline/constraints.py
- ConstraintIR 枚举/params 归一化、soft 权重从 params 回填(hard 不回填)
- load_constraints:旧 schema 字段拒绝、enabled=False 跳过、全禁用拒绝、空描述拒绝
- save/load 往返一致

### pipeline/compiler.py(编译器)
- 变量结构:每单元恰选一个航班对;舱位变量只允许降舱(经济舱没有 C/F 变量)
- 候选阻断与原因记录(`_block_candidate` 的规则级解释):
  cabin_eligibility(舱位无机位)、connection_required(无国内联程)、
  forbidden_for_subset(廉航有替代)、avoid_backtracking(倒飞)、y_only_port_fallback(禁止拆分)
- capacity 对总机位=0 的舱位不加约束(用 1 元 F 票价探针验证),阻断由 cabin_eligibility 完成
- cabin_min 把低于下限的舱位变量固定为 0;capacity_ratio 向下取整;
  pool_capacity_with_tolerance 池化与容忍度;same_group_same_field 同城同口岸

### pipeline/solver.py(两阶段求解端到端,小样本)
- 全员分配(4 名活跃人员全部分配,不出席者排除)、同户籍号同航班对
- 两阶段词序:阶段一便利优先(无人选更便宜但晚到的航班),阶段二成本最小化(精确到元)
- 软偏好:时间窗/口岸匹配/最近口岸的满足(0 罚)与违反(按单元计罚)
- VIP 语义:无 cabin_min 时头等舱 VIP 被分到经济舱是正确结果;有 cabin_min 时保下限
- 不可行诊断:最小冲突集恰为 {R4},撤掉 R4 恢复可行,只留 R4 仍不可行(定义性检查)
- 候选全阻断报告:按单元记录的阻断明细与规则统计
- solve_from_session 会话文件往返

### pipeline/csv_writer.py
- 分配 CSV:行数、费用公式(去程价+税+回程价+税)、排序、UTF-8 BOM
- 规则依据三列:matched(判定通过)/failed(判定未通过)/unknown(无法判定);
  规则来源未经核对时全部列入 unknown
- 统计 CSV:每航班每舱位 已分配/剩余/缺口(缺口不为负)
- 不可行 CSV:每名活跃人员一行、必坐舱位闭式解析、最小冲突集摘要、
  候选阻断明细优先于总摘要

### lambda/mcp_tools.py(纯逻辑,boto3 导入期 stub 隔离)
- 工具清单(4 个工具均带 JSON Schema)、handler 路由(tools/list、未知工具、未知事件格式)
- 日志安全:凭据脱敏、长度截断、事件摘要不泄露完整工具数据
- Excel 结构预检的纯逻辑部分:表头清洗、sheet 唯一/缺失/歧义解析、映射提示词
- 约束文档封装:职级分类→职级 映射、validated 校验、可操作的写回错误反馈

## 未覆盖部分及原因

- **Excel 提取**(`_extract_all_resources`、`_inspect_workbook`、`_discover_sheet_mapping` 的
  pandas 读取路径):需要真实 xlsx 工作簿与 S3 下载,属于 Lambda 集成层,由集成测试承担;
  其纯逻辑部分(sheet 解析、表头清洗)已在 test_mcp_tools.py 覆盖。
- **Harness 流式调用**(`_invoke_harness_stream`):依赖 bedrock-agentcore 流式响应,
  无法在单元测试中真实验证。
- **S3 读写分支**(`_read_excel_preview`、`_read_extraction`、`_write_extraction` 的 put/get、
  `_persist_sheet_mapping`、`_load_sheet_mapping`、`_write_failure`):需要对象存储,
  属于集成测试范围;`_write_extraction` 前的校验逻辑已覆盖。
- **lambda/solver_handler.py**:Step Functions 入口,依赖 Lambda 运行环境。
- **web/、deploy/、stepfunctions/**:前端与部署运维,不在 pipeline 核心范围。
- **编译器个别分支**:prefer_match 的"同属地城市尽量同航班"分支、nearest_port 的
  耗时/综合指标分支未单独断言(主分支已覆盖);same_group_same_assignment 与
  must_attend 是结构层实现(无模型约束),经单元聚合/过滤与端到端测试间接覆盖。

## 维护约定

- 新增约束类型时,必须在 `test_constraint_schema.py` 的 `_VALID_DEFAULTS` 中补充样例
  (有覆盖断言,漏加会直接变红),并补充边界拒绝用例。
- 修改编译器处理器行为时,优先在 test_compiler.py 加模型级断言(直接对编译产物求解),
  需要两阶段语义时再加到 test_solver.py。
- 样例统一从 `factories.py` 构造,不要在测试里散落手写资源字典(schema 相关测试除外)。
