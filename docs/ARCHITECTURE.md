# PyEFCore 自研架构设计

> 状态：设计稿，待评审后开发
> 目标版本：0.2.0（与 0.1.x 的 Alembic 版不兼容，属重写）

---

## 1. 为什么要自研

0.1.x 打底于 Alembic，靠"叠一张流水账表"补足 EF Core 的语义。这条路有三个绕不过去的天花板：

| 问题 | 根因 | 能否在 Alembic 上修 |
|---|---|---|
| `alembic_version` 删不掉 | Alembic 的版本指针是它自己的不变量，`alembic.ini` 里的 `version_table` 键**只被 `env.py` 的 `configure()` 读取**，配置文件写了也无效 | 否 |
| 迁移编号不能是 `V1` | revision id 是 12 位哈希，`file_template` 只能改文件名，改不了 id 本身 | 部分（需传 `rev_id`，绕过 autogenerate 的默认生成） |
| 历史表语义不同 | Alembic 是"游标 + 事件流"，EF Core 是"已应用集合" | 否，只能并存两张表 |

实测证据（0.1.x 期间）：在 `alembic.ini` 里写 `version_table = __EFMigrationsHistory` 后执行 `revision --autogenerate` + `upgrade head`，库里仍然只有 `alembic_version`——该键完全不生效。

所以：**换掉执行层**，SQLAlchemy 保留（它只是方言与 DDL 生成器，不是迁移工具）。

---

## 2. 借鉴 EF Core 的哪几个零件

EF Core 迁移的分层（`Microsoft.EntityFrameworkCore.Migrations`）：

```
模型 (DbContext.Model)
   ↓  IMigrationsModelDiffer          ← 比对
模型快照 (ModelSnapshot，签入仓库)      ← 上次的模型长什么样
   ↓                                  ← 没有它就只能连库反射，无法离线
迁移操作列表 (List<MigrationOperation>)
   ↓  IMigrationsSqlGenerator          ← 翻译
SQL / 直接执行
   ↓  IHistoryRepository               ← 记录
__EFMigrationsHistory
```

三个零件值得照搬，一个零件要改造：

**① 快照（Snapshot）—— 照搬**

EF Core 每个迁移都签入一份完整模型快照，diff 时拿"当前模型"比"上一份快照"，**不连库**。这带来两个能力：离线生成迁移、空表上也能安全改名。Alembic 没有快照，只能连库反射，这是它"改名变删了再建"的根本原因。

**② 操作对象（MigrationOperation）—— 改造**

EF Core 用 C# 的 record 类型描述"要做什么"（`AddColumnOperation`、`RenameColumnOperation`…）。Python 里用 **Pydantic** 实现这一层：它们是纯数据、可校验、可序列化进迁移文件、可被 SQL 生成器消费。这是 Pydantic 唯一该出现的地方。

**③ SQL 生成器（SqlGenerator）—— 改造**

EF Core 每个数据库提供程序各写一份 `IMigrationsSqlGenerator`。本包只支持 SQLAlchemy 方言，直接复用 `CreateTable` / `AddConstraint` / `CreateIndex` 等 SQLAlchemy 构造，不自己拼字符串。

**④ 历史仓库（HistoryRepository）—— 重新设计**

见第 5 节。

---

## 2.5 表结构要素清单（迁移引擎必须覆盖的全部内容）

这一节是自研的核心。EF Core 的 diff 之所以可靠，是因为它**明确定义了"模型由哪些要素构成"**，然后逐类比较。下面把 Python 侧对应的要素列全。

### 2.5.1 数据库真正看得见的（必须 diff）

| 要素 | SQLAlchemy 表示 | 说明 |
|---|---|---|
| 表 | `Table` | 增删表 |
| 列 | `Column` | 增删列、改类型、改可空、改默认值、改注释 |
| 主键 | `PrimaryKeyConstraint` | 含复合主键；主键变更 = 重建约束 |
| 外键 | `ForeignKeyConstraint` | 列、被引用表与列、`ondelete`、`onupdate`、约束名 |
| 唯一约束 | `UniqueConstraint` | 单列与多列组合 |
| CHECK 约束 | `CheckConstraint` | 表达式文本 + 约束名 |
| 索引 | `Index` | 列顺序、是否唯一、部分索引条件 |
| 表/列注释 | `comment=` | PostgreSQL 原生支持，SQLite 忽略 |

#### 类型的比较：先过方言等价判定

快照里存的是**类型字符串**，而字符串是按「生成快照时那个方言」渲染的。
同一个模型在 PostgreSQL 下写出 `TIMESTAMP WITH TIME ZONE`、`BYTEA`，
在 SQLite 下写出 `DATETIME`、`BLOB` —— 直接比字符串就会把方言差异报成结构变化，
进而生成改坏类型的迁移。

所以 `ModelDiffer` 比类型时走 `model/type_equiv.py` 的 `is_equivalent`，不裸比 `!=`：

1. 把两边的类型字符串还原成 SQLAlchemy 类型对象
2. 各在 PostgreSQL / SQL Server / SQLite 三个方言下渲染，取**渲染集合**
3. **集合相交即等价**

| 判定 | 结果 |
|---|---|
| `TIMESTAMP WITH TIME ZONE` ↔ `DATETIME` / `TIMESTAMP` / `DATETIME2` | 等价（时间族） |
| `BYTEA` ↔ `BLOB` ↔ `VARBINARY(MAX)` | 等价（二进制族） |
| `VARCHAR(16)` ↔ `VARCHAR(32)` | **不等价**，必须报 |
| `INTEGER` ↔ `BIGINT` | **不等价**，必须报 |
| `NUMERIC(10, 2)` ↔ `NUMERIC(10, 4)` | **不等价**，必须报 |
| 还原不出来的字符串（自定义类型、带 collation） | 退化为严格字符串比较 |

**为什么不规范化成某个基准字符串**：没有中立方言。SQLite 把 `BLOB` 与 `VARBINARY`
都当亲和类型，PostgreSQL 没有 `BLOB`，SQL Server 的 `TIMESTAMP` 是行版本号而不是时间戳。
选谁做基准都会在别的方言上出错；集合相交对任意方言对都成立。

**宽度类差异不并入「同类」**：`INTEGER` 与 `BIGINT` 都能解析成整数类型，但宽度不同
是真实的结构变化，必须生成迁移 —— 误报只是多一条日志，漏报会丢数据。

### 2.5.2 数据库看不见的（**必须忽略**）

| 要素 | 为什么忽略 |
|---|---|
| `relationship()` 导航属性 | **纯内存对象图**，不产生任何 DDL。它表达"查询时怎么连"，不是"表怎么建"。改导航属性不需要迁移。 |
| `back_populates` / `backref` | 同上，双向引用只是 Python 侧的便利。 |
| `lazy=` / `eager loading` 策略 | 运行时查询行为。 |
| `Mapped[...]` 的类型注解 | 只是给类型检查器和 `mapped_column` 推导用的提示，真实类型在 `Column.type` 上。 |
| `__repr__` / 业务方法 / 属性 | 与数据库无关。 |

这一点 EF Core 完全一致：它的 `ModelSnapshot` 记录实体类型、属性、键、索引、外键，但**不记录导航属性**——导航属性只影响查询，不影响 schema。

**这是 Python 侧最容易踩的坑**：新手会以为"加了 `relationship` 就要生成迁移"。正确行为是：`add` 之后发现没有 schema 变化，直接提示"模型与快照一致，无需生成迁移"。

### 2.5.3 命名问题：一个必须先解决的前提

实测（SQLAlchemy 2.1.9）：

```
无 naming_convention:
    唯一约束名 = None
    外键约束名 = None
    主键名     = None
    CHECK 名   = 只有显式给了 name 才有

有 naming_convention:
    UQ = uq_u_email
    FK = fk_c_p_id_p
    PK = pk_u
    CK = ck_u_age_pos
```

**没有名字的约束无法做迁移**，两个原因：

1. **diff 认不出"同一个约束"**。两次运行都读到 `None`，无法判断库里那个无名外键是不是模型里这个无名外键，只能全部删掉重建。
2. **`ALTER TABLE ADD CONSTRAINT` 语法要求给名字**。PostgreSQL 无名约束会由数据库自动编 `t_c_p_id_fkey` 这种名字，模型侧永远猜不到，于是每次都判定"多了个约束"。

EF Core 的对策是：约束名由约定（convention）确定性地生成，从不靠数据库自动命名。

本包的对策：**`pyefcore init` 生成配置时写入一套默认 `naming_convention`，并在 `add` 时校验**。

```python
DEFAULT_NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
```

检测到 `MetaData.naming_convention` 是默认空值时，`add` **不静默继续**，而是明确报错并给出可直接粘贴的修法：

```
模型里的约束没有名字，无法生成可靠的迁移。

  MetaData()
  改成
  MetaData(naming_convention=pyefcore.DEFAULT_NAMING_CONVENTION)

原因：无名约束在两次比对之间无法识别为同一个，
      会导致每次 add 都把外键/唯一约束删掉重建。
```

### 2.5.4 关联表（多对多）

实测：`relationship(secondary="book_tag")` 里那个 `secondary` 字符串，**不会自动把表加进 `MetaData`**——除非 mapper 已经 configure 过。而快照是从 `MetaData` 抽的，抽不到就等于这张表不存在，diff 会生成"删除 book_tag"。

处理方式：

- 抽快照前先 `sqlalchemy.orm.configure_mappers()`，让所有 `secondary` 表落到 `MetaData`
- 兜底：若 `secondary` 指向的表不在 `MetaData` 中，明确报错而不是静默忽略

### 2.5.5 每种字段变更对应的 DDL

| 变更 | PostgreSQL | SQLite |
|---|---|---|
| 加列（可空/有默认） | `ADD COLUMN` | `ADD COLUMN` |
| 加列（`NOT NULL` 无默认，表非空） | 需先填默认值，否则报错 | 同 |
| 删列 | `DROP COLUMN` | 3.35+ 原生；否则重建表 |
| 改类型 | `ALTER COLUMN ... TYPE ... USING ...` | 重建表 |
| 改可空 | `ALTER COLUMN ... SET/DROP NOT NULL` | 重建表 |
| 改默认值 | `ALTER COLUMN ... SET DEFAULT` | 重建表 |
| 改列名 | `RENAME COLUMN`（带 `COLUMN` 可选） | `RENAME COLUMN`（3.25+） |
| 改表名 | `RENAME TO` | `RENAME TO` |
| 加外键 | `ADD CONSTRAINT` | 重建表 |
| 删外键 | `DROP CONSTRAINT` | 重建表 |
| 加唯一约束 | `ADD CONSTRAINT` | 重建表（或建唯一索引） |
| 改 CHECK | `DROP` + `ADD CONSTRAINT` | 重建表 |
| 加索引 | `CREATE INDEX` | 同 |
| 删索引 | `DROP INDEX` | 同 |

**加 `NOT NULL` 列的坑**：表里已有数据时，`ADD COLUMN x NOT NULL` 必然失败。EF Core 的做法是自动补一个默认值。本包照做：模型里给了 `default` 就用，没给就退化为"可空"，并在 `add` 时打印说明，**不静默生成一条跑不通的迁移**。

---

## 3. 为什么不直接用 SQLModel

| 维度 | SQLModel | 本方案 |
|---|---|---|
| 模型层 | 一个类同时当 ORM 实体 / API DTO / 校验器 | 只用 SQLAlchemy 2.0 声明式，职责单一 |
| 迁移 | **不做**，照样要配 Alembic | 自己实现，`Add-Migration` / `Update-Database` 语义 |
| Pydantic 用在哪 | 模型类本身 | 迁移操作对象（真正需要序列化+校验的地方） |
| 冲突 | `id` 在 DTO 里可写、在实体里只读，靠 `sa_column=` 绕 | 不存在，各层分开 |

结论：**不引入 SQLModel**。Pydantic 用在操作对象上，模型层保持 SQLAlchemy。

---

## 4. 模块划分

```
pyefcore/
├── model/
│   ├── snapshot.py      模型快照：从 MetaData 抽取可比较的结构，JSON 序列化
│   ├── type_equiv.py    跨方言类型等价判定（TIMESTAMP↔DATETIME、BYTEA↔BLOB）
│   └── diff.py          ModelDiffer：两份快照 → 操作列表
├── ops/
│   ├── base.py          MigrationOperation 基类（Pydantic）
│   ├── table.py         CreateTable / DropTable / RenameTable
│   ├── column.py        AddColumn / DropColumn / AlterColumn / RenameColumn
│   └── index.py         CreateIndex / DropIndex
├── sql/
│   ├── generator.py     操作列表 → SQLAlchemy 可执行对象
│   └── dialect.py       方言差异（SQLite 重建表、PostgreSQL 原生 ALTER）
├── history/
│   └── repository.py    历史表读写（EF Core 兼容结构）
├── script/
│   ├── writer.py        操作列表 → 迁移脚本文件
│   └── loader.py        迁移脚本 → 操作列表（执行用）
└── cli.py               命令入口
```

**不保留的部分**：`renames.py`（664 行）。它存在的前提是 Alembic autogenerate 认不出改名。有了快照和对象 diff，改名是一等公民，整套启发式改写逻辑可以删掉。这是自研最直接的收益。

---

## 5. 历史表设计（重新设计）

### 5.1 主表：列结构与 EF Core 一致

> **0.3.0 起表名默认 `__PyEFMigrationsHistory`**（0.2.x 是 `__EFMigrationsHistory`）。
> 列结构一字未改 —— 只是不想和 EF Core 抢同一个表名：同库共存时，
> 两边本应各记各的迁移。想共用一张表就配置 `history_table = "__EFMigrationsHistory"`。

```sql
CREATE TABLE "__PyEFMigrationsHistory" (
    "MigrationId"    VARCHAR(150) NOT NULL,
    "ProductVersion" VARCHAR(32)  NOT NULL,
    CONSTRAINT "PK___PyEFMigrationsHistory" PRIMARY KEY ("MigrationId")
);
```

一行 = 一条**已应用**的迁移。回滚 = `DELETE` 该行。没有 `direction`、没有 `duration_ms`、没有 `id` 自增列——这些不是 EF Core 的语义。

### 5.2 可选的扩展表

需要"哪条慢、被回滚过几次、哪台机器"时，开 `history_extended = true`，额外维护：

```sql
CREATE TABLE "__PyEFCoreHistoryLog" (
    id          BIGINT       PRIMARY KEY AUTOINCREMENT,
    migration_id VARCHAR(150) NOT NULL,
    direction   VARCHAR(8)   NOT NULL,   -- up / down
    duration_ms INTEGER      NOT NULL,
    applied_at  TIMESTAMP    NOT NULL,
    host        VARCHAR(64)  NOT NULL
);
```

主表保持 EF Core 兼容（EF 工具能读），扩展表记流水。两张表分工明确，不会互相污染。

### 5.3 可配置项（`pyefcore.toml`）

| 键 | 默认 | 说明 |
|---|---|---|
| `history_table` | `__PyEFMigrationsHistory` | 表名（0.3.0 起带本包前缀） |
| `history_schema` | 空 | PostgreSQL 下指定 schema |
| `migration_id_column` | `MigrationId` | 列名，想改 `Id` 就改这里 |
| `product_version_column` | `ProductVersion` | 同上 |
| `revision_style` | `v` | `v` / `hash` / `timestamp` |

> `history_extended` / `drop_version_table` 是 0.1.x 的键，0.2.0 已删除 ——
> 历史表是状态集合，没有流水账可开，留着就是"写了却不读"的死键。

**这套配置必须真的被读**。0.1.x 的教训：`init` 写了 `_history_table` 却没人读，改了不生效还不报错。

---

## 6. EF Core 设计 → Python 实现映射表

这一节是开发的直接依据：左边是 EF Core 的概念与决策，右边是 Python 的落地方式。**借鉴设计，不搬代码。**

### 6.1 核心概念映射

| EF Core | 本包 | 关键差异 |
|---|---|---|
| `DbContext.Model` | SQLAlchemy `MetaData` | 已经是现成的、成熟的模型容器，直接用 |
| `IMigrationsModelDiffer` | `model/diff.py: ModelDiffer` | 纯函数：两份快照 → 操作列表，无状态 |
| `ModelSnapshot`（C# 类） | `snapshot.json` | 用 JSON 而非代码，可 diff、可手改、不依赖类结构 |
| `MigrationOperation`（record） | Pydantic 模型 | 可校验、可序列化、可版本化 |
| `Migration`（含 `Up`/`Down`） | 迁移脚本里的 `upgrade()` / `downgrade()` | 返回操作列表的普通函数 |
| `IMigrationsSqlGenerator` | `sql/generator.py` | 一个 `Dialect` 对象决定方言差异 |
| `IHistoryRepository` | `store/repository.py` | 表名/列名全可配 |
| `IMigrator` | `engine.py: upgrade/downgrade` | 逐条应用 + 逐条记录 |
| `MigrationBuilder`（Fluent API） | 操作对象列表 | Python 不需要泛型链式语法 |
| `MigrationAssembly` | 脚本目录 `migrations/versions/` | 约定优于配置，路径可改 |

### 6.2 EF Core 的关键决策 → 本包怎么落

**决策 1：快照签入仓库，diff 不连库**

EF Core 把 `*ModelSnapshot.cs` 签进 Git，`Add-Migration` 只比"当前模型 vs 快照"。这让迁移生成完全离线。

本包做法：
- 快照写在 `migrations/snapshot.json`，跟脚本一起签入
- `add` 时：读快照 → 抽当前 `MetaData` → diff → 写新脚本 + 更新快照
- **不连库**。第一次 `add`（无快照）视为"从空库建全部表"

好处直接可见：0.1.x 里"`add` 必须先 `update`，否则报 `Target database is not up to date`"这个坑，自研后**根本不存在**。

**决策 2：约束名由约定生成，从不依赖数据库自动命名**

EF Core 的 `RelationalModel` 保证每个约束都有确定性名字。

本包做法：`pyefcore init` 写入 `DEFAULT_NAMING_CONVENTION`（见 2.5.3），`add` 时校验 `MetaData.naming_convention` 非空。无名约束直接报错，不给"看起来能跑但每次重建约束"的假象。

**决策 3：迁移 DDL 与历史记录同一事务**

EF Core 的 `IMigrator.Migrate` 把两者放在一个事务里，失败则全回滚。

本包做法：
```python
with engine.begin() as conn:
    dialect.apply(conn, ops)
    repository.insert(conn, revision, version)
```
0.1.x 因 Alembic 自管事务做不到这点，只能事后告知"可能没记上"。自研后该窗口消失。

**决策 4：迁移 ID 单调有序**

EF Core 用 `yyyyMMddHHmmss_Name`，保证按字符串排序即时间顺序。

本包做法：`V1`、`V2` 天然有序（数字补零到固定宽度则是 `V01`；用 `V1..V9` 后直接 `V10` 会导致字符串排序错乱，**所以内部按解析后的整数排序，不按字符串排**）。这是必须显式处理的细节。

**决策 5：`Remove-Migration` 只在未应用时允许**

EF Core 的 `Remove-Migration` 检查数据库，已应用就拒绝。

本包照搬：`remove` 读历史表，`revision in applied` 则报错并提示先 `update --to <上一版>`。0.1.x 已有的行为，保留。

**决策 6：迁移脚本是自包含的，不引用模型**

EF Core 的迁移文件里是硬编码的字面量，模型后续怎么改都不影响老迁移能否重放。

本包做法：迁移脚本只 import `pyefcore.ops`，**绝不 import 用户模型**。这条必须写进规范——一旦脚本 import 了模型，模型演进后老迁移就跑不动了。

### 6.3 不照搬的部分及理由

| EF Core 机制 | 不照搬的理由 |
|---|---|
| DI 容器（`IServiceCollection`） | Python 没有强约束的 DI；模块级函数 + 一个 `Dialect` 对象足够，过度抽象反而难上手 |
| `Expression` 树 | C# 用它表达查询；Python 不需要，快照是纯数据 |
| 泛型 `MigrationBuilder.AddColumn<T>` | Python 没有泛型语法糖，直接传类型对象更清楚 |
| 每个 provider 一个 NuGet 包 | 只支持两种库，一个 `Dialect` 子类就够 |
| `DesignTimeServices` 启动流程 | C# 的编译期发现机制；Python 直接 import |
| 值转换器（`ValueConverter`） | SQLAlchemy 的 `TypeDecorator` 已覆盖，且更通用 |

### 6.4 从 EF Core 学到的三个"反直觉"约束

这三条是 EF Core 用血换来的，直接采纳：

1. **快照必须包含"全部"模型，不能只存增量**。只存增量的话，两次迁移之间模型改了什么就丢失了，diff 会漂移。
2. **diff 必须能识别"改名"而不是"删+建"**。EF Core 靠快照里列的身份信息做到。本包在快照里给每列存一个稳定标识（表名+列名的组合键），diff 时先按标识匹配，匹配不上的才判定为增删。改名则通过 `renames` 声明或显式 `RenameColumn` 操作表达。
3. **`down` 必须真的可执行**。EF Core 生成迁移时同时生成 `Down`，且要求它能把 `Up` 完整撤销。本包同样强制：`downgrade()` 不能为空（除非显式声明 `irreversible = True`）。

---

## 7. 迁移编号

`revision_style = v`（默认）：`V1`、`V2`、`V3`……

- 序号 = 现有迁移数 + 1，从脚本目录统计
- 冲突检测：若 `V3` 已存在（多分支并行开发），报错并提示手动指定 `--id V3_fix`，**不静默递增**

`hash`：12 位十六进制，等同 Alembic 行为，供老项目延续。
`timestamp`：`20261222113000`，等同 EF Core。

编号即历史表主键，删除后不复用。

---

## 7. 命令

对齐 `dotnet ef`，同时保留 Python 社区习惯：

| 本包 | dotnet ef | 说明 |
|---|---|---|
| `pyefcore add V1` | `Add-Migration V1` | 生成迁移 + 快照 |
| `pyefcore update` | `Update-Database` | 应用全部待应用迁移 |
| `pyefcore update --to V2` | `Update-Database V2` | 前进或回退到指定版本 |
| `pyefcore remove` | `Remove-Migration` | 删最新一条（已应用则拒绝） |
| `pyefcore list` | `migrations list` | 列出全部及状态 |
| `pyefcore script` | `migrations script` | 导出 SQL，不连库 |
| `pyefcore status` | — | 当前版本 / 待应用数 |
| `pyefcore history` | — | 流水（需 `history_extended`） |

`upgrade` / `downgrade` 保留为 `update` 的别名。

---

## 8. 执行流程（`update`）

```
1. 读历史表 → 已应用集合 applied
2. 扫描脚本目录 → 全部迁移，按编号排序
3. pending = 全部 - applied
4. for each m in pending:
     a. 加载 m 的操作列表
     b. 生成 SQL（按方言）
     c. 开事务：执行 SQL + INSERT 历史行
     d. 失败则整条回滚，不写历史
5. 结束
```

**关键**：迁移 DDL 与历史行**在同一个事务里**。0.1.x 做不到这点（Alembic 用自己的事务，历史另开连接），只能事后告知"可能没记上"。自研后这个窗口消失。

---

## 9. 方言策略

只支持 SQLite 与 PostgreSQL，与 0.1.x 一致。

| 操作 | SQLite | PostgreSQL |
|---|---|---|
| 加列 | `ALTER TABLE ADD COLUMN` | 同 |
| 删列 | 重建表（3.35+ 可直接 DROP COLUMN） | `ALTER TABLE DROP COLUMN` |
| 改列类型 | 重建表 | `ALTER TABLE ALTER COLUMN TYPE` |
| 改列名 | `ALTER TABLE RENAME COLUMN`（3.25+） | 同 |
| 改表名 | `ALTER TABLE RENAME TO` | `ALTER TABLE RENAME TO` |
| 加约束 | 重建表 | `ALTER TABLE ADD CONSTRAINT` |

SQLite 的重建表流程：建新表 → 复制数据 → 删旧表 → 改名 → 重建索引。这是 SQLite 官方推荐做法，SQLAlchemy 的 batch 也是同一思路，但由我们控制，可以保证不丢数据且能离线生成 SQL。

---

## 10. 验证计划

每个模块先写测试再实现，最后跑真实数据库。

| 阶段 | 验证内容 | 通过标准 |
|---|---|---|
| 快照 | `MetaData` → 快照 → JSON → 还原 | 往返后结构完全一致 |
| Diff | 两份快照的差异 | 加表/删表/加列/改类型/改名各自产出正确操作 |
| 生成器 | 操作 → SQL | SQLite 与 PostgreSQL 下 SQL 均正确 |
| 历史 | 写入/读取/删除 | 与 EF Core 结构一致，可被直接 SQL 查询 |
| 端到端（SQLite） | 建表 → 加列 → 改名 → 回退 | 数据全程保留 |
| 端到端（PostgreSQL） | 同上，跑真实实例 | 数据全程保留，DDL 为原生 ALTER |

PostgreSQL 集成测试沿用现有约定：`PYEFCORE_TEST_PG_URL` 环境变量，未设置则跳过。

---

## 11. 与 0.1.x 的关系：不做兼容

**0.2.0 是重写，不提供任何历史数据兼容。** 这条是明确决策，不是遗漏：

- 不读旧历史表 `__pyefcore_history`
- 不从 `alembic_version` 补录已应用记录
- 不提供 `import` 老 Alembic 脚本的能力
- 不自动清理旧表（用户自己决定删不删）

理由：0.1.x 的历史表是"事件流水账"，0.2.0 是"已应用集合"，两者语义不同。硬做转换会得到一个既不是 EF Core 也不是 Alembic 的中间态，比不做更糟。

用户升级到 0.2.0 后：历史表从空开始，第一次 `update` 会把当前模型与空快照比对，**生成一份"建全部表"的迁移**。对已有库来说这意味着表已存在，需要用户自己判断是 `stamp`（标记为已应用）还是手工处理。

所以要提供 `pyefcore stamp <版本>`：只写历史行，不执行 DDL。这是唯一需要的过渡工具，且它本身是通用能力，不是"兼容层"。

**README 必须显著标注这是破坏性升级。**

---

## 12. 开发顺序（每步可独立验收）

严格自底向上，**每一步测试全绿才进下一步**。不允许"先搭架子后面补"。

| 步骤 | 产出 | 验收标准 | 依赖 |
|---|---|---|---|
| 1 | `ops/` 操作对象 | 每个操作能构造、能序列化为 JSON、能反序列化回来；非法输入报错清楚 | 无 |
| 2 | `model/snapshot.py` | `MetaData` → 快照 → JSON → 快照，往返后**逐字段相等** | 1 |
| 3 | `model/diff.py` | 加表/删表/加列/删列/改类型/改可空/加外键/加索引，各自产出正确的操作列表；无变化时返回空列表；**跨方言同名类型（`TIMESTAMP WITH TIME ZONE` ↔ `DATETIME`、`BYTEA` ↔ `BLOB`）不产生操作** | 2 |
| 4 | `store/repository.py` | 建表/插入/查询/删除；表结构与 EF Core 一致（2 列，MigrationId 主键） | 1 |
| 5 | `sql/generator.py` | 操作 → SQL 文本，SQLite 与 PostgreSQL 双方言正确；约束名带引号 | 1 |
| 6 | `sql/dialect.py` | SQLite 重建表流程；PostgreSQL 原生 ALTER | 5 |
| 7 | `script/` | 写脚本 + 读脚本；脚本不 import 用户模型 | 1 |
| 8 | `engine.py` 重写 | 逐条应用，DDL 与历史同事务 | 4,6,7 |
| 9 | `cli.py` 重写 | `add V1` / `update` / `list` / `status` / `script` 全部可用 | 8 |
| 10 | 端到端 | SQLite 与真实 PostgreSQL 各跑一遍完整流程 | 全部 |

### 各步骤的具体验收命令

**步骤 2（快照往返）**
```python
snap1 = Snapshot.from_metadata(Base.metadata)
assert Snapshot.from_dict(snap1.to_dict()) == snap1
```

**步骤 3（diff）**
```python
differ = ModelDiffer()
assert differ.compare(snap_empty, snap_v1) == [CreateTable(...)]
assert differ.compare(snap_v1, snap_v1) == []          # 无变化
assert differ.compare(snap_v1, snap_v2) == [AddColumn(...)]
```

**步骤 8（事务原子性）**——这条最关键：
```python
# 迁移中途失败时，历史表里不能留下这一条
with pytest.raises(Exception):
    engine.upgrade(project, url, target="head")
assert repository.applied(conn) == []   # 一行都不该有
```

**步骤 10（端到端）**
```bash
# SQLite
pyefcore add V1      # 建 author/book 两表
pyefcore update
pyefcore add V2      # 加一列
pyefcore update
pyefcore update --to V1   # 回退，数据保留
```

---

## 13. 回归保护：0.1.x 的资产怎么处理

自研不等于全丢。以下能力必须原样保留：

| 能力 | 0.1.x 位置 | 0.2.0 归属 |
|---|---|---|
| 方言与驱动映射 | `drivers.py` | 保留，逻辑不变 |
| URL 归一化与缺驱动提示 | `drivers.sync_url` | 保留 |
| 缺驱动可操作提示 | `drivers.missing_driver` | 保留 |
| 历史表不参与 diff | `history.exclude_from_autogenerate` | 不再需要（快照天然不含历史表） |
| 开发时的独立库名 | `PYEFCORE_TEST_PG_URL` | 保留 |
| 只支持两种方言的声明 | `SUPPORTED_DIALECTS` | 保留 |

`renames.py`（664 行）**删除**——它的存在前提是 Alembic autogenerate 认不出改名，有了快照和显式 `RenameColumn` 操作后不再需要。

---

## 14. 待确认

1. ~~是否保留 `import` 老 Alembic 脚本的能力~~ —— **已定：不做兼容**
2. `history_extended` 默认开还是关（开了更接近 0.1.x 体验，关了更像 EF Core）
3. 包名是否继续叫 `pyefcore`（语义已变，但改名会丢掉已有下载）
4. 0.2.0 是原地重写还是新开一个包（原地重写会让老用户升级后脚本失效）
