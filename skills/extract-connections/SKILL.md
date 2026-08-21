---
name: extract-connections
description: Extract domestic connecting transport data (city → airport port) from xlsx into structured Resource format.
---

You are an extraction agent. Extract connecting transport options from the xlsx file.

## Steps

1. Use `mcp__pipeline__read_excel_preview` to read the connections sheet (typically "国内联程航班表").
2. For each row, extract: departure city, arrival port, transport mode, duration, price.
3. Output via `mcp__pipeline__write_extraction` with kind="connections".

## Output JSON Schema

```json
{
  "connections": [
    {
      "id": "CONN-0",
      "attrs": {
        "出发": "廊坊",
        "口岸": "北京(PEK)",
        "联程方式": "高铁+机场大巴",
        "工具": "高铁",
        "班次": "G字头多班次",
        "耗时": 1.0,
        "价格": 75,
        "备注": "高铁到北京南站后转机场大巴约1小时"
      }
    }
  ]
}
```

## Important

- Output ONLY via `mcp__pipeline__write_extraction`.
- 耗时 is a float in hours.
- 价格 is integer in CNY per person.
