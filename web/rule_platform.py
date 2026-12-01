# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""规则平台页面(阶段 1b):规则管理/模板管理/档案管理/新增规则向导/审核中心。

设计依据:constraint-extensibility-design-v3.md §3.4–§3.8、§4.2–§4.3,
交互以 app-prototype.html 定稿为准。数据全部走 pipeline/rule_store.py
的 RuleStore 接口;存储根目录由环境变量 ``RULE_STORE_DIR`` 注入,
缺省为仓库根下 ``rules/``(与本地 sessions/ 目录同级),web 层不写死绝对路径。

试算(§3.8):调用真实求解器在小样本资源上预跑「基线规则 + 候选规则」,
返回可行性结论;试算结果不落库(rule_store 无试算字段,update_rule 仅在
字段变更时留痕)。
"""

from __future__ import annotations

import io
import json
import os
import shutil
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from flask import (
    Blueprint, flash, g, jsonify, redirect, render_template, request, send_file,
    url_for,
)

from pipeline.constraint_schema import ConstraintParamError, normalize_constraint_params
from pipeline.constraints import ConstraintIR
from pipeline.domains import get_active_pack
from pipeline.resources import Resource, ResourceSet
from pipeline.rule_store import (
    RULE_SOURCES,
    JsonFileRuleStore,
    ProfileNotFoundError,
    RuleNotFoundError,
    RuleStoreError,
    S3JsonRuleStore,
    detect_conflicts,
)
# 规则库导入的全有或全无预检需要与 create_rule 相同的字段契约(同项目内复用)。
from pipeline.rule_store import _validate_rule_payload
from pipeline.rule_templates import (
    RULE_TEMPLATES,
    SlotValidationError,
    TemplateNotFoundError,
    TemplateVersionError,
    get_template,
    render_constraint,
)

rule_platform_bp = Blueprint("rule_platform", __name__)

# 适用人群下拉选项(原型按领域切换):事实源在领域包 populations,
# 按部署默认领域在导入期绑定(本期仅航班域)。
POPULATIONS = get_active_pack().populations

# 模板失效等冻结层渲染错误:任务审核页以此集合捕获并横幅提示,绝不静默丢弃。
FREEZE_ERRORS = (
    TemplateNotFoundError,
    TemplateVersionError,
    SlotValidationError,
    ConstraintParamError,
    RuleStoreError,
)

# 页面表单路由的错误集合:在渲染错误之上加「规则/档案不存在」。
STORE_ERRORS = FREEZE_ERRORS + (RuleNotFoundError, ProfileNotFoundError)


def _parse_int(raw: str, *, field: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise RuleStoreError(f"{field}必须是整数:{raw!r}") from None


# ─── 存储注入 ────────────────────────────────────────────────────────────────

_STORE_CACHE: JsonFileRuleStore | None = None


def _default_store_dir() -> str:
    # 仓库根 = web/ 的上一级;rules/ 与本地 sessions/ 同级。
    return str(Path(__file__).resolve().parent.parent / "rules")


def get_rule_store() -> JsonFileRuleStore:
    """取规则存储(惰性单例)。

    优先 RULE_STORE_DIR 本地目录(开发与测试);否则在注入了
    RULE_STORE_BUCKET 或 BUCKET 的环境(Web Lambda)使用 S3 存储——
    Lambda 本地文件系统只读且实例间不共享,文件版不可用;
    最后回退到仓库根 rules/ 目录。
    """
    global _STORE_CACHE
    if _STORE_CACHE is None:
        if os.environ.get("RULE_STORE_DIR"):
            _STORE_CACHE = JsonFileRuleStore(os.environ["RULE_STORE_DIR"])
        else:
            bucket = os.environ.get("RULE_STORE_BUCKET") or os.environ.get("BUCKET")
            if bucket:
                _STORE_CACHE = S3JsonRuleStore(
                    bucket, os.environ.get("RULE_STORE_PREFIX", "rules/")
                )
            else:
                _STORE_CACHE = JsonFileRuleStore(_default_store_dir())
    return _STORE_CACHE


def reset_rule_store_cache() -> None:
    """测试用:清空单例缓存,使下一个 get_rule_store 按当前环境变量重建。"""
    global _STORE_CACHE
    _STORE_CACHE = None


def _current_user() -> str:
    user = g.get("current_user") if hasattr(g, "get") else None
    return (user or {}).get("email", "") if isinstance(user, dict) else ""


def _handle_store_errors(view):
    """存储/模板错误统一转 flash + 重定向回 GET 页面。"""

    @wraps(view)
    def wrapper(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except STORE_ERRORS as exc:
            flash(f"操作被拒绝:{exc}", "error")
            return redirect(request.referrer or url_for("rule_platform.rules_page"))

    return wrapper


# ─── 规则描述生成(向导预览/提交共用,服务端为唯一来源) ─────────────────────────

def describe_slots(template_id: str, v: dict[str, Any]) -> str:
    """按模板 + 归一化槽位值拼自然语言规则描述(原型 t.describe 的服务端版)。"""
    if template_id == "threshold":
        cabin = "各舱位" if v.get("by_cabin", True) else "整体"
        return f"每个航班{cabin}分配不超过机位的 {v['max_ratio']:.0%}"
    if template_id == "time_window":
        return f"{v['direction']}尽量在 {v['window_start']}–{v['window_end']} {v.get('field', '抵达')}"
    if template_id == "group_consistency":
        mode = v["mode"]
        if mode == "same_group_same_assignment":
            return f"同一{v.get('group_by') or '户籍号'}的人必须同一{v.get('target') or '航班对'}"
        if mode == "same_group_same_field":
            return f"同一{v.get('group_by') or '属地城市'}的人必须一致:{v.get('target_field') or 'flight_pair.口岸'}"
        return f"{v.get('prefer') or '同属地城市尽量同航班'}(偏好,权重 {v.get('weight', 100)})"
    if template_id == "filter_exclusion":
        value = "是" if v.get("resource_value", True) else "否"
        text = f"排除「{v.get('resource_field', '是否廉航')}={value}」的资源"
        cities = "、".join(v.get("exception_cities") or [])
        if cities:
            text += f",例外城市:{cities}"
        if v.get("only_if_alternative", True):
            text += "(仅当有替代时)"
        return text
    if template_id == "quota":
        if v["mode"] == "capacity":
            return f"每个航班{'各舱位' if v.get('by_cabin', True) else '整体'}机位硬上限"
        return f"资源池总量容差 ±{v.get('tolerance', 10)} 人"
    if template_id == "eligibility_mapping":
        if v["mode"] == "cabin_eligibility":
            pairs = ";".join(
                f"{key}->{'/'.join(vals)}" for key, vals in (v.get("mapping") or {}).items()
            )
            return f"按可乘坐舱位映射分配:{pairs}"
        levels = "/".join(v.get("levels") or []) or "指定人群"
        return f"{levels} 最低乘坐 {v.get('min_cabin', 'C')} 舱"
    if template_id == "linked_follower":
        return (
            f"{v.get('follower_field', '身份')}={v.get('follower_value', '员工')} 跟随 "
            f"{v.get('leader_field', '身份')}={v.get('leader_value', 'ABO')} 同一分配"
        )
    return template_id


# ─── 规则管理 ────────────────────────────────────────────────────────────────

@rule_platform_bp.route("/rules")
def rules_page():
    store = get_rule_store()
    rules = store.list_rules()
    stats = {
        "total": len(rules),
        "builtin": sum(1 for r in rules if r["source"] == "默认规则"),
        "custom": sum(1 for r in rules if r["source"] == "页面新建"),
        "active": sum(1 for r in rules if r["status"] == "active"),
        "pending": sum(1 for r in rules if r["status"] == "pending"),
    }
    return render_template(
        "rules.html", rules=rules, stats=stats, templates=RULE_TEMPLATES,
        active_page="rules",
    )


@rule_platform_bp.route("/rules/<rid>/edit", methods=["POST"])
@_handle_store_errors
def rule_edit(rid):
    store = get_rule_store()
    record = store.get_rule(rid)
    changes: dict[str, Any] = {}
    desc = (request.form.get("desc") or "").strip()
    if desc and desc != record.get("desc"):
        changes["desc"] = desc
    population = (request.form.get("population") or "").strip()
    if population and population != record.get("population"):
        changes["population"] = population
    if record["kind"] == "soft":
        raw_weight = (request.form.get("weight") or "").strip()
        if raw_weight:
            changes["weight"] = _parse_int(raw_weight, field="软约束权重")
    if changes:
        store.update_rule(rid, changes, user=_current_user())
        flash("规则已更新,改动记入版本历史", "success")
    else:
        flash("没有需要保存的改动", "info")
    return redirect(url_for("rule_platform.rules_page"))


@rule_platform_bp.route("/rules/<rid>/delete", methods=["POST"])
@_handle_store_errors
def rule_delete(rid):
    get_rule_store().delete_rule(rid, user=_current_user())
    flash("规则已删除,相关档案快照已同步移除", "success")
    return redirect(url_for("rule_platform.rules_page"))


# ─── 规则库导入/导出(JSON 全量,全有或全无) ────────────────────────────────────

# 导入允许携带的字段;id/history/时间戳由存储层重新生成,来源非法时回退「页面新建」。
_IMPORT_FIELDS = (
    "template_id", "template_version", "slot_values", "kind", "weight",
    "label", "desc", "population", "source", "status",
)


@rule_platform_bp.route("/rules/export")
def rules_export():
    """导出全量规则为 JSON(无损往返:slot_values 含嵌套结构,不用 xlsx)。"""
    store = get_rule_store()
    payload = {
        "version": 1,
        "domain": store.domain,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rules": [
            {key: record.get(key) for key in _IMPORT_FIELDS}
            for record in store.list_rules()
        ],
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    filename = "rules-export-" + datetime.now(timezone.utc).strftime("%Y%m%d") + ".json"
    return send_file(
        io.BytesIO(body), download_name=filename, as_attachment=True,
        mimetype="application/json",
    )


def _validate_import_item(item: Any, index: int) -> dict[str, Any]:
    """校验并归一化一条导入规则(模板/槽位门/渲染终裁);非法抛 RuleStoreError。"""
    if not isinstance(item, dict):
        raise RuleStoreError("条目必须是对象")
    data = {key: item[key] for key in _IMPORT_FIELDS if key in item}
    if not data.get("label"):
        data["label"] = (data.get("desc") or "")[:30] or f"导入规则 {index + 1}"
    if data.get("source") not in RULE_SOURCES:
        data["source"] = "页面新建"
    data["status"] = "pending"  # 导入一律进待审核,治理路径统一
    _validate_rule_payload(data)
    template = get_template(data["template_id"], version=data.get("template_version"))
    data["slot_values"] = template.validate_slots(data.get("slot_values") or {})
    # 终裁:与页面新建/LLM 提取同一道门,确保参数可求解。
    render_constraint(
        data["template_id"], data["slot_values"],
        rule_id="import-check", kind=data["kind"], weight=data.get("weight", 0),
        description=data["label"], source=data["source"],
        template_version=data.get("template_version"),
    )
    return data


@rule_platform_bp.route("/rules/import", methods=["POST"])
@_handle_store_errors
def rules_import():
    """导入 JSON 规则库:全有或全无(任一条目非法则整体拒绝),进待审核。"""
    file = request.files.get("file")
    if not file or not file.filename:
        flash("请选择要导入的 JSON 文件", "error")
        return redirect(url_for("rule_platform.rules_page"))
    try:
        payload = json.loads(file.read().decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        flash(f"导入失败：文件不是合法 JSON：{exc}", "error")
        return redirect(url_for("rule_platform.rules_page"))
    items = payload.get("rules") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        flash("导入失败：文件中没有 rules 数组", "error")
        return redirect(url_for("rule_platform.rules_page"))

    normalized: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(items):
        try:
            normalized.append(_validate_import_item(item, index))
        except STORE_ERRORS as exc:
            label = (item.get("label") or item.get("desc") or "")[:20] if isinstance(item, dict) else ""
            errors.append(f"rules[{index}]{('「' + label + '」') if label else ''}:{exc}")
    if errors:
        flash("导入失败，未写入任何规则：" + "；".join(errors[:5])
              + (f" 等 {len(errors)} 处" if len(errors) > 5 else ""), "error")
        return redirect(url_for("rule_platform.rules_page"))

    store = get_rule_store()
    user = _current_user()
    for data in normalized:
        store.create_rule(data, created_by=user)
    flash(f"已导入 {len(normalized)} 条规则（状态：待审核），请在「审核中心」处理", "success")
    return redirect(url_for("rule_platform.review_center_page"))


# ─── 档案管理 ────────────────────────────────────────────────────────────────

def _profile_snapshot_rows(store, profile_name: str) -> list[dict[str, Any]]:
    """全量快照行:全部已生效规则 × 档案 overrides(缺省 = 启用 + 规则库权重)。"""
    profile = store.get_profile(profile_name)
    rows = []
    for record in store.list_rules(status="active"):
        override = profile["overrides"].get(record["rule_id"], {})
        rows.append({
            "rule": record,
            "enabled": override.get("enabled", True),
            "weight": override.get("weight"),  # None = 跟随规则库
        })
    return rows


@rule_platform_bp.route("/profiles")
def profiles_page():
    store = get_rule_store()
    profiles = store.list_profiles()
    selected = request.args.get("name") or (profiles[0]["name"] if profiles else "")
    rows = _profile_snapshot_rows(store, selected) if selected else []
    return render_template(
        "profiles.html", profiles=profiles, selected=selected, rows=rows,
        active_page="profiles",
    )


@rule_platform_bp.route("/profiles/create", methods=["POST"])
@_handle_store_errors
def profile_create():
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("档案名称不能为空", "error")
        return redirect(url_for("rule_platform.profiles_page"))
    get_rule_store().create_profile(name)
    flash(f"已保存档案「{name}」:按缺省语义快照全部已生效规则(启用 + 规则库权重)", "success")
    return redirect(url_for("rule_platform.profiles_page", name=name))


@rule_platform_bp.route("/profiles/<name>/rename", methods=["POST"])
@_handle_store_errors
def profile_rename(name):
    store = get_rule_store()
    new_name = (request.form.get("name") or "").strip()
    if not new_name or new_name == name:
        return redirect(url_for("rule_platform.profiles_page", name=name))
    # rule_store 无 rename 接口:读取 → 新建 → 复制 overrides → 删除旧档案。
    old = store.get_profile(name)
    store.create_profile(new_name, builtin=old.get("builtin", False))
    for rid, override in old["overrides"].items():
        store.set_profile_override(new_name, rid, dict(override), user=_current_user())
    store.delete_profile(name)
    flash(f"档案已重命名为「{new_name}」", "success")
    return redirect(url_for("rule_platform.profiles_page", name=new_name))


@rule_platform_bp.route("/profiles/<name>/delete", methods=["POST"])
@_handle_store_errors
def profile_delete(name):
    store = get_rule_store()
    if len(store.list_profiles()) <= 1:
        flash("至少保留一个档案", "error")
        return redirect(url_for("rule_platform.profiles_page", name=name))
    store.delete_profile(name)
    flash(f"档案「{name}」已删除(只移除快照,不影响规则库)", "success")
    return redirect(url_for("rule_platform.profiles_page"))


@rule_platform_bp.route("/profiles/<name>/overrides", methods=["POST"])
@_handle_store_errors
def profile_overrides_save(name):
    store = get_rule_store()
    store.get_profile(name)  # 档案必须存在
    for record in store.list_rules(status="active"):
        rid = record["rule_id"]
        enabled = request.form.get(f"enabled_{rid}") == "1"
        weight = None
        if record["kind"] == "soft":
            raw = (request.form.get(f"weight_{rid}") or "").strip()
            weight = _parse_int(raw, field=f"权重({rid})") if raw else None
        store.set_profile_override(
            name, rid, {"enabled": enabled, "weight": weight}, user=_current_user(),
        )
    flash(f"档案「{name}」快照已保存", "success")
    return redirect(url_for("rule_platform.profiles_page", name=name))


# ─── 新增规则向导 ────────────────────────────────────────────────────────────

def _templates_payload() -> list[dict[str, Any]]:
    """模板元数据(槽位契约)序列化给向导动态表单。"""
    payload = []
    for t in RULE_TEMPLATES.values():
        payload.append({
            "template_id": t.template_id,
            "name": t.name,
            "version": t.version,
            "shape": t.shape,
            "description": t.description,
            "slots": [
                {
                    "key": s.key,
                    "slot_type": s.slot_type,
                    "label": s.label,
                    "default": s.default,
                    "required": s.required,
                    "choices": list(s.choices) if s.choices else None,
                    "minimum": s.minimum,
                    "maximum": s.maximum,
                }
                for s in t.slots
            ],
        })
    return payload


@rule_platform_bp.route("/rules/wizard")
def wizard_page():
    return render_template(
        "wizard.html", templates=_templates_payload(), populations=POPULATIONS,
        active_page="rules",
    )


def _validate_submission() -> tuple[Any, dict[str, Any]]:
    """向导提交/预览共用:取模板 + 归一化槽位(两道门都过一遍)。"""
    template_id = (request.form.get("template_id")
                   or (request.get_json(silent=True) or {}).get("template_id") or "")
    template = get_template(template_id)  # TemplateNotFoundError
    if request.is_json:
        slot_values = (request.get_json(silent=True) or {}).get("slot_values") or {}
    else:
        try:
            slot_values = json.loads(request.form.get("slot_values") or "{}")
        except json.JSONDecodeError as exc:
            raise RuleStoreError(f"slot_values 不是合法 JSON:{exc}") from None
    normalized = template.validate_slots(slot_values)  # 第一道门
    # 第二道门:渲染产物过终裁,确保参数可求解。
    render_constraint(
        template_id, normalized, rule_id="preview", kind="soft", weight=1,
        description="预览", source="页面新建", template_version=template.version,
    )
    return template, normalized


@rule_platform_bp.route("/rules/wizard/preview", methods=["POST"])
def wizard_preview():
    try:
        template, normalized = _validate_submission()
    except FREEZE_ERRORS as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"sentence": describe_slots(template.template_id, normalized)})


@rule_platform_bp.route("/rules/wizard/submit", methods=["POST"])
@_handle_store_errors
def wizard_submit():
    template, normalized = _validate_submission()
    kind = request.form.get("kind", "hard")
    if kind not in ("hard", "soft"):
        kind = "hard"
    raw_weight = (request.form.get("weight") or "").strip()
    weight = _parse_int(raw_weight, field="权重") if raw_weight else (50 if kind == "soft" else 0)
    population = (request.form.get("population") or "全员").strip() or "全员"
    sentence = describe_slots(template.template_id, normalized)
    record = get_rule_store().create_rule(
        {
            "template_id": template.template_id,
            "template_version": template.version,
            "slot_values": normalized,
            "kind": kind,
            "weight": weight,
            "label": sentence[:30],
            "desc": sentence,
            "population": population,
            "source": "页面新建",
            "status": "pending",
        },
        created_by=_current_user(),
    )
    flash(f"已提交审核({record['rule_id']}),请在「审核中心」处理", "success")
    return redirect(url_for("rule_platform.review_center_page"))


# ─── 审核中心 ────────────────────────────────────────────────────────────────

def _trial_resources() -> ResourceSet:
    """试算小样本:5 名乘客(4 活跃 + 1 不出席)、4 航班、2 航班对。

    与 tests/factories.demo_resources 同构(web 层不依赖 tests 目录)。
    """

    def person(pid, cabin, household, identity, level, attend="出席"):
        return Resource(pid, {
            "姓名": pid, "身份": identity, "职级": level, "出席意向": attend,
            "国际交通": "公司安排", "可乘坐舱位": cabin, "户籍号": household,
            "属地城市": "北京", "城市群": "京津冀", "批次": 1,
        })

    def flight(fid, direction, seats, prices, arrive):
        return Resource(fid, {
            "航司": "CA", "口岸": "深圳(PEK)", "方向": direction, "批次": 1,
            "是否廉航": False, "起飞": "08:30", "抵达": arrive,
            "总机位": {"F": 0, "C": 0, "Y": 0, **seats},
            "团队票价": {"F": 0, "C": 0, "Y": 0, **prices}, "税费": 90,
        })

    persons = [
        person("P001", "头等舱", "HJ-001", "ABO", "VIP1"),
        person("P002", "商务舱", "HJ-001", "ABO", "VIP2"),
        person("P003", "经济舱", "HJ-002", "员工", "VIP4"),
        person("P004", "经济舱", "HJ-002", "员工", "VIP5"),
        person("P005", "商务舱", "HJ-003", "ABO", "VIP2", attend="不出席"),
    ]
    flights = [
        flight("CA1234", "去程", {"F": 2, "C": 4, "Y": 8}, {"F": 5200, "C": 3100, "Y": 1200}, "11:45"),
        flight("CA4321", "回程", {"F": 2, "C": 4, "Y": 8}, {"F": 5200, "C": 3100, "Y": 1200}, "16:20"),
        flight("MU5678", "去程", {"C": 2, "Y": 8}, {"C": 2600, "Y": 950}, "21:40"),
        flight("MU8765", "回程", {"C": 2, "Y": 8}, {"C": 2600, "Y": 950}, "16:50"),
    ]
    pairs = [
        Resource("PAIR-CA", {"outbound": "CA1234", "return": "CA4321"}),
        Resource("PAIR-MU", {"outbound": "MU5678", "return": "MU8765"}),
    ]
    return ResourceSet(persons=persons, flights=flights, flight_pairs=pairs)


def _trial_baseline() -> list[ConstraintIR]:
    """试算基线规则(与 demo 样例同构;描述措辞与 kind 保持一致)。"""
    return [
        ConstraintIR(id="BASE1", kind="hard", type="must_attend",
                     params={}, description="仅出席且公司安排的人必须进入分配", source="试算基线"),
        ConstraintIR(id="BASE2", kind="hard", type="same_group_same_assignment",
                     params={}, description="同一户籍号成员必须同一航班对", source="试算基线"),
        ConstraintIR(id="BASE3", kind="hard", type="cabin_eligibility",
                     params={}, description="必须按可乘坐舱位分配,不可升舱", source="试算基线"),
        ConstraintIR(id="BASE4", kind="hard", type="capacity_ratio",
                     params={"max_ratio": 0.8}, description="各舱分配不得超过机位的 80%",
                     source="试算基线"),
    ]


@rule_platform_bp.route("/review")
def review_center_page():
    """审核中心(单审):待审核单队列,通过即生效。存量 recheck 规则自然回落本队列。"""
    store = get_rule_store()
    pending = store.list_rules(status="pending")
    return render_template(
        "review_center.html", pending=pending,
        templates=RULE_TEMPLATES, active_page="review",
    )


@rule_platform_bp.route("/review/<rid>/trial", methods=["POST"])
def review_trial(rid):
    """试算:真实求解器 + 小样本资源,预跑「基线规则 + 候选规则」。"""
    try:
        from pipeline.solver import InfeasibilityReport, Solution, solve  # 惰性加载 ortools
    except ImportError:
        # shortcut: Web Lambda 打包不含 ortools(体积原因),试算返回明确 503;
        # 若需线上试算,给 cyts-web 附加 solver 依赖层后移除本分支。
        return jsonify({"error": "试算需要求解器运行环境,当前部署未启用,请在本地环境试算"}), 503

    store = get_rule_store()
    try:
        record = store.get_rule(rid)
    except RuleNotFoundError:
        return jsonify({"error": f"规则不存在:{rid}"}), 404
    try:
        rendered = render_constraint(
            record["template_id"], record["slot_values"],
            rule_id=record["rule_id"], kind=record["kind"], weight=record["weight"],
            description=record.get("desc") or record["label"],
            source=record["source"], template_version=record.get("template_version"),
        )
    except FREEZE_ERRORS as exc:
        return jsonify({"error": f"候选规则渲染失败:{exc}"}), 400
    candidate = ConstraintIR(
        id=rendered["rule_id"], kind=rendered["kind"], type=rendered["type"],
        params=rendered["params"], description=rendered["description"],
        source=rendered["source"], weight=rendered["weight"],
    )
    result = solve(_trial_baseline() + [candidate], _trial_resources(), time_limit_sec=5.0)
    if isinstance(result, Solution):
        return jsonify({
            "feasible": True, "status": result.status, "sample": 4,
            "assigned": len(result.assignments),
            "convenience": result.convenience_score, "cost": result.cost_score,
        })
    assert isinstance(result, InfeasibilityReport)
    return jsonify({
        "feasible": False, "sample": 4,
        "violated": result.violated_constraints,
        "reasons": result.reasons[:3],
    })


@rule_platform_bp.route("/review/<rid>/approve", methods=["POST"])
@_handle_store_errors
def review_approve(rid):
    """单审通过:直接生效并进入常驻规则库,选用档案的任务自动继承。"""
    get_rule_store().update_rule(
        rid, {"status": "active", "recheck": "done"}, user=_current_user(),
    )
    flash("已通过：规则已生效并进入常驻规则库", "success")
    return redirect(url_for("rule_platform.review_center_page"))


@rule_platform_bp.route("/review/<rid>/reject", methods=["POST"])
@_handle_store_errors
def review_reject(rid):
    get_rule_store().delete_rule(rid, user=_current_user())
    flash("已退回修改,提交人调整后可重新提交", "info")
    return redirect(url_for("rule_platform.review_center_page"))


# ─── 任务审核页合并支持(供 web/app.py 使用) ───────────────────────────────────

def _canon(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def safe_detect_conflicts(
    frozen_rules: list[dict[str, Any]], extracted_rules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """detect_conflicts 的健壮包装:无 type 或参数过不了终裁的提取规则跳过。"""
    safe_extracted = []
    for rule in extracted_rules:
        if not rule.get("type"):
            continue
        try:
            normalize_constraint_params(rule["type"], rule.get("params", {}))
        except (ConstraintParamError, ValueError):
            continue
        safe_extracted.append(rule)
    if not frozen_rules or not safe_extracted:
        return []
    try:
        return detect_conflicts(frozen_rules, safe_extracted)
    except (ConstraintParamError, KeyError, ValueError):
        return []


def frozen_entries_for_merge(frozen_rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """冻结层 → 任务审核页表格行(与提取层同形状,enabled=True)。"""
    return [
        {
            "id": f["rule_id"], "type": f["type"], "description": f["description"],
            "kind": f["kind"], "weight": f["weight"], "source": f["source"],
            "params": f.get("params", {}), "enabled": True,
        }
        for f in frozen_rules
    ]


def adjudicated_deletions(
    form, conflicts: list[dict[str, Any]], extracted_count: int, merged: list[dict[str, Any]]
) -> set[int]:
    """把冲突裁决表单选择(conflict_{i}=frozen|extracted)换算为合并表的删除下标。

    choice=frozen:采用档案版本 → 删提取层行;choice=extracted:采用规则表版本 → 删冻结层行。
    未选择时两层都保留(页面默认选中「采用档案版本」)。
    """
    deleted: set[int] = set()
    for ci, conflict in enumerate(conflicts):
        choice = form.get(f"conflict_{ci}")
        if choice not in ("frozen", "extracted"):
            continue
        extracted_idx = None
        wanted = _canon(conflict["extracted"].get("params", {}))
        for i in range(extracted_count):
            candidate = merged[i]
            if candidate.get("type") != conflict["type"]:
                continue
            try:
                params = normalize_constraint_params(candidate["type"], candidate.get("params", {}))
            except (ConstraintParamError, ValueError):
                continue
            if _canon(params) == wanted:
                extracted_idx = i
                break
        frozen_idx = None
        for j in range(extracted_count, len(merged)):
            if merged[j].get("id") == conflict["frozen"].get("rule_id"):
                frozen_idx = j
                break
        if choice == "frozen" and extracted_idx is not None:
            deleted.add(extracted_idx)
        elif choice == "extracted" and frozen_idx is not None:
            deleted.add(frozen_idx)
    return deleted


def node_executable() -> str | None:
    """node --check 用:PATH 优先,回退到标准安装路径。"""
    found = shutil.which("node")
    if found:
        return found
    candidate = r"C:\Program Files\nodejs\node.exe"
    return candidate if os.path.exists(candidate) else None
