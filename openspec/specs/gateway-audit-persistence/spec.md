# gateway-audit-persistence Specification

## Purpose

定义审计台账在 PostgreSQL 上的持久化语义：写入原子、幂等、失败可分类降级，读取可流式、
可续验、可聚合。链的算法与列集合不在本能力内定义，由 `gateway-audit-api` 与既有决策台账约束。

## Requirements

### Requirement: 台账写入的单事务原子性

`PgAuditBackend.insert` MUST 在同一个事务内完成「取当前链尾 → 计算 `row_hash` → 插入一行」，
并在该事务内持有 `pg_advisory_xact_lock`，使多个网关副本的写入串行化（D149/D154）。

#### Scenario: 两个副本同时写入

- **WHEN** 两个网关进程在同一毫秒各自提交一条台账
- **THEN** 两条记录按事务获得锁的顺序落库，后一条的 `prev_hash` 等于前一条的 `row_hash`，
  且库中不出现两条 `prev_hash` 相同的记录

#### Scenario: 事务失败不留下半条记录

- **WHEN** 插入过程中连接中断
- **THEN** 该事务回滚，库中既没有新行，也没有被推进的链尾

### Requirement: 重复投递的幂等

同一 `request_id` 的第二次写入 MUST NOT 产生第二行；后端 MUST 用
`ON CONFLICT (request_id) DO NOTHING RETURNING id` 实现，并在冲突时回填已存在的行号（D155/D156）。

#### Scenario: 队列重投同一条账

- **WHEN** worker 把同一条消息投递两次
- **THEN** 第一次返回新行号，第二次返回空结果，库中仍只有一行，且 `verify_chain` 的 `checked`
  只增加一次

#### Scenario: 空 request_id 不参与幂等

- **WHEN** 一条记录的 `request_id` 为空串
- **THEN** 它可以写入多行，唯一索引对其不生效（`WHERE request_id <> ''`）

### Requirement: 失败分类决定降级还是抛出

后端 MUST 把写入失败分成三类：连接/超时/池耗尽 → 抛可降级的 `AuditWriteError`；
唯一冲突 → 视为已入链；SQL 语法、类型、权限错误 → 直接抛 `AuditWriteError` 且不降级（D159）。

#### Scenario: 库连不上时降级

- **WHEN** `insert` 遇到连接失败、语句超时或池获取超时
- **THEN** `AuditLog` 按「队列 → 本地待补」降级，请求照常返回，审计号为 0

#### Scenario: SQL 写错不被降级掩盖

- **WHEN** 后端抛出未分类的编程错误（如列名不存在）
- **THEN** 该错误向上传播为 `AuditWriteError` 并写入日志，不被三级降级吞掉

### Requirement: 读写连接的超时预算分离

写路径 MUST 使用语句超时 5 秒与池获取超时 1 秒；读路径（导出、验链、汇总）MUST 使用独立连接
与 60 秒语句超时（D151/D166/D167）。

#### Scenario: 大导出不被写超时掐断

- **WHEN** 导出一次跨越十万行的台账
- **THEN** 读取在 60 秒预算内完成，不因 5 秒写超时而中断

#### Scenario: 池耗尽时快速降级

- **WHEN** 五个写连接全部占用且等待超过 1 秒
- **THEN** 该次写入降级，请求不无限阻塞

### Requirement: 流式读取与断点续验

`AuditBackend` MUST 提供 `iter_rows(after_id=...)` 与 `find_by_request_id`；`verify_chain` MUST
逐行消费并只保留上一行哈希，且支持 `after_id` 左开的续验（D161/D163/D165）。

#### Scenario: 百万行台账的验链

- **WHEN** 对一百二十万行执行验链
- **THEN** 进程常驻内存不随行数增长，结论的 `checked` 等于实际读到的行数

#### Scenario: 分段续验

- **WHEN** 第一次以 `after_id=0` 验到第 10 万行，第二次以 `after_id=100000` 继续
- **THEN** 第二次从第 100001 行开始，两段结论拼接后与一次全量验链一致

### Requirement: 用量汇总下推为 SQL 聚合

`aggregate_usage` MUST 在 PG 后端下推为单条 `SELECT ... GROUP BY` 聚合，返回
`requests`、`prompt_tokens`、`completion_tokens`、`cost_micros` 四个整数（D164）。

#### Scenario: 汇总结果与内存口径一致

- **WHEN** 同一批记录分别经内存后端与 PG 后端汇总
- **THEN** 四个字段的数值完全相等

### Requirement: 装配开关与池的释放

`PG_DSN` 非空时 MUST 装配 PG 后端并创建连接池，为空时 MUST 保持内存后端；应用关闭时 MUST
由 lifespan 关闭连接池（D169）。

#### Scenario: 未配置时不连库

- **WHEN** `PG_DSN` 为空
- **THEN** 不创建连接池、不尝试连接，台账使用内存后端

#### Scenario: 关闭时释放池

- **WHEN** 应用收到关闭信号
- **THEN** 连接池被关闭，后台重放任务先被取消
