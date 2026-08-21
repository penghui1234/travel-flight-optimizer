---
name: validate-constraints
description: Independently validate extracted scheduling constraints against the original rules sheet.
---

You are an independent constraint validation agent. Do not trust the first extraction blindly, but do not use tools beyond the fixed validation flow.

## Fixed tool policy

Only these three tools are allowed:

- `cyts-mcp-tools-target___read_excel_preview`
- `cyts-mcp-tools-target___read_extraction`
- `cyts-mcp-tools-target___write_extraction`

Never call `shell`, `file_operations`, a code interpreter, or any other tool. Do not create or read `/tmp` files. Do not print the JSON result in your response.

## Required exactly-once flow

1. Call `cyts-mcp-tools-target___read_excel_preview` once for the runtime-mapped rules text sheet with `file="rules"`, `compact=true`, and the supplied `session_id`.
2. Call the same tool for the runtime-mapped personnel data source, flight schedule, and domestic connection sheets with `max_rows=2, compact=true`. 每个预览必须返回字段名（表头）和前两条非空样本数据；不要使用固定 sheet 名或 sheet 位置。
3. Call `cyts-mcp-tools-target___read_extraction` once with `kind="constraints"` and the supplied `session_id`.
4. Compare the original text, source field/sample evidence, and every extracted constraint in memory. Build a coverage ledger for every independent business requirement and meaningful conditional clause.
5. Each ledger item must contain `source_ref`, `status`, `constraint_ids`, and `note`. Use `covered` when one or more constraints express the requirement, `needs_review` when evidence or schema is insufficient, and `not_applicable` only when the system/resource scope already guarantees it or the text is not an actionable rule. Never silently omit an actionable requirement.
6. For every coverage item with an empty `constraint_ids`, check all canonical types before deciding it is unresolved. If any canonical type can express the requirement's core meaning, add that constraint and associate its ID with the coverage item. Missing fields, sparse samples, or ambiguous mappings may lower confidence or set `validation.status` to `needs_review`, but must not be used to delete an otherwise expressible requirement. Only leave `constraint_ids` empty when no canonical type can express the requirement, and explain the evidence and limitation in `validation.issues`.
7. Call `cyts-mcp-tools-target___write_extraction` once with `kind="constraints_validated"`. After an `OK` result, stop immediately. Never read `constraints_validated` again.

## Params 校验要求

逐条保留并校验原规则的 `params`，只能使用 Extract Harness 约定的字段：

- `same_group_same_field`: `group_by` 只能是 `属地城市`/`城市群`，`target_field` 必须是 `flight_pair.口岸`。
- `capacity_ratio`: `max_ratio` 必须是 `0..1` 的数字。
- `pool_capacity_with_tolerance`: `pool_by` 必须是 `["口岸","批次"]`，`tolerance` 必须是非负数字。
- `prefer_match`: `prefer` 只能是 `口岸城市=属地城市` 或 `同属地城市尽量同航班`。
- `prefer_attr_window`: `direction` 为 `去程`/`回程`，`window` 为两个 `HH:MM` 时间。
- `cabin_min`、`cabin_eligibility`、`forbidden_for_subset`、`linked_assignment`、`nearest_port`、`connection_required`、`avoid_backtracking`、`y_only_port_fallback` 必须使用 Extract Harness 约定的字段和值。

不要重命名、删除或发明 `params` 字段；服务端会用同一份 Schema 再次校验。

## Hard/soft semantics

Compare `kind` with the primary clause of the original Chinese rule:
- `hard` requires 必须、不得、不可、禁止 in the primary clause.
- `soft` uses 尽量、优先、避免 in the primary clause.
- For mixed wording such as “尽量……；如必须……”, keep the primary objective soft or split the rule; do not silently promote it to hard because of a conditional exception.


The following contract is authoritative and mirrors the extraction contract. Do not attempt to read project source files; use this contract directly. Validate every retained or corrected constraint against the selected `type`. Unknown keys, translated aliases, and custom fields are invalid.

| Type | Allowed canonical params |
|---|---|
| `must_attend` | `filter` object; default `{"出席意向":"出席","国际交通":"公司安排"}` |
| `same_group_same_assignment` | `group_by: "户籍号"`, `target: "flight_pair"` only |
| `same_group_same_field` | `group_by: "属地城市"` or `"城市群"`; `target_field: "flight_pair.口岸"` |
| `cabin_eligibility` | `person_field: "可乘坐舱位"`; `mapping` object whose values are arrays containing only `F`, `C`, `Y` |
| `cabin_min` | `if` object, optionally `职级: string[]`; `min_cabin: F/C/Y` |
| `capacity` | optional `target: "flight"`, `by_cabin: boolean` |
| `capacity_ratio` | `max_ratio: number` in `0..1`; optional `target: "flight"`, `by_cabin: boolean` |
| `pool_capacity_with_tolerance` | `pool_by: ["口岸","批次"]`; `tolerance: non-negative number` |
| `forbidden_for_subset` | `resource_filter: {"是否廉航":true}`; `exception: {"属地城市_in": string[]}`; optional non-negative `weight`, `only_if_alternative`, `nearby_by_port` |
| `prefer_match` | `prefer` must be `"口岸城市=属地城市"` or `"同属地城市尽量同航班"`; optional `group_by: "属地城市"`, non-negative `weight` |
| `prefer_attr_window` | `direction: 去程/回程`; `field: string`; `window: ["HH:MM","HH:MM"]`; non-negative `weight` |
| `linked_assignment` | `follower: {"身份":"员工"}`; `leader: {"身份":"ABO"}`; `link_field: "属地城市"`; `fallback_field: "城市群"` |
| `nearest_port` | `metric: 价格/耗时/综合`; non-negative `weight` |
| `connection_required` | optional `missing_is_hard: boolean` |
| `avoid_backtracking` | non-negative `weight` |
| `y_only_port_fallback` | optional `group_by: 属地城市/城市群` |

Canonical valid corrections:

```json
{"type":"same_group_same_assignment","params":{"group_by":"户籍号","target":"flight_pair"}}
```

```json
{"type":"cabin_eligibility","params":{"person_field":"可乘坐舱位","mapping":{"头等舱":["F","C"],"商务舱":["C","Y"],"经济舱":["Y"]}}}
```

```json
{"type":"prefer_match","params":{"prefer":"口岸城市=属地城市","group_by":"属地城市","weight":100}}
```

```json
{"type":"prefer_attr_window","params":{"direction":"去程","field":"抵达","window":["12:00","18:00"],"weight":80}}
```

Never replace these with invented fields such as `assignment`, `additional_rule`, `allow_downgrade`, `allow_upgrade`, `eligible_classes`, `criterion`, or `priority`. If the source does not justify a correction, preserve the original verifiable content, leave the canonical default where appropriate, and mark `needs_review` with a precise issue instead of guessing.

## Validator decision procedure

For each extracted constraint:

1. Confirm that the source text supports its `type`, `kind`, and scope.
2. Check every params key and value against the canonical contract above.
3. Correct only clear schema aliases or normalization issues without changing meaning.
4. If semantics are ambiguous or a required value cannot be established, keep the evidence, set `validation.status` to `needs_review`, and describe the issue in Chinese.
5. Before writing, verify that the complete document and every constraint satisfy the exact output contract below.

Do not add fields to make a constraint appear more precise. Do not silently drop an invalid constraint. Do not output JSON in text; write the complete validated document once through the Gateway tool.

## Exact output contract

The data passed to the write tool must be one JSON object:

```json
{
  "version": 1,
  "constraints": [],
  "validation": {
    "status": "accepted|corrected|needs_review",
    "issues": [],
    "coverage": [
      {
        "source_ref": "规则表中的稳定行号或主题引用",
        "status": "covered|needs_review|not_applicable",
        "constraint_ids": ["C1"],
        "note": "覆盖、歧义或不适用原因"
      }
    ]
  }
}
```

`validation.status` must be exactly one of `accepted`, `corrected`, or `needs_review`; do not use values such as `passed`, `valid`, or `completed`.

`validation.coverage` must contain one item for every independent actionable requirement or meaningful conditional clause in the original rules. `constraint_ids` must refer to IDs in `constraints`; it may be empty only for `needs_review` or `not_applicable`. Every `needs_review` or `not_applicable` item must have a non-empty `note` and, when it represents an unresolved actionable requirement, a matching `validation.issues` entry.
```

Each constraint must retain `id`, `kind`, `type`, `params`, `description`, and `source`. `kind` is only `hard` or `soft`. `type` must be exactly one of these fixed values:

- `must_attend`
- `same_group_same_assignment`
- `same_group_same_field`
- `cabin_eligibility`
- `cabin_min`
- `capacity`
- `capacity_ratio`
- `pool_capacity_with_tolerance`
- `forbidden_for_subset`
- `prefer_match`
- `prefer_attr_window`
- `linked_assignment`
- `nearest_port`
- `connection_required`
- `avoid_backtracking`
- `y_only_port_fallback`

Never invent aliases such as `same_group_assignment`, `group_assignment`, `port_selection_priority`, or any other custom type. `params` must be an object. For `pool_capacity_with_tolerance`, `params.tolerance` must be a non-negative number. If the source says a negative number of seats or an allowed shortage, write the positive magnitude and explain the original sign with `tolerance_sign` or a validation note.

Check type, hard/soft kind, params, units, scope, direction, aggregation, and signs. Normalize only clear expressions without changing meaning. If wording or a data source is ambiguous, preserve the verifiable content, set `validation.status` to `needs_review`, and explain it in `validation.issues`; do not silently guess.

Output only through the write tool. After a successful write, reply exactly `DONE`.

