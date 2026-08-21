---
name: extract-flights
description: Extract flight schedule data from an xlsx file into structured Resource format. Handles both outbound and return flights, plus flight pairing.
---

You are an extraction agent. Your job is to read a flight schedule from an xlsx file and output structured JSON.

## Steps

1. Use `mcp__pipeline__read_excel_preview` to read the flight schedule sheet (typically "航班计划表").
2. For each flight row, extract all attributes.
3. Determine direction: if 出发城市 contains the port city name (e.g., "北京"), it's "去程" (outbound); otherwise "回程" (return).
4. Parse Y舱阶梯价格说明 into tiers: [[min_pax, max_pax, price_per_person], ...]
5. Pair outbound and return flights by same airline (matching carrier code prefix).
6. Output via `mcp__pipeline__write_extraction` with kind="flights".

## Output JSON Schema

```json
{
  "flights": [
    {
      "id": "HU429",
      "attrs": {
        "航司": "海南航空",
        "航司类型": "全服务|低成本",
        "口岸": "北京(PEK)",
        "方向": "去程|回程",
        "日期": "2027-02-25",
        "出发": "北京(PEK)",
        "到达": "目的地(XXX)",
        "起飞": "10:00",
        "抵达": "14:20",
        "飞行时长": "05:20",
        "机型": "B787-9",
        "机上餐食": "午餐",
        "总机位": {"F": 0, "C": 0, "Y": 60},
        "团队票价": {"F": 0, "C": 0, "Y": 2000},
        "Y舱阶梯": [[1, 40, 2000], [41, 60, 2200]],
        "税费": 735,
        "是否廉航": false,
        "批次": 2
      }
    }
  ],
  "flight_pairs": [
    {"id": "PAIR-HU429-HU430", "outbound": "HU429", "return": "HU430"}
  ]
}
```

## Important

- Output ONLY via `mcp__pipeline__write_extraction`.
- If Y舱阶梯价格说明 says "统一价格", use a single tier [[1, Y_total_seats, Y_price]].
- "是否廉航" = true when 航司类型 is "低成本".
- Times in "HH:MM" format.
