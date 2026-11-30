# 规则引擎可扩展性设计包(v3 定稿)

本期范围:**只出设计与原型,不改代码**。本目录收纳 2026-11-30 的全部交付物。

## 设计文档(docs/design)

| 文件 | 内容 |
| --- | --- |
| `constraint-extensibility-design-v3.md` | **定稿**:三种动态(参数变/条数变/种类变)、页面设计、程序设计(注册表/实例存储/合并点/校验门)、模板与 16 类对照、治理、分阶段路线图 |
| `constraint-extensibility-design-v2.md` | 历史版本:注册表方案 A、模板库 + 页面配置层、多领域(domain pack)架构 |
| `constraint-extensibility-design.md` | 历史版本 v1:耦合点清单与方案 A/B 推演 |
| `business-function-plan.md` | 业务功能重规划:按角色的功能全景、P0×7 / P1×5 / P2×3 优先级、三阶段实施建议 |

## 调研(docs/research)

| 文件 | 内容 |
| --- | --- |
| `similar-systems-research.md` | 市面类似系统调研(Jeppesen/Timefold/Deputy 等),规则自助分层结论与稀缺性确认 |
| `prototype-v3-consistency.md` | v3 × 原型一致性核对清单(6 处不一致及修正) |
| `milestone-research.md` | 目标现状摸底与候选里程碑(早期) |

## 原型(prototype)

- `app-prototype.html` — **主原型**:完整应用(登录/工作台/任务五步流程/规则管理/模板管理/档案管理/审核中心/用户管理),航班 + 酒店双领域,双击浏览器打开即可,纯前端无依赖
- `rule-config-prototype.html` — 早期规则配置单页原型(已被主原型包含)

## 求解器样例(examples/solver-demo)

- `demo_solver.py` — 用项目 pipeline(compiler + solver)的完整样例:可行 / 不可行(最小冲突集诊断)两个场景,可用仓库 `.venv` 直接运行
- `pure_solver_demo.py` — 零项目依赖的纯净版(只用 OR-Tools),与项目版结果互相印证
