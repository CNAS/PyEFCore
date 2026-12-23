# PyEFCore

**EF Core Migrations 的语义，搬到 Python。** 迁移比对、脚本生成、执行、历史记录全部自研，不依赖 Alembic。

命名参照 [PySignalR](https://pypi.org/project/pysignalr/)：把 .NET 生态里成熟的概念带到 Python，`Py` 前缀。此处带过来的是 **EF Core Migrations 的语义**：一次迁移在库里留一行记录，逐条应用、逐条可查。

> ## ⚠️ 0.3.0 是破坏性升级，历史表默认名变了
>
> 历史表默认名从 `__EFMigrationsHistory` 改为 **`__PyEFMigrationsHistory`**。
>
> **为什么要改**：`__EFMigrationsHistory` 是 EF Core 的默认表名。同一个库如果既有 EF Core 项目又有本包，两边会读写同一张表、互相覆盖对方的迁移记录。改成带本包前缀的名字，两边各记各的。
>
> **列结构完全没变**，仍是 `MigrationId`（主键）+ `ProductVersion` 两列。想和 EF Core 共用一张表就显式配置：
>
> ```toml
> [pyefcore]
> history_table = "__EFMigrationsHistory"
> ```
>
> **从 0.2.x 升级必做一步**，否则新表名是空的，`update` 会重跑全部迁移并撞上"表已存在"：
>
> ```bash
> pyefcore stamp --to <你当前已应用的最新版本>   # 只写新历史表，不执行 DDL
> pyefcore update                               # 验证：没有需要应用的迁移
> ```
>
> `stamp` 之后旧的 `__EFMigrationsHistory` 会留在库里（不会被自动删）。确认无误后手工 `DROP TABLE "__EFMigrationsHistory"`，或者用 `--recreate` 重建时它会被一并清掉。

> ## ⚠️ 0.2.0 是破坏性升级，与 0.1.x 不兼容
>
> 0.1.x 建在 Alembic 之上，只是它的包装层；0.2.0 是重写，**不再依赖 Alembic**。
>
> | | 0.1.x | 0.2.0 |
> |---|---|---|
> | 迁移比对 | Alembic autogenerate（**连库反射**） | 自己的快照 diff（**不连库**） |
> | 历史表 | `__pyefcore_history`（流水账：方向、耗时、主机） | `__EFMigrationsHistory`（状态集合，一次迁移一行） |
> | 回退记录 | 追加一条 down 事件 | 删掉那一行 |
> | DDL 与历史 | **两个事务**，存在"迁移生效但没记上"的窗口 | **同一个事务**，同生共死 |
> | 改名保数据 | `renames.py` 启发式猜测（664 行） | 快照里的显式 `RenameColumn` 操作 |
> | 依赖 | `alembic` + `sqlalchemy` | `sqlalchemy` + `pydantic` |
>
> 升级到 0.2.0 后：
>
> - 旧历史表 `__pyefcore_history` **不会被读取，也不会被自动删除**
> - 0.1.x 生成的 Alembic 迁移脚本**不能**被 0.2.0 执行
> - 已有数据库需要 `pyefcore stamp --to <版本>` 把当前结构标记为已应用，否则第一次 `update` 会试图重新建表
>
> 迁移路径见下方 [从 0.1.x 升级](#从-01x-升级)。

> ## 0.3.5：仅为补齐本文档
>
> **包内代码与 `0.3.4` 完全相同**，只改了本 README。`0.3.4` 发布时 tag 打在补写变更说明之前，
> 导致 PyPI 项目页面上的描述停留在 `0.3.3`。PyPI 的包元数据发布后不可覆盖，
> 因此重发一个补丁版本把 README 带上。
>
> 从 `0.3.4` 升级无需任何改动；仍在 `0.3.3` 或更早的，直接装这个版本即可，代码层面的变更见下一条。

> ## 0.3.4：类型比对不再被方言写法骗
>
> 快照里的类型是**按生成时方言渲染的字符串**（PostgreSQL 下 `TIMESTAMP WITH TIME ZONE`、`BYTEA`），
> 校验时又用 SQLite 方言重新渲染成 `DATETIME`、`BLOB`，然后裸字符串比较 —— 同一个类型的两种方言写法被判成结构变化。
> 典型症状是 `--check` 报出一堆「类型 `DATETIME` → `TIMESTAMP WITH TIME ZONE`」，实际库结构是对的。
>
> 现在 `model/type_equiv.py` 把两边类型文本还原成 SQLAlchemy 类型对象，再按 SQLite / PostgreSQL / MSSQL 三种方言各渲染一遍，
> **渲染集合有交集即判等价**；时间类另加语义族标签（`DATETIME` 与 `TIMESTAMP` 文本不同但同义）。
> 宽度类（`INTEGER`/`BIGINT`、`VARCHAR(16)`/`VARCHAR(32)`、`NUMERIC` 精度）**不并入同类**，照常报出 ——
> 误报只多一条日志，漏报会丢数据。还原不出的字符串（自定义类型、带 collation）退化为严格比较。
>
> 无需改模型、无需改迁移脚本。

> ## 0.3.3：两个会让结构悄悄变错的修复
>
> **SQLite 新建表时不再丢唯一约束与索引。** 同一条迁移里先 `CreateTable` 再 `AddUniqueConstraint` / `CreateIndex` 时，
> SQLite 方言会把这张表判成"要重建"，而重建在 `before` 快照里找不到旧表，直接返回空 ——
> **建表语句出来了，约束和索引被静默吞掉，迁移还报成功**。现在新建的表由一条路径一次建全（列 + 主键 + 约束），索引随后补上。
> PostgreSQL 侧一直是三条语句，两边终于一致。
>
> **`BYTEA` 现在认得出，按方言各自渲染。** 内置类型表原来只有 `BLOB` 没有 `BYTEA`。
> 迁移快照按 PostgreSQL 渲染成 `BYTEA`，SQLite 重放同一份脚本时认不出，原样照抄 ——
> SQLite 对 `BYTEA` 取 NUMERIC 亲和性（既不匹配 `BLOB` 也不匹配 `TEXT`），二进制列变成"数字列"。
> 现在 `BYTEA` 与 `BLOB` 指向同一个 `LargeBinary`：PostgreSQL 仍渲染 `BYTEA`，SQLite 渲染 `BLOB`。
>
> **已有 SQLite 库需要修一次**：如果某个二进制列是按旧逻辑建的，它的表定义里写的是 `BYTEA`。
> 用 `--recreate` 重建，或按 §「类型」里给出的重建流程改一次。`--check` 报 `类型→BLOB` 就是这类残留。
>
> 无需改模型、无需改迁移脚本。

> ## 0.3.2：自定义列类型可注册
>
> 新增 `register_type()` / `unregister_type()` / `registered_types()`，让 `type_class()` 能认出业务自定义类型（如 `VECTOR(128)`）。
>
> ```python
> from pyefcore.sql.generator import register_type
> from myapp.types import Vector
>
> register_type("VECTOR", Vector)          # 之后 type_class("vector") 返回 Vector
> ```
>
> **不注册也能用**：`add` 照常生成 DDL，类型名原样保留，只是 `type_class()` 返回 `None`。
> 注册是**进程级**的，且必须在 `add` 之前完成 —— 命令行入口不加载业务代码，所以要在 `pyefcore.toml` 的 `metadata` 指向的模块里调用（例如模型包的 `__init__.py`）。
> 详见[自定义列类型](#自定义列类型)。

---

## 它解决的问题

Alembic 的 `alembic_version` 表**永远只有 1 行**——一个游标，只回答"现在在哪一版"。

```sql
SELECT * FROM alembic_version;   -- 一行，一个 version_num
```

而 EF Core 的 `__EFMigrationsHistory` 是**一次迁移一行**：

```sql
SELECT * FROM "__EFMigrationsHistory";
-- MigrationId        ProductVersion
-- V1                 0.2.0
-- V2                 0.2.0
```

差的不只是行数，是**能问出什么问题**：

| 你想知道 | Alembic | EF Core | PyEFCore 0.2.0 |
|---|---|---|---|
| 现在在哪一版 | ✅ | ✅ | ✅ |
| 一共有几条迁移 | 翻文件 | ✅ | ✅ |
| 哪几条已应用、哪几条没应用 | ❌ | ✅ | ✅ |
| 库里跑过的迁移脚本被删了 | ❌ | ❌ | ✅ 会提示 |
| `add` 需要先连库吗 | ✅ 连库反射 | ❌ 不需要 | ❌ **不需要** |
| 迁移失败会不会留下"假记录" | 可能 | 不会 | 不会（同一事务） |
| 字段改名保数据 | ❌ 删了再建 | ✅ | ✅ |

### 0.2.0 修掉的两个具体问题

**① DDL 与历史记录不在同一事务**

0.1.x 里 Alembic 管自己的事务，历史表另开连接写。于是存在一个窗口：**迁移已经生效，但历史没记上**。下次 `update` 会重跑一条已执行的迁移，撞上"表已存在"直接失败。当时唯一的处理是事后打印一句"可能没记上"——改不了，因为事务边界不在本包手里。

0.2.0 自研引擎后：

```python
with engine.begin() as conn:
    dialect.apply(conn, ops, before=..., after=...)   # DDL
    repository.insert(conn, revision, version)        # 历史行
```

任一步失败，整条回滚。历史里不会留下"其实没生效"的记录，也不会漏记已经生效的迁移。

**② 改名被当成"删了再建"**

Alembic 没有模型快照，只能连库反射当前结构。模型里把 `name` 改名成 `title`，它看到的是"少了 name、多了 title"，于是生成 `drop_column` + `add_column`——**数据全丢**，且 `NOT NULL` 的新列在有数据的表上直接失败。

0.1.x 的解法是 `renames.py`：在 `pyefcore.toml` 里手写声明，再用 664 行代码猜哪些操作该改写成改名。

0.2.0 不需要猜。diff 拿"当前模型"比"上一份快照"，改名就是一个显式操作：

```python
RenameColumn(table="widget", column="name", new_name="title")
```

**但"改名"这件事本身仍要你说一句。** 快照里列的身份就是列名，`name` → `title` 在结构上与"删一列 name、加一列 title"完全等价，纯 diff 无从分辨。猜错两个方向都很难看：当成删列会丢数据，当成加列则在有数据的表上因 `NOT NULL` 直接失败。

所以只需在 `pyefcore.toml` 里声明一次：

```toml
[pyefcore.renames]
"widget.name" = "title"        # 表.旧列名 = 新列名
```

声明了就产出 `RenameColumn`（一条原生 `ALTER TABLE ... RENAME COLUMN`，数据不动），没声明就还是 add + drop。声明过期（旧列还在、新列没出现）会被忽略，不会硬套。

---

## 安装

```bash
pip install pyefcore
```

### 驱动清单

本包只声明支持 **SQLite** 与 **PostgreSQL** 两种方言，两者都在真实实例上跑过完整流程。

| 你的数据库 | URL 写法 | 额外装什么 |
|---|---|---|
| SQLite | `sqlite:///./app.db` | **什么都不用装**，`sqlite3` 是标准库 |
| PostgreSQL | `postgresql+psycopg2://user:pass@host:5432/db` | `pip install pyefcore[postgres]` |
| PostgreSQL（异步业务查询） | `postgresql+asyncpg://...` | `pip install pyefcore[async]` |

```bash
pip install pyefcore[postgres]   # = psycopg2-binary，同步驱动
pip install pyefcore[async]      # = asyncpg + psycopg2-binary
```

**为什么异步项目还要装同步驱动**：迁移执行与历史表写入走的始终是同步连接。只装 `asyncpg` 会在 `update` 时立刻报"缺 psycopg2"，所以 `[async]` 里把两个一起带上。

URL 里写 `postgres://`、`postgresql://`、`postgresql+psycopg://` 都能用；`sqlite+aiosqlite://` 会归一到标准库 `sqlite3`。这一类映射由 `pyefcore.drivers.sync_url` 统一负责。

**裸 URL 怎么选驱动**：SQLAlchemy 2.x 对 `postgresql://` 的默认驱动是 psycopg3，而本包的 `[postgres]` extra 装的是 psycopg2。直接把 URL 补成 `+psycopg2` 会让只装了 psycopg3 的环境从"本来能跑"变成"缺驱动"，所以按"已装的优先"挑。你自己写明的同步驱动一个字符都不改。

**驱动缺失时报什么**：不是 SQLAlchemy 那句 `NoSuchModuleError: Can't load plugin`，而是拿到就能照做的提示：

```
postgresql 需要驱动 psycopg2-binary（导入名 psycopg2），当前未安装。
安装：pip install pyefcore[postgres]
```

**其它方言（MySQL / MariaDB / MSSQL / Oracle）不在支持范围内**：`add` / `script` 生成 SQL 时会明确拒绝并列出已验证的方言，而不是给你一份跑不通的脚本。

---

## 快速开始

```bash
pip install pyefcore

pyefcore init                    # 建 migrations/versions、pyefcore.toml、模型样板
```

`init` 会写出这样的模型文件：

```python
from sqlalchemy import MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from pyefcore.model import DEFAULT_NAMING_CONVENTION


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)


class Example(Base):
    __tablename__ = "example"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
```

改完模型，生成第一条迁移并执行：

```bash
pyefcore add V1                  # 模型 → 快照 → diff → 脚本。不连库
pyefcore update                  # 执行 DDL，历史行同事务写入
pyefcore list                    # 看哪条已应用
```

`update` 的输出与 `dotnet ef database update` 对齐：

```
Applying migration 'V1' init
  Done. (128ms)
Applying migration 'V2' add_email
  Done. (46ms)

完成：2 条，共 174ms
```

再加一列、回退：

```bash
# 改模型：给 Example 加 email
pyefcore add add_email
pyefcore update

pyefcore downgrade --to V1       # 退到 V1（等价 update --to V1）
pyefcore downgrade --to base     # 退到空库
```

---

## 命令一览

| 本包 | dotnet ef 对应 | 说明 |
|---|---|---|
| `pyefcore init` | — | 建迁移目录骨架、`pyefcore.toml`、模型样板 |
| `pyefcore add <标题>` | `Add-Migration` | 模型 → 快照 → diff → 脚本。**不连库** |
| `pyefcore update` | `Update-Database` | 应用全部待应用迁移，逐条留历史 |
| `pyefcore update --to V2` | `Update-Database V2` | 前进或回退到指定版本 |
| `pyefcore downgrade --to V1` | — | 回退的显式写法 |
| `pyefcore remove` | `Remove-Migration` | 删最新一条脚本（已应用则拒绝） |
| `pyefcore list` | `migrations list` | 列出全部及是否已应用（`--pending` / `--json`） |
| `pyefcore status` | — | 当前版本、待应用条数、建议动作 |
| `pyefcore script` | `migrations script` | 导出纯 SQL，**不连库** |
| `pyefcore stamp --to V1` | — | 只写历史行、不执行 DDL（迁移过渡用） |
| `pyefcore has-pending` | `HasPendingModelChanges()` | 模型有变更却没生成脚本时退 1（CI 用） |
| `pyefcore drop-history` | — | 删除历史表（卸载 / 测试清理） |

`upgrade` 是 `update` 的别名，方便从 Alembic 迁过来的人。

`update` 会自动判断方向：目标在当前版本之前就回退，之后就前进。`--to 0` / `--to base` 表示退到空库，对应 EF 的 `update 0`。

---

## 为什么 `add` 不连库

EF Core 的 `Add-Migration` 只做一件事：把**当前模型**和**上一份快照**比一遍。它不碰数据库，所以：

- CI 里能跑，不需要数据库凭据
- 生产库连不上也能生成迁移
- 多人并行开发不会因为"别人先跑了一条"而报错

0.1.x 因为走 Alembic autogenerate，必须先连库反射，于是有个经典坑：

```
alembic.util.exc.CommandError: Target database is not up to date.
```

意思是"库里的版本落后于脚本目录，先跑 upgrade 再 add"。这个顺序约束完全是实现细节泄漏到了用户那边。

0.2.0 没有这个约束：`add` 读脚本目录里最新那条迁移内嵌的 `after` 快照当基准，全程不连库。

### 基准快照存在哪

**最新那条迁移脚本内嵌的 `after`。** 不单独维护 `snapshot.json`。

理由：两份真相一定会漂移。脚本里的 `after` 本来就是"这一版模型长什么样"，它天然是下一条迁移的 `before`。少一个文件、少一次同步、少一类 bug。

打开任意一条生成的迁移，能看到完整快照：

```python
revision = 'V2'
down_revision = 'V1'

UPGRADE_OPS = load([{"op": "AddColumn", "table": "widget", ...}])
DOWNGRADE_OPS = load([{"op": "DropColumn", "table": "widget", ...}])

before = Snapshot.from_dict({...})   # 本迁移执行前的完整模型
after = Snapshot.from_dict({...})    # 本迁移执行后的完整模型
```

脚本**不 import 用户模型**——模型会继续演进，而这条迁移必须永远能重放。

---

## 离线导出：`script`

```bash
pyefcore script                        # 打印纯 SQL
pyefcore script -o migrations/V1.sql   # 写文件
pyefcore script --direction down       # 导出回退脚本
```

导出的 SQL 与实际执行的 DDL **是同一份代码生成的**：两者都走 `Dialect.plan`，只差最后一步是 `str(compile())` 还是 `connection.execute()`。

这点很重要：拿给 DBA 审的脚本，如果和实际执行的不是一套，等于没审。

有测试专门守着这条：`test_script_output_is_executable` 把导出的 SQL 丢给 `sqlite3` 直接跑，`test_exported_pg_sql_is_executable` 丢给真实 PostgreSQL 跑。

---

## 服务端默认值：字面量 vs 表达式

两者在快照里存成不同东西，这一点必须分清，否则默认值会静默失效。

```python
from sqlalchemy import func, text

Column("status", String(10), server_default="new")              # 字面量 → DEFAULT 'new'
Column("created", DateTime, server_default=func.now())          # 表达式 → DEFAULT now()
Column("updated", DateTime, server_default=text("CURRENT_TIMESTAMP"))
```

SQLAlchemy 对这两种输入的渲染本来就不同（字面量自动加引号，表达式原样输出）。本包的快照会把它们统一成"SQL 表达式文本"：字面量补上引号（`'new'`），表达式原样保留（`now()`），生成 DDL 时一律按表达式渲染。

> 这里踩过一个坑：早期实现用 `str(arg)` 一把拍平，`func.now()` 变成裸文本 `now()`，回填时按字面量加引号，DDL 成了 `DEFAULT 'now()'` —— 建表时间被固化成常量。真实 PG 上复现过：隔 3 秒插两行，时间完全相同。

---

## 支持的 DDL 变更

SQLite 与 PostgreSQL 的能力差距很大，这个差距是 `Dialect` 层存在的理由。

| 变更 | PostgreSQL | SQLite |
|---|---|---|
| 加列 | `ADD COLUMN` | `ADD COLUMN` |
| 删列 | `DROP COLUMN` | 重建表 |
| 改类型 | `ALTER COLUMN ... TYPE` | 重建表 |
| 改可空 | `SET / DROP NOT NULL` | 重建表 |
| 改默认值 | `SET DEFAULT` | 重建表 |
| 改列名 | `RENAME COLUMN` | `RENAME COLUMN` |
| 改表名 | `RENAME TO` | `RENAME TO` |
| 加 / 删外键 | `ADD / DROP CONSTRAINT` | 重建表 |
| 加 / 删唯一约束 | `ADD / DROP CONSTRAINT` | 重建表 |
| 加 / 删 CHECK | `ADD / DROP CONSTRAINT` | 重建表 |
| 加 / 删索引 | `CREATE / DROP INDEX` | `CREATE / DROP INDEX` |

### SQLite 的重建表流程

SQLite 只支持 `ADD COLUMN` / `RENAME COLUMN` / `RENAME TO`。改类型、改可空、加减约束**没有对应语法**，只能重建整张表：

1. `PRAGMA foreign_keys=OFF`（**必须在事务外设置**，事务内设置静默无效）
2. 建临时表
3. `INSERT INTO 临时表 SELECT 共有列 FROM 旧表`
4. `DROP TABLE 旧表`
5. `ALTER TABLE 临时表 RENAME TO 原名`
6. 重建索引（**必须在改名之后**，否则索引绑在临时表名上）
7. `PRAGMA foreign_key_check`，有悬空引用就整体回滚
8. `PRAGMA foreign_keys=ON`

同一张表的多处改动（改类型 + 删列 + 加约束）会**合并成一次重建**——不然大表上要搬好几遍数据。

为什么不用 SQLAlchemy 的 `batch_alter_table`：它要靠**活库反射**才知道旧表有几列，一旦依赖反射，`script` 的离线导出就不可用。本包按快照自己生成，在线与离线走同一份代码。

### 改名与改类型能同时做

`RenameColumn` 与 `AlterColumn` 是两个独立操作，可以出现在同一条迁移里。

SQLite 上两者会合并成**一次重建**：只有改名时走原生 `RENAME COLUMN`（不重建、不拷表）；一旦同时改类型，就必须重建，此时改名并入重建的列映射（`SELECT 旧列名` 写进新列名），数据不会丢。

> 这里踩过一个坑：早期重建只搬"同名列"，改名后的列对不上，原值被静默丢弃、只剩新列的 default。实测 `name`→`title` 且 `VARCHAR(50)`→`VARCHAR(200)` 时，`keep-me` 变成了默认值 `x`。

---

## 配置：`pyefcore.toml`

`init` 会生成它，全部键都可选：

| 键 | 默认 | 说明 |
|---|---|---|
| `url` | 空 | 连接串。`add` / `script` 只用它判断方言；`update` 真连 |
| `metadata` | `app.models:Base.metadata` | 模型入口，`模块路径:属性路径` |
| `migrations_dir` | `migrations` | 迁移根目录，脚本放在它下面的 `versions/` |
| `history_table` | `__PyEFMigrationsHistory` | 历史表名。列结构与 EF Core 相同，想共用一张表就显式写 `__EFMigrationsHistory` |
| `history_schema` | 空 | PostgreSQL 下指定 schema |
| `migration_id_column` | `MigrationId` | 列名，想改成 `Id` 就改这里 |
| `product_version_column` | `ProductVersion` | 同上 |
| `revision_style` | `v` | `v` / `timestamp` / `hash` |
| `renames` | 空 | 改列名声明，`"表.旧列名" = "新列名"`。不声明就按 add + drop 处理 |

连接串的优先级：`--url` > `PYEFCORE_URL` 环境变量 > `pyefcore.toml` 的 `url`。**没有第四种来源**——0.1.x 还会从 `alembic.ini` 回读，两个来源的优先级很难解释，所以直接去掉。

### `metadata` 怎么写

```
metadata = "app.models:Base.metadata"
           └────┬────┘ └─────┬──────┘
            模块路径      属性路径
```

必须解析到一个 `MetaData` 对象。最常见的错法是少写 `.metadata`：

```
metadata = "app.models:Base"     # 少了 .metadata（DeclarativeBase 子类，不是 MetaData）
```

**这种写法会被自动纠正**，不用你手动改：`init` 按"首字母大写的属性名是类"的规则当场补成 `app.models:Base.metadata` 并写进 toml；已经写错的 toml 在 `add` / `script` 时也会被纠正，并在 stderr 提示建议改成什么。

小写变量名（`app.models:metadata`、`app.models:db.metadata`）不会被误改——它们已经落在 `MetaData` 对象上。

真正指不到 `MetaData`、也没有 `.metadata` 的情况（比如 `metadata = "junk:thing"` 而 `thing = 42`）仍然明确拒绝并给出可粘贴的正确写法。

### 迁移编号

`revision_style = "v"`（默认）：`V1`、`V2`、`V3`……

- 序号 = **现有最大编号 + 1**，不是数文件个数（删掉中间某条后，个数会小于最大号，按个数生成会撞号）
- 冲突时报错并提示用 `--id` 手工指定，**不静默递增**
- 排序按**解析后的整数**，不按字符串（`"V10" < "V9"` 是字符串比较的真实结果）

---

## 约束必须有名字

`pyefcore add` 要求模型里的每个外键、唯一约束都有确定性名字。没有就会明确拒绝：

```
模型里的约束缺少名字，无法生成可靠的迁移：
  tbl_user: 唯一约束 email 没有名字

修法：给 MetaData 指定 naming_convention：
    from pyefcore.model import DEFAULT_NAMING_CONVENTION
    class Base(DeclarativeBase):
        metadata = MetaData(naming_convention=DEFAULT_NAMING_CONVENTION)
原因：无名约束在两次快照之间无法识别为同一个，
      会导致每次 add 都把外键/唯一约束删掉重建。
```

这不是缺陷，是有意的拒绝。原因很硬：

1. **diff 认不出"同一个约束"。** 两次运行都读到 `None`，无法判断库里那个无名外键是不是模型里这个无名约束，只能全部判成"删掉再建"。
2. **`ALTER TABLE ADD CONSTRAINT` 语法要求给名字。** PostgreSQL 会给无名约束自动编 `t_c_p_id_fkey` 这种名字，模型侧永远猜不到，于是每次 diff 都判定"多了个约束"。

EF Core 的对策是约束名由约定（convention）确定性生成，从不靠数据库自动命名。本包照搬。

`DEFAULT_NAMING_CONVENTION` 的内容：

```python
{
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
```

注意 `ck` 那条带 `%(constraint_name)s`：写 `CheckConstraint(..., name="age_positive")` 会得到 `ck_<表>_age_positive`。**写 `name="ck_age_positive"` 会得到双重前缀** `ck_<表>_ck_age_positive`——所以 CHECK 的 `name=` 只写裸名。

---

## 自定义列类型

数据库扩展类型（PostgreSQL 的 `vector`、`inet`、`geometry`，MySQL 的 `enum` 等）不在内置映射表里。默认行为是**原样保留**：类型字符串会照抄进 DDL，不会被替换成别的东西，数据库自己会判断合法性。

但「保留」不等于「理解」—— `type_class('VECTOR')` 会返回 `None`。想按类型名拿到类型类（自定义序列化、类型检查、按类型分支的逻辑），用 `register_type()` 注册：

```python
from sqlalchemy.types import UserDefinedType
from pyefcore.sql.generator import register_type

class Vector(UserDefinedType):
    cache_ok = True

    def __init__(self, dim: int = 128) -> None:
        self.dim = dim

    def get_col_spec(self, **kw: object) -> str:
        return f"VECTOR({self.dim})"

register_type("VECTOR", Vector)
```

注册后：

| 调用 | 结果 |
|---|---|
| `type_from_text("VECTOR(128)")` | `Vector(128)` 实例（带参数按位置传） |
| `type_from_text("VECTOR")` | `Vector()` 实例（默认参数） |
| `type_class("VECTOR")` | `Vector` 类本身 |
| `type_class("vector")` | 同上（大小写不敏感） |

**注册规则**：

- 只写裸名（`VECTOR`），带括号会被拒 —— 参数是文本的一部分，不是名字的一部分
- 重复注册抛 `ValueError`，要覆盖（含内置）必须显式 `override=True`。静默覆盖会让「迁移为什么生成了别的类型」无从排查
- 注册是**进程级**的，进程退出即消失。`unregister_type()` 主要给测试用，避免用例之间互相污染
- `registered_types()` 返回当前注册快照，**不含内置类型**

**必须在 `add` / 生成 DDL 之前完成注册。** 命令行入口不会自动加载业务代码，所以要在 `pyefcore.toml` 的 `metadata` 指向的模块里调用 `register_type()`（例如模型包的 `__init__.py`）。没注册时 DDL 仍会正确生成（原样保留），只是拿不到类型类。

---

## 什么会、什么不会产生迁移

快照只记录数据库看得见的东西。以下改动**不产生任何 DDL**，`add` 会告诉你"模型与上一版快照一致"：

- `relationship()` 导航属性
- `back_populates` / `backref`
- `lazy=` / 预加载策略
- `Mapped[...]` 类型注解本身（真实类型在 `Column.type` 上）
- `__repr__`、业务方法、普通属性

这一点与 EF Core 一致：它的 `ModelSnapshot` 记录实体、属性、键、索引、外键，但**不记录导航属性**——导航属性只影响查询，不影响 schema。

---

## 历史表不参与比对

这是 0.1.x 里最危险的一类 bug，0.2.0 从设计上消除了它。

0.1.x 走 Alembic autogenerate，比较的是"模型里定义了什么"和"库里实际有什么"。历史表由本包运行时创建，用户模型里当然没有它，于是它会被判定为多余表并生成 `op.drop_table('__pyefcore_history')`。执行时历史表连同记录一起消失，而**迁移本身是成功的、退出码 0**。

0.1.x 只能靠两个钩子兜住（生成时剔除 + 执行前扫描拒绝）。

0.2.0 不需要任何钩子：快照只从用户的 `MetaData` 抽取，**历史表从来不在快照里**，diff 也就永远看不到它。这类问题不可能发生，而不是"被拦住了"。

---

## 从 0.1.x 升级

0.2.0 不读旧历史表，也不提供 Alembic 脚本的兼容层。转换会得到一个既不是 EF Core 也不是 Alembic 的中间态，比不做更糟。

实际步骤：

```bash
pip install --upgrade "pyefcore>=0.2.0"

rm pyefcore.toml migrations/versions/*.py     # 0.1.x 的脚本 0.2.0 执行不了
pyefcore init                                  # 用新格式重建配置与目录
```

然后按你的情况二选一：

**A. 数据库是空的**（开发环境）—— 直接走正常流程：

```bash
pyefcore add V1
pyefcore update
```

**B. 数据库里已有表**（生产 / 已上线）—— 用 `stamp` 把现状标记为已应用，跳过 DDL：

```bash
pyefcore add V1            # 生成的 V1 会是"建全部表"
pyefcore stamp --to V1     # 只写历史行，不执行任何 DDL
```

`stamp` 之后 `update` 会认为已经是最新，不会试图重建已有的表。以后改模型正常 `add` 就行。

> 旧历史表 `__pyefcore_history` 不会被动。确认不再需要后自己删：
> `DROP TABLE __pyefcore_history;`

---

## 程序内调用

```python
from sqlalchemy import create_engine
from pyefcore import Migrator
from pyefcore.config import Settings

engine = create_engine("sqlite:///./app.db")
migrator = Migrator(engine, "migrations/versions", settings=Settings())

result = migrator.upgrade()          # 前进到最新
if not result.ok:
    print(result.failed_revision, result.error)

migrator.downgrade("V1")             # 退到 V1 之后的状态
migrator.applied()                   # ['V1', 'V2']
migrator.pending()                   # 还没应用的那些
```

FastAPI 等异步环境里，把上面这段丢进线程池跑（`anyio.to_thread.run_sync`），别在事件循环里直接建同步连接。

---

## 开发

```bash
pip install -e ".[dev]"

pytest -q                                      # 默认只跑 SQLite，不依赖外部服务
PYEFCORE_TEST_PG_URL="postgresql+psycopg2://user:pass@localhost:5432/pyefcore_test" pytest -q
```

PG 测试会用 `drop schema public cascade` 清库，**只能指向专用测试库**。

架构设计（EF Core 概念映射、各层职责、开发顺序）见 `docs/ARCHITECTURE.md`。

---

## License

MIT
