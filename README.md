# 磅单日档核验服务(weighbridge-api)

清运费按时段核对**车次**与**净重**。磅房按 UTC 日整批提交磅单并发布日档,
稽核员留存**发布回执**;承运方凭版号就日内时窗**出证**(车次、净重合计 +
凭证),稽核员只用**留存回执 + 待核时窗 + 凭证**即可**复核**该版该时窗的
两项合计,空窗也能验。

## 快速启动

### Docker Compose(推荐)

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000 ,SQLite 数据在命名卷 weighbridge-data
```

### 本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

### 自测

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q        # 21 个用例
python3 scripts/demo.py           # 需服务已启动:发布->出证->复核->离线复核
python3 scripts/demo_interleaved.py  # 发版与查询交错语义演示(见下文)
```

## 承诺方案(为什么凭证是对数级)

一个 UTC 日 = 1440 个分钟桶(每桶:车次数、净重合计)。对每个分钟边界
k(0..1440)定义前缀聚合 `P[k] = ([0,k) 的累计车次, 累计净重)`,共 1441
个边界值,放入 2048 叶 Merkle 树(其余为确定性填充叶)。

- **发布回执校验摘要**:`digest = SHA256(域 ‖ 磅房 ‖ 日期 ‖ 版号 ‖ 树根)`,
  绑定全天分时数据与该版号。
- **时窗 [s,e) 凭证**:`P[s]`、`P[e]` 两个边界值 + 各自的 Merkle 认证路径
  (各 `log2(2048)=11` 个哈希)。**时窗合计 = P[e] − P[s]**。
- 凭证只带汇总与校验材料,材料规模 O(log 1440),与时窗宽度无关;
  空窗(`P[e]==P[s]`,合计为零)同样可出证、可复核。
- 复核为纯函数:重算两条路径得树根,与留存回执摘要比对,再核对两项
  合计之差。伪造需破解 SHA-256 原像/碰撞。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/weighhouses/{wh}/days/{day}/batches` | 整批提交并发布新版 → 回执 |
| GET | `/api/weighhouses/{wh}/days/{day}/receipts` | 已发布版回执;`?version=N` 指定,未发布版号 404 |
| GET | `/api/weighhouses/{wh}/days/{day}/window` | 时窗出证:`?start=HH:MM&end=HH:MM[&version=N]`,默认取最近已发布版 |
| POST | `/api/verify` | 复核(无状态,只用回执+时窗+凭证) |
| GET | `/health` | 健康检查 |

约定:

- `day` 为 UTC 日期 `YYYY-MM-DD`;磅单 `weighed_at` 必须带时区且落在该
  UTC 日内;`net_kg` 为非负整数公斤;`ticket_no` 批内唯一(409 冲突)。
- 时窗起止按分钟对齐(`HH:MM`,`end` 可为 `24:00`),**左闭右开**。
- 整日更正 = 同一 `(磅房, 日期)` 再提交一批,版号 +1;旧版仍可出证复核。
- 发布校验失败(重单号 409 / 越日 400 / 参数 422)整体回滚,原版照常供数。

## 发布与查询的交错语义(读写分离)

存储层读写分离:发布走单写者事务(`BEGIN IMMEDIATE`,失败整体回滚);
查询走独立只读连接(SQLite WAL 快照)。由此保证:

- **只认已发布版**:回执列表只列已提交(已发布)版本;指定未发布
  (未提交/已回滚)版号查回执或出证,一律 `404`。
- **写入暂停不挡读**:写事务挂起期间,已发布版的回执查询与时窗出证
  照常完成,不必等写入恢复;默认出证仍取最近的已发布版。
- **单次出证自洽**:一次出证的版号、摘要、车次、净重与凭证取自同一个
  读快照——哪怕新版在查询途中提交,响应也完整来自某一个已提交版本,
  复核必能通过;下一次默认出证才切换到新版。
- **发版成功即生效**:发布提交后,后续默认出证取新版;失败回滚则原版
  继续供数;已发布旧版始终可按版号出证,留存的旧回执照常复核。

## 请求示例

### 1. 发布(磅房整批提交)

```bash
curl -s -X POST http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-28/batches \
  -H 'Content-Type: application/json' -d @examples/publish_day1.json
```

响应(稽核员留存此回执):

```json
{
  "weighhouse": "weighhouse-01",
  "day": "2026-11-28",
  "version": 1,
  "digest": "1f44e23e9ff6bdc925fffa7d3a6b2a3a98c5bd5b903d6bc916488137bc6b0e60",
  "tree_root": "416b34e0b628839acfab710d85756fdab2bb46ffc5ab3ea4a890adfb6203dbb3",
  "slip_count": 6,
  "net_kg_total": 63795,
  "published_at": "2026-11-28T09:04:04+00:00"
}
```

### 2. 出证(承运方取时窗合计与凭证)

```bash
curl -s "http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-28/window?start=08:00&end=09:30"
```

响应(节选;`proof` 即凭证,含两个边界值与两条各 11 个哈希的路径):

```json
{
  "weighhouse": "weighhouse-01", "day": "2026-11-28", "version": 1,
  "digest": "1f44e23e…bc6b0e60",
  "window": {"start": "08:00", "end": "09:30", "start_minute": 480, "end_minute": 570},
  "trip_count": 2, "net_kg": 25100,
  "proof": {
    "start": {"k": 480, "trips": 1, "net_kg": 12480, "path": ["…11 个哈希…"]},
    "end":   {"k": 570, "trips": 3, "net_kg": 37580, "path": ["…11 个哈希…"]}
  }
}
```

### 3. 复核(稽核员,在线无状态端点)

```bash
curl -s -X POST http://127.0.0.1:8000/api/verify \
  -H 'Content-Type: application/json' -d '{
    "receipt": {"weighhouse": "weighhouse-01", "day": "2026-11-28",
                "version": 1,
                "digest": "1f44e23e9ff6bdc925fffa7d3a6b2a3a98c5bd5b903d6bc916488137bc6b0e60"},
    "window": {"start": "08:00", "end": "09:30"},
    "trip_count": 2, "net_kg": 25100,
    "proof": { /* 上一步响应中的 proof 对象 */ }
  }'
# => {"valid": true, "checks": {…全部 true…}, "error": null,
#     "computed": {"trip_count": 2, "net_kg": 25100}}
```

### 4. 复核(稽核员,离线 CLI,无需服务端在线)

```bash
python3 scripts/verify_proof.py --receipt receipt.json --proof window.json
# 输出逐项检查后打印 VALID / INVALID,退出码 0/1
```

`receipt.json` 为留存回执,`window.json` 为出证接口的完整响应。
`scripts/demo.py` 演示完整流程并把这两个文件写到 `examples/out/`。

### 5. 发版与查询交错(演示未发布版不可见、默认取最新已发布版)

```bash
DAY_URL=http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29

# 发布 v1 → 回执列表只有 [1],默认出证取 v1
curl -s -X POST $DAY_URL/batches -H 'Content-Type: application/json' \
  -d '{"slips":[{"ticket_no":"A-1","weighed_at":"2026-11-29T08:05:00Z","net_kg":1000}]}'
curl -s $DAY_URL/receipts                       # => versions [1]
curl -s "$DAY_URL/window?start=08:00&end=09:00" # => "version": 1

# 整日更正发布 v2 → 后续默认出证取新版;旧版按版号仍可出证复核
curl -s -X POST $DAY_URL/batches -H 'Content-Type: application/json' \
  -d '{"slips":[{"ticket_no":"A-1","weighed_at":"2026-11-29T08:05:00Z","net_kg":1000},
                {"ticket_no":"B-1","weighed_at":"2026-11-29T08:50:00Z","net_kg":700}]}'
curl -s "$DAY_URL/window?start=08:00&end=09:00"          # => "version": 2
curl -s "$DAY_URL/window?start=08:00&end=09:00&version=1" # => 仍取 v1,可复核

# 指定未发布版号:查回执、出证均 404
curl -s -o /dev/null -w '%{http_code}\n' "$DAY_URL/receipts?version=3"              # 404
curl -s -o /dev/null -w '%{http_code}\n' "$DAY_URL/window?start=08:00&end=09:00&version=3"  # 404

# 失败发布(批内重单号 → 409)整体回滚:版本仍 [1,2],默认出证仍取 v2
curl -s -o /dev/null -w '%{http_code}\n' -X POST $DAY_URL/batches \
  -H 'Content-Type: application/json' \
  -d '{"slips":[{"ticket_no":"DUP","weighed_at":"2026-11-29T09:00:00Z","net_kg":1},
                {"ticket_no":"DUP","weighed_at":"2026-11-29T09:01:00Z","net_kg":2}]}'  # 409
curl -s $DAY_URL/receipts  # => versions [1, 2]
```

`python3 scripts/demo_interleaved.py` 自动执行上述交错序列并逐项断言。

## 实测结果(本仓库交付前自测)

- `pytest`: **21/21 通过**(发布/回执、时窗合计与暴力统计交叉验证、空窗、
  零长窗、整日清零、版本更正与旧版复核、失败发布回滚、五类篡改拒验、
  参数校验、随机化 300 单 × 30 窗、离线 CLI 正反对照,以及本次新增:
  写入暂停期间读可用且未提交版不可见、未发布版号 404、出证两条查询
  之间插入提交仍取自同一快照、并发发布×查询压力下凭证全部自洽)。
- 回归验证:新增用例在修复前实现上复现了缺陷(未提交的新版出现在
  回执列表 `[1,2]` 而非 `[1]`),修复后全部通过。
- uvicorn 实跑 + curl:发布 v1 → 出证 `[08:00,09:30)` 得 2 车次 / 25100 kg
  → 在线复核 `valid:true` → 离线 CLI `VALID`;空窗 `[12:00,13:00)` 复核通过;
  更正发布 v2 后,v1 凭证仍复核通过、默认窗口返回 v2;重单号(409)与
  越日(400)发布后版本仍为 `[1,2]`。
- uvicorn 实跑 + 外部进程对同一库文件持有写事务(写入暂停):
  `GET /receipts` 0.01s 返回 `[1,2]`(未提交的外部 v3 不可见)、
  默认出证 0.02s 返回 v2、`?version=3` 返回 404,均在写入恢复前完成。
- `scripts/demo_interleaved.py` 实跑:发版与查询交错 15 项断言全部通过。
- 凭证规模实测:每条认证路径 11 个哈希(2048 叶),凭证总计 22 个哈希 +
  2 个边界值,与时窗宽度无关。

## 已知限制 / 未完成项

- 端点未加鉴权与签名:回执摘要本身自证(稽核员已留存),但回执的**交付
  渠道**真实性需另行保障(可后续加服务端签名/第三方时间戳)。
- 单机 SQLite(WAL):写由单写者连接 + 互斥锁串行化,读由每线程只读
  连接承担(WAL 快照,读写互不阻塞);未做主备/高可用。多进程部署时
  写串行化依赖 SQLite 文件锁与 `busy_timeout`,未实测。
- `:memory:` 数据库无法跨连接共享,退化为单连接 + 读写互斥(仅测试用;
  生产与 Docker 均为文件库,不受此限)。
- 时窗粒度为分钟、范围为单个 UTC 日;跨日汇总需逐日出证后自行相加。
- 凭证只证明时窗**两项合计**,不含逐车明细(设计使然);如需单车次存在性
  证明,可在同一棵树上扩展叶子级路径。
- 本沙箱无 Docker,`docker-compose.yml` 仅做静态校验(YAML 结构解析通过),
  镜像构建未实测;本地 uvicorn 全流程已实测通过。
