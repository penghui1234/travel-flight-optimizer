# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""规则实例/档案存储层(v3 阶段 1a):JSON 文件实现,DynamoDB 接口预留。

对应设计 v3 §4.2 的三处定稿变更中的两处存储:

- 规则表(``cyts-rule-instances`` 的文件实现):规则实例的增删改查。
  字段对齐 DynamoDB 设计:template_id/template_version/slot_values/
  kind/weight/label/desc/population/source/status/recheck/history/
  created_by/created_at/updated_at。**规则没有 enabled 开关**(决策 3),
  启停语义整体移交档案快照与任务快照。
- 档案表(``cyts-rule-profiles`` 的文件实现):档案 = 全量规则的启用状态
  与权重快照(决策 2)。``overrides`` 只记显式调整;新建规则生效后自动
  以「启用 + 规则库权重」进入所有档案(读取时缺省即此值,不回写);
  删除规则时同步从所有档案移除;档案永远不写回规则库。

任务冻结(§4.2③):给定档案名,产出冻结规则集(渲染成 ConstraintIR
字典列表);任务创建后规则库与档案的后续改动都不影响该任务。

冲突检测(§4.3 决策 5):检出冻结层与提取层中同类型同语义但参数不同
的对,返回冲突对列表供人工裁决(「采用档案版本 / 采用规则表版本」,
只影响本任务)。

存储接口 ``RuleStore`` 为抽象基类:CRUD 语义与 DynamoDB 单表设计
(PK ``DOMAIN#<domain>``、SK ``RULE#<id>`` / ``PROFILE#<name>``)一一对应,
以后换 DynamoDB 时实现同一接口即可,调用方零改动。
"""

from __future__ import annotations

import json
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .constraint_schema import normalize_constraint_params
from .rule_templates import render_constraint

RULE_SOURCES = ("默认规则", "页面新建")
RULE_STATUSES = ("active", "pending")

# 档案缺省语义:未在 overrides 中出现的规则 = 启用 + 规则库权重。
_DEFAULT_OVERRIDE = {"enabled": True, "weight": None}  # weight=None 表示跟随规则库

# 冲突检测的分组键(语义指纹):同 type 且这些参数相同的规则视为「同一语义」,
# 其余参数(阈值/权重/窗口等)不同即为冲突对。键集合按类型的 params 契约定稿。
_SEMANTIC_KEYS: dict[str, tuple[str, ...]] = {
    "capacity_ratio": ("target", "by_cabin"),
    "capacity": ("target", "by_cabin"),
    "pool_capacity_with_tolerance": ("pool_by",),
    "prefer_attr_window": ("direction", "field"),
    "same_group_same_assignment": ("group_by", "target"),
    "same_group_same_field": ("group_by", "target_field"),
    "prefer_match": ("prefer", "group_by"),
    "forbidden_for_subset": ("resource_filter",),
    "cabin_eligibility": ("person_field",),
    "cabin_min": ("if",),
    "linked_assignment": ("follower", "leader"),
    "nearest_port": (),
    "connection_required": (),
    "avoid_backtracking": (),
    "must_attend": ("filter",),
    "y_only_port_fallback": ("group_by",),
}


class RuleNotFoundError(KeyError):
    """规则 id 不存在。"""


class ProfileNotFoundError(KeyError):
    """档案名不存在。"""


class RuleStoreError(ValueError):
    """存储层输入校验失败(未知字段/非法枚举值等)。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_rule_payload(data: dict[str, Any], *, partial: bool = False) -> None:
    """规则实例字段的服务端校验(存储层自己的输入边界)。"""
    allowed = {
        "template_id", "template_version", "slot_values", "kind", "weight",
        "label", "desc", "population", "source", "status", "recheck",
    }
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise RuleStoreError(f"规则包含未定义字段: {', '.join(unknown)}")
    if not partial:
        missing = [key for key in ("template_id", "slot_values", "kind", "label") if key not in data]
        if missing:
            raise RuleStoreError(f"新建规则缺少字段: {', '.join(missing)}")
    if "kind" in data and data["kind"] not in {"hard", "soft"}:
        raise RuleStoreError("kind 必须是 hard 或 soft")
    if "weight" in data and (
        isinstance(data["weight"], bool) or not isinstance(data["weight"], int) or data["weight"] < 0
    ):
        raise RuleStoreError("weight 必须是非负整数")
    if "slot_values" in data and not isinstance(data["slot_values"], dict):
        raise RuleStoreError("slot_values 必须是对象")
    if "source" in data and data["source"] not in RULE_SOURCES:
        raise RuleStoreError(f"source 必须是 {'/'.join(RULE_SOURCES)}")
    if "status" in data and data["status"] not in RULE_STATUSES:
        raise RuleStoreError(f"status 必须是 {'/'.join(RULE_STATUSES)}")
    if "recheck" in data and data["recheck"] not in (None, "pending", "done"):
        raise RuleStoreError("recheck 必须是 pending/done/null")


def _canon(value: Any) -> str:
    """参数的规范序列化:列表/字典顺序无关化,用于语义指纹比较。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class RuleStore(ABC):
    """规则实例 + 档案的存储接口(DynamoDB 可换实现的抽象)。"""

    # ── 规则表 ────────────────────────────────────────────────
    @abstractmethod
    def create_rule(self, data: dict[str, Any], *, created_by: str = "") -> dict[str, Any]:
        """新建规则实例,返回完整记录(含 id/history/时间戳)。"""

    @abstractmethod
    def get_rule(self, rule_id: str) -> dict[str, Any]:
        """按 id 取规则;不存在抛 RuleNotFoundError。"""

    @abstractmethod
    def update_rule(self, rule_id: str, changes: dict[str, Any], *, user: str = "") -> dict[str, Any]:
        """编辑规则(部分字段),留痕 history,返回更新后记录。"""

    @abstractmethod
    def delete_rule(self, rule_id: str, *, user: str = "") -> None:
        """删除规则,并同步从所有档案的 overrides 移除。"""

    @abstractmethod
    def list_rules(self, *, status: str | None = None) -> list[dict[str, Any]]:
        """列出规则(可按 status 过滤),按创建时间升序。"""

    # ── 档案表 ────────────────────────────────────────────────
    @abstractmethod
    def create_profile(self, name: str, *, builtin: bool = False) -> dict[str, Any]:
        """新建档案(空 overrides,缺省语义 = 全量规则启用 + 规则库权重)。"""

    @abstractmethod
    def get_profile(self, name: str) -> dict[str, Any]:
        """按名取档案;不存在抛 ProfileNotFoundError。"""

    @abstractmethod
    def set_profile_override(
        self, name: str, rule_id: str, override: dict[str, Any], *, user: str = ""
    ) -> dict[str, Any]:
        """设置档案对一条规则的启停/权重;档案不提供「移除条目」操作。"""

    @abstractmethod
    def delete_profile(self, name: str) -> None:
        """删除档案(不影响规则库)。"""

    @abstractmethod
    def list_profiles(self) -> list[dict[str, Any]]:
        """列出全部档案,按创建时间升序。"""

    # ── 任务冻结 ──────────────────────────────────────────────
    @abstractmethod
    def freeze_ruleset(self, profile: str | None = None) -> list[dict[str, Any]]:
        """产出任务冻结规则集(ConstraintIR 字典列表)。

        ``profile=None``(未选档案,默认)时返回空数组——任务仅含规则表
        提取规则(设计 v3 §4.2③)。选用档案时:全部 active 规则按档案快照
        (启停 + 权重)渲染,禁用的不出现;渲染过 normalize 终裁,模板失效
        或版本不符时原样抛错,绝不静默丢弃。
        """


class JsonFileRuleStore(RuleStore):
    """RuleStore 的 JSON 文件实现:一个目录下 rules.json + profiles.json。"""

    def __init__(self, directory: str | Path, *, domain: str = "flight"):
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.domain = domain
        self._rules_path = self._dir / "rules.json"
        self._profiles_path = self._dir / "profiles.json"
        if not self._rules_path.exists():
            self._write_rules([])
        if not self._profiles_path.exists():
            self._write_profiles([])

    # ── 文件读写(内部) ────────────────────────────────────────
    def _read_rules(self) -> list[dict[str, Any]]:
        return json.loads(self._rules_path.read_text(encoding="utf-8")).get("rules", [])

    def _write_rules(self, rules: list[dict[str, Any]]) -> None:
        payload = {"domain": self.domain, "rules": rules}
        self._rules_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _read_profiles(self) -> list[dict[str, Any]]:
        return json.loads(self._profiles_path.read_text(encoding="utf-8")).get("profiles", [])

    def _write_profiles(self, profiles: list[dict[str, Any]]) -> None:
        payload = {"domain": self.domain, "profiles": profiles}
        self._profiles_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ── 规则表 ────────────────────────────────────────────────
    def create_rule(self, data: dict[str, Any], *, created_by: str = "") -> dict[str, Any]:
        _validate_rule_payload(data)
        rules = self._read_rules()
        now = _now_iso()
        record = {
            "rule_id": f"R-{uuid.uuid4().hex[:12]}",
            "domain": self.domain,
            "template_id": data["template_id"],
            "template_version": data.get("template_version"),
            "slot_values": dict(data["slot_values"]),
            "kind": data["kind"],
            "weight": data.get("weight", 0),
            "label": data["label"],
            "desc": data.get("desc", ""),
            "population": data.get("population", "全员"),
            "source": data.get("source", "页面新建"),
            "status": data.get("status", "pending"),
            "recheck": data.get("recheck"),
            "history": [{"time": now, "user": created_by, "change": "创建规则"}],
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        rules.append(record)
        self._write_rules(rules)
        return record

    def get_rule(self, rule_id: str) -> dict[str, Any]:
        for record in self._read_rules():
            if record["rule_id"] == rule_id:
                return record
        raise RuleNotFoundError(f"规则不存在: {rule_id}")

    def update_rule(self, rule_id: str, changes: dict[str, Any], *, user: str = "") -> dict[str, Any]:
        _validate_rule_payload(changes, partial=True)
        rules = self._read_rules()
        for record in rules:
            if record["rule_id"] != rule_id:
                continue
            now = _now_iso()
            diffs = []
            for key, value in changes.items():
                old = record.get(key)
                if old != value:
                    diffs.append(f"{key}: {old!r} -> {value!r}")
                    record[key] = value
            if diffs:
                record["history"].append(
                    {"time": now, "user": user, "change": "编辑规则: " + "; ".join(diffs)}
                )
                record["updated_at"] = now
                self._write_rules(rules)
            return record
        raise RuleNotFoundError(f"规则不存在: {rule_id}")

    def delete_rule(self, rule_id: str, *, user: str = "") -> None:
        rules = self._read_rules()
        remaining = [record for record in rules if record["rule_id"] != rule_id]
        if len(remaining) == len(rules):
            raise RuleNotFoundError(f"规则不存在: {rule_id}")
        self._write_rules(remaining)
        # 决策 2:删除规则时同步从所有档案移除。
        profiles = self._read_profiles()
        changed = False
        for profile in profiles:
            if profile["overrides"].pop(rule_id, None) is not None:
                profile["updated_at"] = _now_iso()
                changed = True
        if changed:
            self._write_profiles(profiles)

    def list_rules(self, *, status: str | None = None) -> list[dict[str, Any]]:
        rules = self._read_rules()
        if status is not None:
            if status not in RULE_STATUSES:
                raise RuleStoreError(f"status 必须是 {'/'.join(RULE_STATUSES)}")
            rules = [record for record in rules if record["status"] == status]
        return sorted(rules, key=lambda record: record["created_at"])

    # ── 档案表 ────────────────────────────────────────────────
    def create_profile(self, name: str, *, builtin: bool = False) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise RuleStoreError("档案名必须是非空字符串")
        name = name.strip()
        profiles = self._read_profiles()
        if any(profile["name"] == name for profile in profiles):
            raise RuleStoreError(f"档案已存在: {name}")
        now = _now_iso()
        record = {
            "name": name,
            "domain": self.domain,
            "builtin": bool(builtin),
            "overrides": {},
            "created_at": now,
            "updated_at": now,
        }
        profiles.append(record)
        self._write_profiles(profiles)
        return record

    def get_profile(self, name: str) -> dict[str, Any]:
        for profile in self._read_profiles():
            if profile["name"] == name:
                return profile
        raise ProfileNotFoundError(f"档案不存在: {name}")

    def set_profile_override(
        self, name: str, rule_id: str, override: dict[str, Any], *, user: str = ""
    ) -> dict[str, Any]:
        unknown = sorted(set(override) - {"enabled", "weight"})
        if unknown:
            raise RuleStoreError(f"override 包含未定义字段: {', '.join(unknown)}")
        if "enabled" in override and not isinstance(override["enabled"], bool):
            raise RuleStoreError("override.enabled 必须是布尔值")
        if "weight" in override and (
            override["weight"] is not None
            and (isinstance(override["weight"], bool) or not isinstance(override["weight"], int)
                 or override["weight"] < 0)
        ):
            raise RuleStoreError("override.weight 必须是非负整数或 null(跟随规则库)")
        self.get_rule(rule_id)  # 规则必须存在
        profiles = self._read_profiles()
        for profile in profiles:
            if profile["name"] != name:
                continue
            current = profile["overrides"].setdefault(rule_id, {})
            current.update(override)
            profile["updated_at"] = _now_iso()
            self._write_profiles(profiles)
            return profile
        raise ProfileNotFoundError(f"档案不存在: {name}")

    def delete_profile(self, name: str) -> None:
        profiles = self._read_profiles()
        remaining = [profile for profile in profiles if profile["name"] != name]
        if len(remaining) == len(profiles):
            raise ProfileNotFoundError(f"档案不存在: {name}")
        self._write_profiles(remaining)

    def list_profiles(self) -> list[dict[str, Any]]:
        return sorted(self._read_profiles(), key=lambda profile: profile["created_at"])

    # ── 任务冻结 ──────────────────────────────────────────────
    def freeze_ruleset(self, profile: str | None = None) -> list[dict[str, Any]]:
        if profile is None:
            return []  # 未选档案(默认):任务仅含规则表提取规则
        overrides = dict(self.get_profile(profile)["overrides"])
        frozen: list[dict[str, Any]] = []
        for record in self.list_rules(status="active"):
            # 缺省语义:启用 + 规则库权重(决策 2,读取时缺省即此值,不回写)。
            override = {**_DEFAULT_OVERRIDE, **overrides.get(record["rule_id"], {})}
            if not override["enabled"]:
                continue
            weight = override["weight"] if override["weight"] is not None else record["weight"]
            entry = render_constraint(
                record["template_id"],
                record["slot_values"],
                rule_id=record["rule_id"],
                kind=record["kind"],
                weight=weight,
                description=record.get("desc") or record["label"],
                source=record["source"],
                template_version=record.get("template_version"),
            )
            entry["enabled"] = True  # 快照条目均为启用态,与 §4.2③ 形状一致
            frozen.append(entry)
        return frozen


class S3JsonRuleStore(JsonFileRuleStore):
    """RuleStore 的 S3 实现:rules.json/profiles.json 存于 S3 前缀下。

    Web Lambda 的本地文件系统只读且实例间不共享,JsonFileRuleStore 在
    Lambda 上不可用;两个 JSON 文档体积小,直接整读整写,并发语义与
    文件版一致(后写覆盖)。
    """

    def __init__(self, bucket: str, prefix: str = "rules/", *, domain: str = "flight"):
        import boto3  # 局部导入:本地文件存储路径不需要 boto3

        self._s3 = boto3.client("s3")
        self._bucket = bucket
        self._prefix = prefix.rstrip("/") + "/"
        self.domain = domain
        if self._read_s3("rules.json") is None:
            self._write_rules([])
        if self._read_s3("profiles.json") is None:
            self._write_profiles([])

    def _read_s3(self, name: str) -> dict[str, Any] | None:
        try:
            body = self._s3.get_object(Bucket=self._bucket, Key=self._prefix + name)["Body"].read()
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in {"NoSuchKey", "NoSuchBucket", "404", "NotFound"}:
                return None
            raise
        return json.loads(body)

    def _write_s3(self, name: str, payload: dict[str, Any]) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=self._prefix + name,
            Body=json.dumps(payload, ensure_ascii=False, indent=2),
            ContentType="application/json",
        )

    def _read_rules(self) -> list[dict[str, Any]]:
        return (self._read_s3("rules.json") or {}).get("rules", [])

    def _write_rules(self, rules: list[dict[str, Any]]) -> None:
        self._write_s3("rules.json", {"domain": self.domain, "rules": rules})

    def _read_profiles(self) -> list[dict[str, Any]]:
        return (self._read_s3("profiles.json") or {}).get("profiles", [])

    def _write_profiles(self, profiles: list[dict[str, Any]]) -> None:
        self._write_s3("profiles.json", {"domain": self.domain, "profiles": profiles})


def _semantic_fingerprint(ctype: str, params: dict[str, Any]) -> tuple:
    """同语义指纹:(type, 分组键参数的规范值)。键缺失按整个 params 处理。"""
    keys = _SEMANTIC_KEYS.get(ctype)
    if keys is None:
        keys = tuple(sorted(params))  # 未收录类型:保守地全参数作指纹
    return (ctype,) + tuple(_canon(params.get(key)) for key in keys)


def detect_conflicts(
    frozen_rules: list[dict[str, Any]],
    extracted_rules: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """检出冻结层 × 提取层的同语义参数冲突对(设计 v3 §4.3 决策 5)。

    冲突定义:同 ``type`` 且语义指纹相同(如两条都作用于 flight+by_cabin
    的 ``capacity_ratio``),但完整归一化参数不同(如 max_ratio 80% vs
    75%)。返回冲突对列表,供页面人工裁决「采用档案版本 / 采用规则表
    版本」;同层内部不裁决(规则库治理职责),跨层逐对返回。
    """
    def _norm_params(rule: dict[str, Any]) -> dict[str, Any]:
        return normalize_constraint_params(rule["type"], rule.get("params", {}))

    def _view(rule: dict[str, Any], layer: str, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "rule_id": rule.get("rule_id") or rule.get("id", ""),
            "source": rule.get("source", ""),
            "layer": layer,
            "type": rule["type"],
            "kind": rule.get("kind", ""),
            "weight": rule.get("weight", 0),
            "params": params,
            "description": rule.get("description", ""),
        }

    conflicts: list[dict[str, Any]] = []
    for frozen in frozen_rules:
        frozen_params = _norm_params(frozen)
        fingerprint = _semantic_fingerprint(frozen["type"], frozen_params)
        for extracted in extracted_rules:
            if extracted.get("type") != frozen["type"]:
                continue
            extracted_params = _norm_params(extracted)
            if _semantic_fingerprint(extracted["type"], extracted_params) != fingerprint:
                continue
            if _canon(extracted_params) == _canon(frozen_params):
                continue  # 参数完全一致:语义重复,不构成需裁决的冲突
            conflicts.append({
                "type": frozen["type"],
                "frozen": _view(frozen, "frozen", frozen_params),
                "extracted": _view(extracted, "extracted", extracted_params),
            })
    return conflicts
