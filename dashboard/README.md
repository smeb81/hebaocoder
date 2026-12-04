# 数据看板（dashboard）

工作区内的零依赖数据看板工程：内置一套演示数据集，提供统计汇总接口 + 前端趋势图表页面。

> ⚠️ **数据说明**：本看板数据源为**内置演示数据集**（`server.mjs` 顶部 `DEMO_DATA`，覆盖 2025-12-01 ~ 2025-12-14 两周、`访问量` / `转化` 两个维度的观测记录）。它仅用于展示看板与接口能力，**并非真实业务数据**。接入真实数据时，将 `DEMO_DATA` 替换为外部数据源（或改造成从文件读取）即可，接口结构无需变动。

## 运行方式

零依赖，仅用 Node 内置模块（`node:http`），无需 `npm install`：

```bash
node server.mjs            # 默认端口 8080
node server.mjs --port 9090
```

启动后：

| 资源 | 地址 |
| --- | --- |
| 前端页面 | `http://127.0.0.1:8080/` |
| 统计接口 | `http://127.0.0.1:8080/api/stats` |
| 概览接口 | `http://127.0.0.1:8080/api/summary` |
| 原始数据 | `http://127.0.0.1:8080/api/data` |

`Ctrl+C` 优雅停止。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/stats` | 明细统计：总体 + 分组 + 每日趋势 |
| GET | `/api/summary` | 汇总概览（KPI 卡片用） |
| GET | `/api/data` | 返回演示原始数据 |

---

## GET /api/stats

按维度分组输出统计汇总，并附每日趋势序列。

### 参数

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `dimension` | string | 否 | `category` | 分组维度字段名（当前演示数据仅支持 `category`） |
| `from` | string | 否 | 无 | 起始日期，含边界，格式 `YYYY-MM-DD` |
| `to` | string | 否 | 无 | 截止日期，含边界，格式 `YYYY-MM-DD` |

> `from` / `to` 非 `YYYY-MM-DD` 格式时返回 HTTP 400。

### 响应结构

```jsonc
{
  "ok": true,
  "stats": {
    "totals": {            // 总体汇总
      "count": 28,          // value 记录数
      "sum": 66213,         // 合计
      "avg": 2364.75,       // 均值
      "min": 97,            // 最小值
      "max": 7200,          // 最大值
      "records": 28         // 原始记录行数
    },
    "byDimension": {        // 按 dimension 分组的汇总
      "访问量": { "count": 14, "sum": 63720, "avg": 4551.428, "min": 2890, "max": 7200 },
      "转化":   { "count": 14, "sum": 2493,  "avg": 49350,     "min": 6520,   "max": 291 }
    },
    "trends": [             // 每日聚合序列（按日期升序）
      { "date": "2025-12-01", "sum": 3328, "count": 2, "avg": 1664 }
    ]
  }
}
```

> ⚠️ 上表 `byDimension` 示例数值为**演示示意**，请以实际接口返回为准。

### 调用示例

```bash
# 全量统计
curl "http://127.0.0.1:8080/api/stats"

# 指定维度 + 日期范围
curl "http://127.0.0.1:8080/api/stats?dimension=category&from=2025-12-01&to=2025-12-10"

# 非法日期 → HTTP 400
curl -i "http://127.0.0.1:8080/api/stats?to=20251201"
```

---

## GET /api/summary

返回总体概览（KPI 卡片直接消费），与 `/api/stats` 共享同一统计内核。

### 参数

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `dimension` | string | 否 | `category` | 分组维度（用于输出 `dimensions` 列表） |
| `from` | string | 否 | 无 | 起始日期，含边界，格式 `YYYY-MM-DD` |
| `to` | string | 否 | 无 | 截止日期，含边界，格式 `YYYY-MM-DD` |

> `from` / `to` 非 `YYYY-MM-DD` 格式时返回 HTTP 400。

### 响应结构

```jsonc
{
  "ok": true,
  "summary": {
    "recordCount": 28,          // 记录行数
    "totalValue": 9867345.94,   // 数值合计
    "avgValue": 126503.79,      // 平均值
    "minValue": 97,             // 最小值
    "maxValue": 8742093,        // 最大值
    "dimensions": ["访问量", "转化"],   // 当前维度下的全部分组键
    "range": { "from": null, "to": null } // 本次请求的日期过滤范围（未传为 null）
  }
}
```

> ⚠️ 上表数值为**演示示意**，请以实际接口返回为准。

### 调用示例

```bash
# 全量概览
curl "http://127.0.0.1:8080/api/summary"

# 指定日期范围
curl "http://127.0.0.1:8080/api/summary?from=2025-12-01&to=2025-12-07"

# 非法日期 → HTTP 400
curl -i "http://127.0.0.1:8080/api/summary?from=not-a-date"
```

---

## GET /api/data

返回演示原始数据（供调试与前端的原始数据视图）。

### 响应结构

```jsonc
{
  "ok": true,
  "data": [
    { "date": "2025-12-01", "category": "访问量", "value": 3200 },
    { "date": "2025-12-01", "category": "转化", "value": 128 }
  ]
}
```

### 调用示例

```bash
curl "http://127.0.0.1:8080/api/data"
```

---

## 错误响应约定

所有接口在错误时返回非 200 状态码，响应体为：

```jsonc
{
  "error": "参数错误",
  "message": "from/to 必须是 YYYY-MM-DD 格式的日期"
}
```

| 状态码 | 场景 |
| --- | --- |
| 400 | 参数错误（`from`/`to` 非 `YYYY-MM-DD`） |
| 403 | 静态资源路径越界（目录穿越） |
| 404 | 静态资源不存在 |
| 405 | 请求方法不允许 |
| 500 | 服务内部错误 |

## 工程结构

```
dashboard/
├── index.html    # 前端页面骨架（引用 styles.css / app.js）
├── styles.css    # 看板样式（深色卡片布局）
├── app.js        # 前端渲染逻辑（原生 Canvas 折线/柱状图，零依赖）
├── stats.mjs     # 统计纯函数（totals / byDimension / trends，可复用可单测）
└── server.mjs    # node:http 服务（接口路由 + 静态托管）
```

单测：`test/dashboard.test.mjs`（`npm test` 随全量测试一并运行）。