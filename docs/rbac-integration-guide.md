# 三方应用接入 RBAC 大系统：实现指导

> 适用场景：Java RBAC 框架大系统 + Python 业务服务（保留不动），通过网关对接，实现菜单权限、接口权限、数据权限（多租户 + 部门双层隔离）的完整接入。
> 本文档分步可执行，每步包含**背景**（为什么这么做）与**实现要点**（怎么做、坑在哪）。

---

## 目录

1. [背景与架构总览](#一背景与架构总览)
2. [前置确认清单](#二前置确认清单)
3. [Step 1：权限码与资源注册](#三step-1权限码与资源注册纯配置零代码)
4. [Step 2：身份中间件（Python）](#四step-2身份中间件python)
5. [Step 3：数据访问点清单与表改造](#五step-3数据访问点清单与表改造)
6. [Step 4：数据权限过滤层](#六step-4数据权限过滤层python-scope-resolver)
7. [Step 5：Java 权限内核（可选，二期）](#七step-5java-权限内核可选二期)
8. [Step 6：反向测试与验收](#八step-6反向测试与验收)
9. [运维与规约](#九运维与规约)

---

## 一、背景与架构总览

### 1.1 约束回顾

| 约束 | 结论 |
|---|---|
| 大系统鉴权 | Java RBAC 框架（网关/门户/ORM 拦截器），托管登录、菜单、权限码拦截 |
| 我方服务 | Python，已成熟，交付期排除全量重写，保留业务与算法 |
| Java ORM 拦截器 | 只拦截 Java 进程内 SQL，**够不到 Python 直连库** |
| 组织架构 | 存于用户部门，**库表不可访问**，只能要接口 |
| 多租户 | 框架支持，租户号由网关注入，数据隔离优先级最高 |
| 集成方式 | 混合架构：Java 权限内核（可选二期）+ Python 业务主体 |

### 1.2 架构图

```
浏览器 ──登录──→ 统一门户（大系统）
    │
    ▼ 带会话令牌
统一网关（Java：验令牌、按权限码拦路由、注入身份头）
    ├──→ Java 微服务（框架全托管：@DataScope / ORM 拦截器）
    └──→ Python 业务服务（我方）
           ├── 身份中间件：读可信头（userId / tenantId）
           ├── scope resolver：调权限接口拿已展开 deptIds（短 TTL 缓存）
           └── 查询统一注入：tenant_id = :tid AND dept_id = ANY(:depts)
```

### 1.3 职责边界表（谁做什么）

| 权限块 | 定义方 | 校验执行方 | Python 工作量 |
|---|---|---|---|
| 登录认证 | 大系统 | Java 网关 | 1 个中间件（读身份头） |
| 菜单权限 | 权限中心 | 门户/网关 | **零**（纯注册挂载） |
| 接口权限 | 权限中心 | 网关（或本地兜底） | 0 ~ 几十行 |
| 数据范围规则 | 权限中心 | 读配置 | 调接口 |
| 组织展开 | 用户部门 | 数据供给 | **零**（只消费已展开结果） |
| SQL 过滤 | 我方表结构 | **我方（Python）** | **唯一核心件** |

**核心认知**：框架的权限机制只在其 Java 进程和网关内生效；Python 直连库的查询是框架盲区。混合架构不会让框架失败，失败模式只有一种——**Python 绕过框架直接访问受保护数据**，因此本指导的核心纪律是：边界物理化（见第九章）。

---

## 二、前置确认清单

开发动手前，向对方部门逐项回填以下清单。**未确认项以【决策点】标注，不阻塞开发**（文档附分支实现）。

### 2.1 向权限部门（网关方）确认

| # | 问题 | 备注 |
|---|---|---|
| 1 | 身份传递方式：明文头 / JWT 透传 / opaque token 回源？ | 见第四章三种实现分支 |
| 2 | 身份头的精确名称与格式（userId、tenantId、是否含角色摘要/traceId） | 头名逐个确认 |
| 3 | 若 JWT：签名算法、公钥获取方式（JWKS 端点/固定文件）、kid 轮换机制 | 验签必需 |
| 4 | 若 opaque：introspect 回源接口地址与超时约定 | 需设计短缓存 |
| 5 | 头缺失/非法时约定的失败语义（必须 401） | 写入契约 |
| 6 | 多租户：tenant_id 是否由框架在数据层自动注入（仅对 Java 内核生效） | Python 侧需自实现 |
| 7 | 权限码集合查询接口（当前用户的 codes） | 兜底校验用 |
| 8 | 数据范围接口：入 userId 返回**已展开**的 deptIds 集合 | 组织展开外包给数据所有方 |

### 2.2 向用户部门确认（备用路径）

| # | 问题 |
|---|---|
| 1 | 组织查询服务接口：用户归属部门、部门子树（仅在权限部门无法展开 deptIds 时需要） |
| 2 | 组织变更通知方式（MQ/webhook/无） | 决定缓存失效策略 |

### 2.3 我方自查

- [ ] 业务表是否已有归属字段（`tenant_id` / `dept_id` / `owner_id`）
- [ ] 全部查询入口清单（列表/详情/导出/统计/批量），标注是否涉权限
- [ ] 服务部署网络：是否只能被网关访问（内网隔离是否可行）

---

## 三、Step 1：权限码与资源注册（纯配置，零代码）

### 背景

菜单和接口权限的"判定"完全由门户/网关执行，我方唯一要做的是把资源登记进权限中心。这是对接的第一步，不动任何代码。

### 实现要点

1. **命名规范**：`模块:资源:动作`，例如：

   ```
   app:order:list      # 订单列表菜单
   app:order:detail    # 订单详情
   app:order:export    # 导出按钮
   app:admin:settings  # 设置菜单
   ```

2. **权限码一旦上线永不修改**——改码等于全量重授权；
3. 注册内容三类：菜单项、按钮点、接口（路由）绑定权限码；
4. **验收**：不同角色的测试账号登录门户，菜单按权限码正确渲染；网关对无权限码的路由返回 403。

---

## 四、Step 2：身份中间件（Python）

### 背景

登录、令牌校验全部由门户/网关完成，**我方不实现登录**。请求经网关转发时已携带身份，我方只做"接收"。安全的关键不是登录本身，而是**保证服务只能被网关访问**（内网隔离或验签）——否则伪造头即冒名，跨租户伪造更是数据泄露。

### 实现要点（纪律，先于代码）

1. **缺失即 401**：身份头缺失/非法一律拒绝，**绝不留"开发环境放行"后门**（上线漏堵的经典事故源）；
2. **身份只来自可信头**：请求体/查询参数里的 userId 一律无视；
3. **统一上下文**：业务代码只从 context 取身份，不到处读头。

### 三种传递方式的实现分支

**【决策点】** 取决于前置清单第 1 项的答复：

#### 方式 A：明文头 + 内网隔离（交付期首选，工作量最小）

```python
class IdentityMiddleware:
    """读网关注入的可信头；前提：服务端口仅对网关开放。"""
    def __call__(self, request):
        user_id = request.headers.get("X-User-Id")       # 头名按契约回填
        tenant_id = request.headers.get("X-Tenant-Id")
        if not user_id or not tenant_id:
            return (401, {"error": "missing identity"})
        request.context.user_id = user_id
        request.context.tenant_id = tenant_id
        return None  # 放行
```

#### 方式 B：JWT 透传 + Python 验签（无法网络隔离时）

```python
import jwt  # PyJWT；如需零依赖可手写 HS256/HMAC

PUB_KEY = load_public_key()   # 来源按契约：JWKS 端点或固定文件
ALLOWED_ISS = "gateway-issuer"

class IdentityMiddleware:
    def __call__(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not token:
            return (401, {"error": "missing token"})
        try:
            claims = jwt.decode(
                token, PUB_KEY, algorithms=["RS256"],
                issuer=ALLOWED_ISS, audience="my-app",   # iss/aud/exp 必须全验
            )
        except jwt.PyJWTError:
            return (401, {"error": "invalid token"})
        request.context.user_id = claims["sub"]
        request.context.tenant_id = claims["tenant_id"]
        return None
```

> 公钥轮换：按 JWT 的 `kid` 头匹配公钥，勿硬编码单把钥匙。

#### 方式 C：opaque token + 回源换取身份（撤权实时性最好）

- 每请求回调网关 introspect 接口换 `{userId, tenantId}`；
- **必须加短 TTL 缓存**（30s~5min），否则回源放大；
- token 吊销最迟一个缓存周期生效，与业务方确认可接受窗口。

### 验收（本步的核心）

| 用例 | 期望 |
|---|---|
| 正常经网关请求 | 200，context 身份正确 |
| **绕过网关直连（无头/伪造头）** | **连接不通或 401**——隔离有效性直接证明 |
| 过期/篡改令牌（方式 B/C） | 401 |
| 头格式异常（非数字、超长、未编码中文） | 401，不崩溃 |

---

## 五、Step 3：数据访问点清单与表改造

### 背景

数据权限的落地前提是**数据自带归属标签**：每行数据能回答"属于哪个租户、哪个部门、谁所有"。没有归属字段，任何过滤器无从下手。这一步是纯数据侧改造，框架替代不了，必须先做。

### 实现要点

1. **盘点**：列出所有数据访问点（函数/SQL 级），按"是否涉权限"分类，形成清单表：

   | 访问点 | 类型 | 涉权限 | 归属字段现状 |
   |---|---|---|---|
   | list_orders | 列表 | 是 | 缺 dept_id，需补 |
   | get_order | 详情 | 是 | 同上 |
   | export_orders | 导出 | 是（高危） | 同上 |
   | daily_stats | 统计 | 是 | 同上 |
   | internal_cache | 内部 | 否 | — |

2. **补字段**：业务表统一加 `tenant_id`、`dept_id`、`owner_id`，**写入时填对**（取自 request.context，而非前端传参）；
3. **存量回填**：写回填脚本 + 抽样核对（建议按 1%~5% 人工抽验），历史数据归属错误的直接导致权限错乱；
4. 索引：`(tenant_id, dept_id)` 建复合索引，过滤条件是高频 WHERE。

---

## 六、Step 4：数据权限过滤层（Python scope resolver）

### 背景

Java ORM 拦截器在 Java 进程内改写 SQL，够不到 Python 直连库——这是混合语言下**唯一必须自研的核心件**。但"组织展开"这个跨部门难题不用自己做：调权限部门接口，消费**已展开的 deptIds 集合**即可（组织数据在他们手里，展开逻辑本来就该他们 join）。

### 实现要点

1. **scope resolver：一次查询，缓存消费**

```python
class ScopeResolver:
    """消费权限部门的已展开数据范围；短 TTL 缓存，有界一致性。"""
    TTL_SECONDS = 900  # 15min 上限

    def __init__(self, http_client, cache):
        self.http = http_client
        self.cache = cache

    async def get_scope(self, user_id: str) -> dict:
        key = f"scope:{user_id}"
        hit = self.cache.get(key)
        if hit:
            return hit
        resp = await self.http.get(
            f"{AUTHZ_BASE}/api/authz/data-scope", params={"userId": user_id}
        )
        scope = resp.json()   # {"scopeType": "...", "deptIds": [...]}
        self.cache.set(key, scope, ttl=self.TTL_SECONDS)
        return scope
```

2. **统一过滤器：双层参数化拼接**（租户隔离优先级高于部门权限）

```python
def inject_data_scope(sql: str, ctx, scope: dict, params: list):
    """所有涉权限查询统一走这里；参数化拼接，严禁 f-string 拼 ID。"""
    conds = ["tenant_id = %s"]
    params.append(ctx.tenant_id)
    if scope["scopeType"] == "SELF":
        conds.append("owner_id = %s")
        params.append(ctx.user_id)
    elif scope["scopeType"] in ("DEPT", "DEPT_AND_CHILD", "CUSTOM"):
        conds.append("dept_id = ANY(%s)")
        params.append(scope["deptIds"])
    # scopeType == ALL：不加部门条件
    return apply_where(sql, conds, params)
```

3. **覆盖四类入口**：列表、详情、导出、统计——**详情/导出按 id 遍历是最常见漏口**，必须同样过滤；
4. **敏感操作强制回源**：删除、导出、审批类接口不信任缓存，实时查 scope（低成本堵住一致性窗口）；
5. **缓存失效策略**：交付期用短 TTL 上界（15min）即可，不做主动失效；二期若对方提供组织/权限变更事件（MQ/webhook），再接精准失效；
6. **降级**：scope 接口不可用时**默认拒绝**（返回空集），绝不默认放行。

---

## 七、Step 5：Java 权限内核（可选，二期）

### 背景

若有充足时间做架构演进，把"权限 + 数据访问"内核换成 Java（挂进对方框架，`@DataScope` 自动拼 SQL），Python 只调接口取数——自研过滤层整体消失。**部分换即可，业务逻辑与算法保留 Python**，混合架构本身就是合理终态。

### 实现要点

1. **薄内核原则**：内核只做"查数"（暴露带数据权限的只读查询接口），业务零逻辑——边界一糊，混合架构就烂；
2. **契约先行**：接口参数/返回结构定稿冻结版本，两边并行开发不互相等；
3. **双读校验**：过渡期 Python 旧过滤与新 Java 接口同时跑，比对结果一致后按接口灰度切换，可回滚；
4. **注意语言差异**：日期/时区、BigDecimal 精度、JSON 序列化——双读比对就是抓这些的；
5. 切换完成后，Python 的数据库账号**收回对受保护表的权限**（只留只读视图），从物理上禁止绕回。

---

## 八、Step 6：反向测试与验收

### 背景

权限系统验收不看"正常用户能用"，看"不该用的用户用不了"。以下用例是交付验收的硬门槛。

### 用例表

| 组 | 用例 | 期望 |
|---|---|---|
| 1 越权 | 无对应权限码直接调接口 | 403（网关拦）或 401（未过网关） |
| 1 越权 | 前端隐藏按钮后直接构造请求调后端 | 拒绝——后端校验才是安全边界 |
| 2 跨域 | A 部门用户按 id 访问 B 部门数据（详情/导出） | 404/403，绝不返回数据 |
| 2 跨域 | 租户 A 用户带租户 B 的上下文取数 | 空/拒绝（tenant_id 过滤生效） |
| 3 篡改 | 请求体/参数里伪造 userId/tenantId | 无视参数，以可信头为准 |
| 3 篡改 | 绕过网关直连服务 | 连接不通或 401 |
| 回归 | 各角色正常功能走查 | 通过，scope 变更后 15min 内生效 |

---

## 九、运维与规约

1. **traceId 全链路透传**：网关生成的请求 ID，Python 在日志与回传头中携带——跨进程排障的唯一线索；
2. **错误码对齐**：Python 返回的 401/403 语义与框架一致，门户处理才不乱；
3. **监控**：scope 接口成功率/耗时、缓存命中率、401/403 计数告警；
4. **团队规约（防腐化）**：新增查询必须接入统一过滤器（或二期走 Java 内核），禁止在业务代码里直写无过滤 SQL——每次 code review 检查这条；
5. **风险对照表**：

| 风险 | 对策 | 落在哪一步 |
|---|---|---|
| 前端藏按钮后端不校验 | 网关拦截 + 本地兜底 | Step 1/2 |
| 详情/导出漏过滤 | 四类入口全覆盖清单 | Step 4 |
| 身份头伪造 | 内网隔离/验签 + 直连必拒验收 | Step 2 |
| 组织变更缓存陈旧 | 短 TTL 上界 + 敏感操作回源 | Step 4 |
| 存量数据归属错误 | 回填脚本 + 抽样核对 | Step 3 |
| 混合架构边界失守 | 账号权限物理隔离 + 团队规约 | Step 5/9 |

---

## 附：实施顺序速查

```
前置清单回填（外部协调，尽早发出）
   → Step 1 注册（当天）
   → Step 2 身份中间件（0.5~1 天）
   → Step 3 表改造 + 回填（1~2 天）
   → Step 4 过滤层 + 反向测试（2~3 天）
   → 交付
   → Step 5 Java 内核（二期，6~10 周节奏，含双读灰度）
```

> 文档中所有【决策点】在外部约定回填后收口；三种身份传递方式的分支实现均已给出，不阻塞开发。
