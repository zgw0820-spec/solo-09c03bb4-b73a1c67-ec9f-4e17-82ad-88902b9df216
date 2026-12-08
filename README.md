# Source Preparation Service（隔离网构建线单体仓组件源码准备）

为隔离网构建机提供的 FastAPI 源码准备服务：构建线通过 HTTP 指定**构建线标识 + 提交 SHA + 单体仓内目录**，服务从本地 Git 部分克隆缓存中只补取目标目录缺失的 blob，生成一份**脱离源仓与缓存后仍可按原 SHA 稀疏检出**的独立 Git 副本（保留执行位与符号链接），打包下载并发布为该构建线的现行副本。

同一条构建线的请求按受理顺序分配单调序号；先受理但后完成的请求**不能覆盖**后受理且已发布的副本。准备新版期间，旧的现行副本始终可下载；补取或离线试检出失败时，现行副本保持不变。

**单体仓合并后的批量派单（本版新增）**：`POST /api/v1/dispatch` 接收**目标提交完整 SHA + 构建线列表**，逐线把该线现行副本所用目录在「原提交」与「目标提交」中的 Git 树 OID 做比较——目录树相同就直接返回可复用的**原作业号**并立下复用屏障（确认前已接单未发布的作业不得替换该现行副本，确认后新接单的作业仍按原 CAS 规则发布）；目录树有差异就沿用既有准备流程派新作业并返回**新作业号**；缺现行副本或目标目录的线只回原因，其余线照常处理；比对期间现行副本被换下则按新副本重判；各线并发比对，互不阻塞接单与发布。随附样例仓已加入「合并后目标提交」，`scripts/demo_dispatch.py` 用本地仓 API 真实演示同批两线一复用一派单（外加两类只报原因的线与复用屏障时序）。

- 技术栈：Python 3.11 + FastAPI + Uvicorn + Pydantic v2 + 原生 Git 命令（无 GitPython 依赖）
- 启动方式：Docker Compose（附本地样例源仓 `source-repo/` 与样例请求脚本）
- 自测：`bash scripts/self_test.sh`（**160 项端到端检查全部通过**，含 T7 批量派单 / T8 复用屏障）+ `PYTHONPATH=.pydeps:. python3 -m unittest tests.test_units tests.test_dispatch`（**22 项**：7 项原单测 + 15 项派单/屏障单测）

---

## 1. 需求逐条对照

| 需求 | 实现位置 | 说明 |
|---|---|---|
| FastAPI 源码准备接口，调用方指定提交 SHA 和目录 | `app/main.py` `POST /api/v1/prepare` | 兼容 `line_id/line/build_line`、`sha/commit/commit_sha`、`path/dir/directory` 等字段别名；同时挂载 `/api/v1`、`/api`、根路径三套前缀 |
| 调用方为构建线指定 | 请求体 `line_id` | 每线独立序号、状态与现行指针；`GET /api/v1/lines/{line}/current` |
| 本地 Git 部分克隆已有提交和树 | `app/gitops.py::ensure_cache` | 启动时 `git clone --bare --filter=blob:none`；之后每任务 `git fetch --filter=blob:none` 同步提交与树。实测克隆后缓存只有 3 commit + 29 tree、**0 blob** |
| 回源只补取目标目录缺失的 blob | `collect_path_objects` / `find_missing_oids` / `backfill_target_blobs` | 枚举 `SHA:path` 递归条目与全部树；用 `--batch-all-objects` 本地清单求差集（不触发 promisor 惰性回源）；仅把缺失 blob 用源仓 `pack-objects` 打包、`unpack-objects` 入缓存。日志与结果含 `requested/fetched/pack_bytes` |
| 下载的 Git 副本脱离源仓和缓存后仍能按原 SHA 稀疏检出 | `build_artifact` + `offline_trial` + `make_archive` | 每任务新建独立仓库，只导入固定 SHA 的 commit、根树、全部树与目标 blob；配置非 cone 精确稀疏模式 `/<path>/**`；检出后逐项校验内容/模式/符号链接；再复制副本、清空工作树、用净化环境（无全局配置、`GIT_NO_LAZY_FETCH=1`）离线重新检出；产物无 remote、无 alternates；打包 `git-copy/` + `PREPARE_INFO.json` 的 tar.gz |
| 保留执行位和符号链接 | `_checkout_and_verify` + tarfile | Git 按 mode 检出（`core.fileMode/symlinks=true`、`autocrlf=false`）；校验 `100755` 可执行位、`120000` 符号链接及其目标字节；tar 保留 symlink 与权限 |
| 准备新版时可继续下载现行副本 | `Store` 指针 + 下载端点 | 新任务在后台线程池执行，发布前不动 `lines.json` 的 `current`；`/lines/{line}/current/download` 始终指向最近一次成功发布 |
| 补取或离线试检出失败就沿用现行副本 | worker 异常处理 + CAS 发布 | 任何阶段失败 → 作业 `failed` 并记录错误，不调用发布；现行指针与 `current` 符号链接不变；坏 SHA / 不存在目录已实测 |
| 同一构建线先受理后完成不能盖过后受理且已发布的副本 | `Store.create_job` 序号 + `Store.publish` CAS | 受理时按线分配递增 `seq`；发布时若现行副本 `seq` 更大，本作业置 `superseded` 且不切换指针（其作业级归档仍可按 job id 下载） |
| Docker Compose 启动 + 本地源仓 + 样例 API 请求 | `docker-compose.yml`、`Dockerfile`、`source-repo/`、`scripts/sample_api_requests.sh`、`scripts/demo_ordering.py`、`scripts/demo_dispatch.py` | 见第 4、6 节 |
| **批量派单 API：目标完整 SHA + 构建线列表，逐线比对现行副本目录在原/目标提交的 Git 树** | `app/main.py` `POST /api/v1/dispatch` → `app/dispatch.py::run_dispatch/decide_line` → `app/gitops.py::compare_directory_trees` | 树 OID 相等返回原作业号（`decision=reuse`）；不同则用现行副本记录的 `path` 走 `Store.create_job`+worker 原准备流程并返回新作业号（`decision=dispatch`）；缺现行副本 `no_current_copy`、目标目录缺失 `target_directory_missing`、目标路径非目录等逐线 `skipped` 带原因，批次仍返回 200、其余线照常 |
| **作出决定前现行副本已被换下 → 按新副本重判** | `app/dispatch.py::decide_line` 循环 + `Store.current_matches` / `Store.confirm_reuse` | Git 比对在 Store 锁外执行；相等分支由 `confirm_reuse` 在同一把锁内原子复验指针并写屏障，指针已变则用新副本的 `sha/path` 重新比对（单测 `test_replacement_during_comparison_triggers_rejudge` 确定性覆盖） |
| **复用确认后，确认前已接单未发布的作业不能替换该现行副本；确认后接单的作业按原规则发布** | `Store.confirm_reuse` 受理水位线 + `Store.publish` 的 `blocked_by_reuse` 分支 + `worker.py` 事件 | 确认瞬间在锁内取 `line.next_seq` 为水位 W；发布时 `seq<=W` 且 current 仍是被钉作业 → 置 `superseded` + `publish_block_reason=reuse_guard`，不切指针/符号链接，作业归档仍可按 job id 下载；`seq>W` 的新作业不受影响，走原 CAS（T8 端到端与 15 项派单单测覆盖） |
| **一条线比对目录时其他线照常接单和发布** | `app/dispatch.py` 每线一个线程（`DISPATCH_CONCURRENCY=8`）；Store 锁只保护短状态写 | 派单比对不持 Store 锁；`/prepare` 受理与 worker 发布/符号链接切换都不经过派单线程；T7 同批 4 线并发决策、T8 慢作业与派单并发 |
| 交付前核对、自测、写明结果与待完成项 | 本文档 + `docs/` 日志（`dispatch-selftest.log`、`dispatch-demo.log`、`ordering-run-dispatch.log`、`sample-run-dispatch.log`）+ `tests/` | 见第 8、9、10 节 |

---

## 2. 架构与数据流

```
构建线调用方                FastAPI 进程（单 uvicorn）
   │  POST /api/v1/prepare {line_id, sha, path}
   ▼
 Store(jobs.json / lines.json, 线程锁 + 原子替换)
   │  受理：按线分配 seq（受理顺序），作业入队
   ▼
 ThreadPoolExecutor(WORKER_CONCURRENCY=4)  ── 每作业一个线程
   │
   ├─ 1. ensure_cache()  串行化；缓存 <DATA>/cache/monorepo-cache.git
   │      裸仓 + partialclonefilter=blob:none，origin = file:///data/source-repo
   ├─ 2. resolve_commit(sha) / require_directory(sha, path)
   ├─ 3. collect_path_objects()
   │      ls-tree -r -t SHA          → 全部树 OID
   │      ls-tree -r SHA -- <path>   → 目标条目（文件/可执行/符号链接）
   ├─ 4. find_missing_oids()  本地对象清单求差（不回源）
   ├─ 5. backfill_target_blobs()
   │      源仓 pack-objects(仅缺失 blob OID) → 临时 pack
   │      → 缓存 unpack-objects            （唯一回源数据传输）
   ├─ 6. build_artifact()  <DATA>/artifacts/<line>/jobs/<job>/repo
   │      git init → 导入 [SHA commit + 根树 + 全部树 + 目标 blob]
   │      sparse-checkout init --no-cone; set --no-cone /<path>/**
   │      checkout -f --detach <SHA> → 逐项校验
   ├─ 7. offline_trial()  复制到 trial/，清空工作树，净化环境离线重检出+校验
   ├─ 8. make_archive()  source-copy.tar.gz（git-copy/ + PREPARE_INFO.json）
   └─ 9. Store.publish() CAS：
          现行 seq > 本作业 seq → superseded（不发布）
          否则 → 写 lines.json current，原子替换 artifacts/<line>/current 符号链接
```

下载：

- `GET /api/v1/lines/{line}/current/download`：构建线常用，永远取该线最新**已发布**副本。
- `GET /api/v1/jobs/{job_id}/download`：取指定作业归档（包括被判定 `superseded` 的作业，便于审计/回溯）。
- 响应头 `X-Artifact-SHA256` 与 `PREPARE_INFO.json` / 状态记录中的 `archive_sha256` 一致。

### 批量派单（`POST /api/v1/dispatch`）的判定与并发语义

```
值班员 POST /api/v1/dispatch {sha: <目标完整40位SHA>, lines: [line_id, ...]}
   │  （路由层先 resolve 目标 SHA；不可解析 → 400）
   ▼
run_dispatch：每线一个线程（DISPATCH_CONCURRENCY=8），结果按请求顺序汇总
   │
   └─ decide_line(line) 循环（每次迭代都基于最新 current 指针）：
        1. 读 lines.json 的 current {job_id, seq, sha(原提交O), path(现行副本目录)}
           无 current → skipped: no_current_copy（只报原因）
        2. compare_directory_trees(O, path, T)  【锁外执行；内部 ensure_cache +
              resolve_commit + git rev-parse <sha>:<path> 取树 OID + cat-file -t】
             · 目标路径不存在/非目录 → skipped: target_directory_missing / ...
             · 原路径异常        → skipped: original_directory_missing / ...
             · 树 OID 不同        → 复验指针未变 → create_job(sha=T, path=当前path)
                                    → runner.submit（原准备流程）→ dispatch + 新 job_id
             · 树 OID 相同        → Store.confirm_reuse 原子复验指针并写 reuse_guard：
                                    watermark W = line.next_seq（确认瞬间已受理的最大 seq）
                                    指针已变 → 回到 1，按新副本重判（最多 6 次）
                                    未变     → reuse + 原 job_id + guard 信息
```

树 OID 即判定依据：Git 树对象的哈希覆盖目录内全部条目（名字、mode、递归子树），两个提交中同一目录的树 OID 相等当且仅当该目录内容逐字节一致——与"构建线只依赖组件目录内容"的前提严格对应；提交其他部分（如别的组件、根 README）变化不影响判定。

**复用屏障与发布 CAS 的衔接**（`Store.publish`）：

1. 先执行既有序号 CAS：`current.seq > job.seq` → `superseded`（老作业不能盖新副本）；
2. 再检查复用屏障：存在 `reuse_guard` 且 `job.seq <= W` 且 current 仍是 `pinned_job_id` → 返回新结局 `blocked_by_reuse`：作业记为 `superseded` + `publish_block_reason=reuse_guard`，**不**切换 `lines.json` 指针与 `current` 符号链接（作业产物已完整构建，仍可按 job id 下载）；
3. 其余情况正常发布。确认之后才受理的作业 `seq > W`，屏障对其无效，完全按原规则发布（若期间已有更高 seq 发布，第 1 步 CAS 照常兜底）。

屏障记录保存在 `lines.json` 的 `line.reuse_guard`（含 pinned 作业、水位、O/T SHA、两侧树 OID、确认时间），重启后存活（T6 重启检查覆盖）。同一线再次派单确认会以新指针/新水位覆盖旧屏障。

**并发隔离**：派单的 Git 比对不持有 Store 锁；各线在线程池中并行；唯一的进程内串行点是缓存引导/同步 `_CACHE_LOCK`（与既有 worker 共用，仅序列化 git fetch，不阻塞受理与发布）。

### 为什么用非 cone 精确模式 `/<path>/**`

Git cone 模式 `sparse-checkout set components/web-console` 除目标目录外，还会把**各级父目录中的直接文件**（例如仓库根的 `README.md`）纳入检出。若产物只含目标子树 blob，检出会因缺少这些父级文件 blob 而返回非零。非 cone 的 `/<path>/**` 精确模式只检出目标子树，与“只补目标目录 blob”的最小化目标严格一致，且在仅有路径对象的仓库中 `checkout` 返回 0、文件/模式/链接全部正确（已实测）。被排除的兄弟路径若其 blob 不在产物中，Git 可能向 stderr 打印 `invalid object ...` 提示，但不影响退出码与目标检出（自测以退出码 + 逐文件内容/模式/链接断言为准）。

### 一个环境坑（已处理）

Debian/Ubuntu（含 `python:3.11-slim-bookworm` 自带的 Git 2.39）默认 `uploadpack.allowFilter=false`：对 `file://` 源仓执行 `git clone --filter=blob:none` 时，服务器不广告 `filter` 能力，客户端静默忽略过滤并拉全量 blob（普通本地路径克隆则直接忽略 filter 并硬链接全部对象）。本服务通过三处保证部分克隆真实生效：

1. 样例源仓生成脚本写入 `uploadpack.allowFilter/allowReachableSHA1InWant/allowAnySHA1InWant=true`；
2. Compose/Dockerfile 设置 `GIT_CONFIG_COUNT/KEY/VALUE` 环境变量（会被 clone 派生的 `git upload-pack` 子进程继承）；
3. `app/config.py` 用 `setdefault` 注入同样配置，脱离 Compose 直接运行也生效。

实测缓存克隆后对象类型为 `{commit: 3, tree: 29}`、blob 为 0。

---

## 3. 目录结构

```
/workspace
├── app/                     # FastAPI 服务
│   ├── main.py              # 路由、健康检查、下载、wait 同步等待、POST /dispatch
│   ├── models.py            # 请求模型与字段别名/校验（PrepareRequest / DispatchRequest）
│   ├── store.py             # jobs.json / lines.json 持久化 + 序号 CAS 发布 + 复用屏障
│   ├── dispatch.py          # 批量派单：逐线树比对决策、换副本重判循环、并发批次
│   ├── gitops.py            # 部分克隆、按路径补 blob、产物构建、离线试验、打包、目录树比对
│   ├── worker.py            # 线程池编排、阶段事件、发布（含 blocked_by_reuse）与 current 符号链接
│   └── config.py            # 环境变量配置（含 DISPATCH_CONCURRENCY / DISPATCH_MAX_REJUDGE）
├── scripts/
│   ├── create_sample_repo.sh  # 生成 ./source-repo 样例单体仓（4 提交/3 组件/执行位/符号链接/空格文件名/合并后目标提交）
│   ├── sample_api_requests.sh  # 端到端样例请求（健康→准备→轮询→下载→解包→离线复检）
│   ├── demo_ordering.py       # 同线乱序完成顺序保证演示（3s 延迟 A vs 即时 B）
│   ├── demo_dispatch.py       # 批量派单演示：同批 web 复用 / agent 派单 / 两类原因线 + 屏障时序
│   └── self_test.py / .sh     # 160 项端到端自测（自动起停 uvicorn、重启持久化、T7/T8 派单场景）
├── tests/
│   ├── test_units.py          # 路径规范化、请求别名、发布 CAS 单测（7 项）
│   └── test_dispatch.py       # 派单请求校验、屏障水位/CAS、换副本重判、批次并发单测（15 项）
├── source-repo/             # 随交付附带的本地样例源仓（真实 .git，已生成；4 提交，SHA 可复现）
├── docs/                    # 实测日志（selftest-final / dispatch-selftest / dispatch-demo / sample-run-* / ordering-run-*）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

运行期数据（Compose 命名卷 `source-prep-service-data`，本地自测在临时目录）：

```
<DATA_DIR>/
├── state/jobs.json, lines.json     # 作业与每线现行指针（原子写）
├── cache/monorepo-cache.git/       # 裸的 blob-less 部分克隆缓存
├── artifacts/<line>/
│   ├── current -> jobs/<job_id>    # 原子替换的现行副本符号链接
│   └── jobs/<job_id>/
│       ├── repo/                   # 独立 Git 副本（含 .git 与已稀疏检出的工作树）
│       └── source-copy.tar.gz      # 下载归档（含 PREPARE_INFO.json）
└── tmp/                            # 回源 pack 临时文件
```

---

## 4. 快速开始

### 方式 A：Docker Compose（推荐，任务要求路径）

```bash
# 1) 样例源仓已随交付生成在 ./source-repo；如需重建：
./scripts/create_sample_repo.sh

# 2) 构建并启动（API 监听宿主 8080）
docker compose up --build

# 3) 另一个终端运行样例请求
bash scripts/sample_api_requests.sh

# 4) 观看同线乱序完成的顺序保证演示
python3 scripts/demo_ordering.py http://127.0.0.1:8080

# 5) 批量派单演示：同批两条线分别复用 / 派单（另含两类只报原因的线与复用屏障时序）
python3 scripts/demo_dispatch.py http://127.0.0.1:8080

# 6) 一键全量自测（在宿主机直接起 uvicorn，不需要 Docker）
bash scripts/self_test.sh

# 7) 全部单元测试（22 项）
PYTHONPATH=.pydeps:. python3 -m unittest tests.test_units tests.test_dispatch -v
```

> 派单演示使用样例仓的两个固定提交：目标 T = `HEAD`（`b8b6eff7…`，合并后提交：agent 升级 v3、data-pipeline 被移除、web-console 未改动），原提交 O = `HEAD~1`（`d07cfde8…`，即 tag `v1.0.0`）。`scripts/create_sample_repo.sh` 用固定作者/提交日期重建，SHA 可复现（已核对 O 仍为 `d07cfde823953cfbac1116bac2111f43ad7efbe9`）。

Compose 要点：

- `./source-repo:/data/source-repo:ro`：本地源仓只读挂载；
- 命名卷 `source-prep-service-data:/data`：缓存/状态/产物持久化，`restart`/`up` 不丢；
- 容器以 root 运行（避免绑定挂载宿主 uid 权限问题），所有 git 调用带 `-c safe.directory=*`；
- 内置 `/healthz` 健康检查。

> 本交付环境的沙箱没有 Docker 守护进程且无 root（本轮确认无 `docker`/`dockerd` 可执行文件、`docker info` 失败），因此未能在此处实际 `docker compose up --build`。核对手段：基线轮曾用 Docker CLI 29.10.1 + Compose 插件执行 `docker compose config --quiet`（rc=0）；本轮改动后又用官方静态 Docker CLI 29.10.1 + PyYAML 对渲染后的 Compose 结构做了 35 项断言（挂载/端口/健康检查/环境变量/卷/Dockerfile 指令全部通过，脚本在 `/tmp/validate_compose.py`），并在本机以与镜像相同的 Python 3.11.2 / Git 2.39.5 和 `requirements.txt` 锁定版本原生跑通 160 项端到端检查、22 项单测与三个演示脚本（见第 8 节）。在具备 Docker 的评审环境中可直接按上述命令启动；首次 `docker compose up --build` 会在镜像内 `pip install -r requirements.txt`（版本与本机 `.pydeps` 实测一致）。

### 方式 B：本机直接运行

```bash
python3 -m pip install -r requirements.txt
export DATA_DIR=/tmp/source-prep-data
export SOURCE_REPO=$PWD/source-repo
export SOURCE_URL=file://$PWD/source-repo
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

依赖版本（实测）：fastapi 0.115.6、uvicorn 0.34.0、pydantic 2.14.4（`requirements.txt` 约束 `pydantic>=2.7,<3`）。

### 构建线拿到归档后的用法

```bash
tar -xzf source-demo-web-console-d07cfde82395-components_web-console.tar.gz
cd git-copy
git rev-parse HEAD                 # == 请求的原 SHA（d07cfde8…）
git sparse-checkout list           # /components/web-console/**
ls -l components/web-console/bin/build.sh   # -rwxr-xr-x 执行位保留
readlink components/web-console/bin/run      # -> build.sh 符号链接保留
# 之后即可在 components/web-console 内执行该组件的构建
```

归档根目录另有 `PREPARE_INFO.json`，记录完整 SHA、路径、回源统计、检出/离线试验统计、归档 sha256。

---

## 5. API 参考

### `POST /api/v1/prepare`（主路径；`/api/prepare`、`/prepare` 等价）

请求体（JSON）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `line_id` | 是 | 构建线标识，`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`（同时作为产物目录名，防路径穿越） |
| `sha` | 是 | 提交 SHA，4–40 位十六进制，支持缩写（如 `d07cfde82395`） |
| `path` | 否 | 仓内组件目录，如 `components/web-console`；空/`.`/`/` 表示整个单体仓。拒绝 `..` 与 NUL |
| `delay_seconds` | 否 | 测试/演示旋钮，0–300，默认 0；worker 开始处理前休眠，用于确定性制造乱序完成（服务端再按 `MAX_DELAY_SECONDS` 默认 60 夹紧） |
| `request_id` | 否 | 同线幂等键；重复提交返回已存在作业 |
| `wait` / `wait_timeout` | 否 | `true` 时请求同步等待作业终态（默认最多 120s），终态返回 200，超时仍返回 202 |

字段别名：`line`/`build_line`/`buildLine`/`lineId`；`commit`/`commit_sha`/`commitId`/`revision`；`directory`/`dir`/`target_path`/`component`/`subdir`/`folder`；`delay`；`requestId`/`idempotency_key`。

响应：`202 Accepted`，作业对象（含 `id`/`job_id`、`line_id`、`seq`、`status`、`stage`、`events`）。

作业状态机：`queued → running（stage: ensure-cache/resolve-sha/collect-objects/backfill-blobs/build-artifact/offline-trial/package）→ succeeded | failed | superseded`。被复用屏障拦截的作业同样落为 `superseded`，但带 `publish_block_reason="reuse_guard"` 与 `reuse_guard` 摘要，worker 事件流含 `reuse-guard-block`。

### `POST /api/v1/dispatch`（批量派单；`/api/dispatch`、`/dispatch` 等价）

为"单体仓合并后哪些构建线要重新准备源码"提供的批量判定接口。请求体（JSON）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `sha` | 是 | **目标提交完整 40 位十六进制 SHA**（严格校验，小写归一；不接受缩写）。别名：`target_sha`/`target_commit`/`commit_sha`/`commit`/`revision` 等 |
| `lines` | 是 | 构建线列表，1–100 个；元素为字符串线标识或 `{"line_id": "..."}`（对象内也接受 `line`/`build_line` 等别名）；重复线去重；也接受逗号分隔字符串。别名：`line_ids`/`build_lines`/`target_lines` 等 |

目标 SHA 在缓存/源仓均不可解析时整体返回 `400`（公共输入错误）；单条线的 Git 比对异常不影响批次，对应结果 `decision="error"`、`reason="tree_compare_failed"`。

响应 `200 OK`（派单判定本身同步完成；`dispatch` 线的新准备作业在后台执行，与 `/prepare` 同一 worker 池）：

```json
{
  "batch_id": "disp_b36324aa52234f13",
  "target_sha": "b8b6eff7ada3e07a3e94264cf8f3b9f8365cfdce",
  "total": 4,
  "summary": {"reuse": 1, "dispatch": 1, "skipped": 2, "error": 0},
  "results": [
    {
      "line_id": "dispatch-demo-web", "decision": "reuse", "reusable": true,
      "job_id": "j_20261208T032250_d1440443", "job_seq": 1,
      "original_sha": "d07cfde8…", "target_sha": "b8b6eff7…",
      "path": "components/web-console",
      "original_tree": "ec2e33559040…", "target_tree": "ec2e33559040…", "tree_equal": true,
      "reuse_guard": {"pinned_job_id": "j_…", "pinned_seq": 1,
                      "accepted_seq_watermark": 2, "confirmed_at": "2026-12-08T03:22:51Z"}
    },
    {
      "line_id": "dispatch-demo-agent", "decision": "dispatch", "reusable": false,
      "job_id": "j_20261208T032251_0af60567", "job_seq": 2,
      "original_job_id": "j_20261208T032250_1c47d9e7",
      "path": "components/agent",
      "original_tree": "7f73d1952d03…", "target_tree": "7448aeb61d5f…", "tree_equal": false,
      "reason": "changed", "job_status": "queued",
      "job_url": "/api/v1/jobs/j_20261208T032251_0af60567"
    },
    {"line_id": "dispatch-demo-gone", "decision": "skipped",
     "reason": "target_directory_missing",
     "detail": "directory 'components/data-pipeline' does not exist at target commit b8b6eff7…"},
    {"line_id": "dispatch-demo-empty", "decision": "skipped",
     "reason": "no_current_copy",
     "detail": "build line 'dispatch-demo-empty' has no published current copy; …"}
  ]
}
```

逐线 `decision` 取值：

- `reuse`：两侧目录树 OID 相同 → `job_id` 即现行副本的**原作业号**（构建线可继续下载/使用该作业归档），同时已安装复用屏障；
- `dispatch`：树不同 → 已按现行副本的目录发起标准准备作业，`job_id` 为**新作业号**，轮询 `GET /api/v1/jobs/{job_id}` 即可；
- `skipped`：`no_current_copy`（线从无成功发布的现行副本）、`target_directory_missing`（目标提交中该目录不存在）、`target_path_not_directory`（目标路径是文件等）、`original_directory_missing` / `original_path_not_directory`（现行副本记录的原提交侧异常）；只带原因，不派作业；
- `error`：该线比对发生意外（如 Git 故障），带 `detail`，其余线结果不受影响。

curl 示例（完整可运行演示见 `scripts/demo_dispatch.py`，日志 `docs/dispatch-demo.log`）：

```bash
curl -sS -X POST http://localhost:8080/api/v1/dispatch \
  -H 'Content-Type: application/json' \
  -d '{"sha":"b8b6eff7ada3e07a3e94264cf8f3b9f8365cfdce",
       "lines":["dispatch-demo-web","dispatch-demo-agent",
               "dispatch-demo-gone","dispatch-demo-empty"]}'
```

### 其他端点

| 方法与路径 | 说明 |
|---|---|
| `POST /api/v1/dispatch`（`/api/dispatch`、`/dispatch`） | 批量派单：树比对复用/派单/逐线原因 + 复用屏障（见上） |
| `GET /healthz`（`/health`） | 服务、缓存状态/过滤类型/对象计数、配置 |
| `GET /api/v1/jobs?line_id=&limit=` | 作业列表（新→旧） |
| `GET /api/v1/jobs/{job_id}` | 作业详情（含 `result`、`error`、`error_trace`、`events`、`publish_block_reason`） |
| `GET /api/v1/jobs/{job_id}/download`（`/artifact`） | 下载该作业 tar.gz（无产物时 409；含被屏障拦截的作业） |
| `GET /api/v1/lines` | 所有构建线及其现行指针与 `reuse_guard` |
| `GET /api/v1/lines/{line_id}/current` | 该线当前已发布副本元数据（无则 404；含 `reuse_guard`） |
| `GET /api/v1/lines/{line_id}/current/download` | 下载现行副本 tar.gz |
| `GET /docs` | FastAPI 交互式 OpenAPI（业务路由 30 个路径；含 docs/openapi 共 34 条路由） |

调用示例（`scripts/sample_api_requests.sh` 为可运行完整版）：

```bash
curl -sS http://localhost:8080/healthz

curl -sS -X POST http://localhost:8080/api/v1/prepare \
  -H 'Content-Type: application/json' \
  -d '{"line_id":"demo-web-console",
       "sha":"d07cfde823953cfbac1116bac2111f43ad7efbe9",
       "path":"components/web-console"}'

curl -sS http://localhost:8080/api/v1/jobs/<job_id>
curl -sS -L -o current.tar.gz \
  http://localhost:8080/api/v1/lines/demo-web-console/current/download
```

---

## 6. 随附本地源仓与样例数据

`scripts/create_sample_repo.sh` 生成（并已在交付的 `source-repo/` 中生成，固定作者日期使 SHA 可复现）：

- 4 个提交（固定作者/提交日期，SHA 可复现）：`03f71b9…`（初始布局）→ `c196a51…`（web-console 健康端点 + shared-common v2）→ `d07cfde…`（agent 2.0、pipeline 配置，打标签 `v1.0.0`，**派单场景的原提交 O = `HEAD~1`**）→ `b8b6eff…`（2026-12-08「合并后目标提交 T = `HEAD`」：agent 升级 3.0.0 并改 `bin/run.sh`，`git rm -r components/data-pipeline` 退役该组件，**`components/web-console` 一字未动**）；
- 3 个组件（T 提交后为 2 个）：`components/web-console`（6 个目标条目，含 `bin/build.sh` 755、内部符号链接 `bin/run -> build.sh`、指向组件外 `../../libs/common/README.md` 的跨目录符号链接 `link-common`；O 与 T 的目录树 OID 均为 `ec2e33559040…`，复用场景）、`components/agent`（含 `bin/run.sh` 755 与 `runner-link`；树 OID `7f73d195…` → `7448aeb6…`，派单场景）、`components/data-pipeline`（含文件名带空格的 `config/production settings.yaml`；O 树 `e0a1ae47…`，T 中目录不存在，原因场景）；
- 仓级可执行脚本 `tools/ci-check.sh`、共享库 `libs/common`（作为跨目录符号链接目标，验证稀疏精确模式下链接本身保留）。

样例脚本与演示使用动态解析的 `HEAD` / `HEAD~1` / `HEAD~2` SHA 与 `git rev-parse <sha>:<path>` 树 OID，不硬编码提交号，因此重建源仓后仍可运行（本版已实际重建并核对 O=`d07cfde823953cfbac1116bac2111f43ad7efbe9` 与历史交付一致）。

---

## 7. 关键正确性机制

1. **受理序号与发布 CAS（乱序覆盖防护）**：`Store.create_job` 在锁内为每线 `next_seq += 1`；`Store.publish` 仅当 `line.current` 为空或其 `seq < 本作业 seq` 时才发布，否则把作业置 `superseded`。因此 A(seq1, 慢) 晚于 B(seq2, 快且已发布) 完成时，A 的发布被拒绝，`current` 仍指向 B。失败作业不触碰指针，天然实现“失败沿用现行副本”。
2. **现行副本在线可用**：下载端点直接读 `lines.json` 中指针指向的归档；新版作业的全部构建/试验/打包都在私有作业目录完成，发布是一次 JSON 原子替换 + `os.replace` 原子切换 `current` 符号链接。
3. **离线独立性双保险**：产物仓库无 remote、无 alternates，对象闭包完整覆盖目标稀疏检出所需 commit/tree/blob；服务端在发布前复制产物、清空工作树、以 `env -i` + `GIT_CONFIG_GLOBAL=/dev/null` + `GIT_NO_LAZY_FETCH=1` 重跑检出并逐文件校验；交付 tarball 后自测又在解压目录上重复同一离线试验。
4. **并发安全**：Store 用 `threading.RLock` + tmp/`os.replace` 原子写 JSON；缓存引导/同步用进程内 `RLock` 串行化，避免 4 个 worker 同时 `git fetch` 争锁；作业线程池与 FastAPI 同步端点线程池分离。
5. **可观测**：每个作业记录 `stage` 事件流、`result`（统计/归档哈希/URL）、失败时 `error` 与 `error_trace`；服务日志带 `job=<id> stage=…`；健康检查暴露缓存状态。
6. **重启持久化**：作业与线指针落盘；重启后缓存复用（`status=reused`），自测 T6 验证排序结果、superseded 记录、归档下载均存活。
7. **SHA 解析兜底**：任务开始的每作业缓存同步覆盖所有分支尖；若调用方给出的 SHA 不在本地对象库（如游离提交），`resolve_commit` 会再执行 `git fetch --filter=blob:none --no-tags origin <sha>` 只补该提交与树，随后继续按路径补 blob（已用“源仓副本中的游离提交 + 全新缓存”实测：fetch rc=0、提交/树可取、其新文件 blob 仍被过滤）。
8. **树 OID 相等即目录内容相同（派单判定基础）**：`compare_directory_trees` 只取两侧 `<sha>:<path>` 的 tree OID 并 `cat-file -t` 确认是树；Git 树哈希递归覆盖名字/mode/子树，无需比对 blob 或回源内容（缓存为 blob-less 也足够，整个比较不读 blob）。样例仓实测 web-console 在 O/T 两侧同为 `ec2e3355…`，agent 为 `7f73d195…→7448aeb6…`，data-pipeline 在 T 缺失，与 API 返回逐字段一致（T7 断言）。
9. **换副本重判的乐观并发**：`decide_line` 每次迭代先快照 current 的 `(job_id, seq, sha, path)`，锁外完成比对；相等路径由 `confirm_reuse` 在 Store 锁内复验指针并原子写入屏障，不同路径由 `current_matches` 复验后再建作业。任何一步发现指针已变都带新副本坐标重新比对，上限 6 轮后以 `error/current_copy_replaced_repeatedly` 结束该线（不影响其他线）。
10. **复用屏障的受理水位线性化**：水位 W 是 `confirm_reuse` 持锁时读取的 `line.next_seq`——而 `create_job` 分配 seq 也在同一把锁内，因此“确认前受理”与“确认后受理”的分界精确无歧义。屏障只在 current 仍是被钉作业时拦截 `seq<=W` 的发布；被拦截作业落 `superseded + publish_block_reason=reuse_guard`，其归档与下载不受影响。屏障不清除、可被后续确认覆盖；current 一旦被 `seq>W` 的新作业按原 CAS 替换，旧屏障对更老作业仍由序号 CAS 先行兜底。
11. **批次级故障隔离与并发**：`run_dispatch` 用线程池并行处理各线，每线异常都收敛为 `error` 结果；HTTP 层对批次内单line失败不返回 5xx。派单线程与 FastAPI 同步端点线程池、worker 线程池分离；Store 锁为可重入短临界区，Git 缓存锁仅串行 fetch/引导。

---

## 8. 实测结果（本环境真实执行）

环境：Linux 7.0 / bash 5.2 / git 2.39.5 / Python 3.11.2；PyPI 可达；**无 Docker 守护进程、无 sudo/root**。

### 8.1 端到端自测 `bash scripts/self_test.sh`（本版重跑）

最终一次（日志：`docs/dispatch-selftest.log`，退出码 0）：

```
SELF-TEST SUMMARY: 160/160 checks passed
SELF-TEST RESULT: PASS
SELFTEST_EXIT=0
```

基线版的 106 项（日志 `docs/selftest-final.log`）全部保留并继续通过；本版新增 54 项检查，覆盖：

- **T1–T6 原场景在四提交样例仓上全部仍通过**（T2 的 web-console@HEAD 即合并后 T，目录树与 O 相同；T2b 的 wait 用例改用 `HEAD~1` 的 data-pipeline——该组件在 T 已退役；T3/T4/T5 的 SHA 动态解析不受新增提交影响）。
- **T7 批量派单（38 项检查）**：三条线先在 O=`HEAD~1`(`d07cfde…`) 发布现行副本（`dt-web`/`dt-agent`/`dt-gone`），`dt-empty` 从不准备；对 T=`HEAD`(`b8b6eff…`) 一次 `POST /api/v1/dispatch` 四线上报：
  - 汇总 `{reuse:1, dispatch:1, skipped:2, error:0}`、`total=4`、结果按请求顺序；
  - `dt-web` → `reuse` 且 `job_id` 正是基线原作业号、`job_seq=1`、两侧树 OID 与 `git rev-parse O:components/web-console` / `T:…` 完全一致（`ec2e3355…`）、guard 水位=1；
  - `dt-agent` → `dispatch` 且新 job 号 ≠ 原作业、`original_job_id` 指回基线、树 OID 与本地 git 一致（`7f73d195…→7448aeb6…`）；新作业轮询 succeeded、current 切到新 job@T；下载归档解包后用 `verify_git_copy` 逐文件/模式/符号链接比对 T 的 agent 树全部通过，且 `agent.py` 含 `VERSION = "3.0.0"`；
  - `dt-gone` → `skipped/target_directory_missing` 且无 job 号；该线作业列表仍只有基线 1 个作业（派单未误派）；
  - `dt-empty` → `skipped/no_current_copy`；
  - `/api/dispatch` + `target_sha/line_ids` 别名重复调用 web 线仍返回同一原作业（复用幂等、屏障可重复确认）。
- **T8 复用屏障时序（16 项检查）**：`dt-guard` 基线 g0(seq1, web@O) 发布后，先受理一个 8s 延迟的慢作业 g1(seq2)；随即派单确认 web O→T 树相同，返回 reuse=g0 且 `accepted_seq_watermark=2`；g1 完成发布时被屏障拦截 → 作业 `superseded` + `publish_block_reason=reuse_guard`，current 仍是 g0，`GET /lines/dt-guard` 的 `reuse_guard` 钉住 g0/水位 2；g1 归档按 job id 下载 200；之后受理的 g2(seq3, web@T, 无延迟) 正常 succeeded 并发布成为 current（seq3/SHA=T）。
- **T6 重启追加**：同 DATA_DIR 重启后，T7 两线 current（web 原作业、agent 新作业）、T8 的 g2 current、`reuse_guard` 记录、被屏障拦截作业的 `publish_block_reason` 均存活；缓存 `reused`。

### 8.2 单元测试（22 项）

```
PYTHONPATH=.pydeps:. python3 -m unittest tests.test_units tests.test_dispatch
Ran 22 tests in 0.173s — OK
```

- `tests/test_units.py`（7 项，日志基线同前）：路径规范化/拒绝 `..`、请求别名与校验、发布 CAS 两种情形。
- `tests/test_dispatch.py`（15 项，新增）：`DispatchRequest` 主形态/全 40 位 SHA 严格校验/别名/逗号串/去重/非法输入；Store 屏障——确认水位覆盖确认前作业且拦截发布、确认后高 seq 作业正常发布、指针被换时 `confirm_reuse` 报 changed、序号 CAS 优先于屏障；`decide_line`——相等返回原作业并装屏障且不提交新作业、**比对中 current 被换时用新副本坐标重判**（注入假比对器在首次调用内发布 B，断言第二次比对入参为 B 的 SHA、最终复用 B）、树不同则以当前 path 建作业并 submit、无 current/目标缺失/比对异常分别得到 skipped/error；`run_dispatch` 同批混合 reuse/dispatch/skip 且保序。

### 8.3 派单演示与既有脚本（对原生 uvicorn，Python 3.11.2 + git 2.39.5，全新 DATA_DIR）

- **`python3 scripts/demo_dispatch.py http://127.0.0.1:8081` → DEMO_RC=0**（完整日志 `docs/dispatch-demo.log`）：真实 HTTP + 本地仓 Git，依次完成三条 O 基线准备 → 受理 7s 慢 web 作业(seq2) → 四线批次派单（0.15s 内决策完，`summary={reuse:1,dispatch:1,skipped:2,error:0}`）→ 断言全部 PASS → 轮询并下载 agent 新归档验证 v3 内容 → 慢作业以 `block_reason=reuse_guard` 终结且原作业仍为 current → 确认后 seq3 作业按原规则发布。结尾打印 `DISPATCH DEMO VERIFIED`。同一场景在 8080 端口的首次跑（修复演示脚本自身的二进制下载小 bug 前）业务断言也已全部 PASS，仅脚本末尾误用 JSON 助手读 gzip 而报错；修复后在全新 DATA_DIR 复跑全绿。
- `python3 scripts/demo_ordering.py http://127.0.0.1:8080` → **EXIT=0**（本版复跑日志 `docs/ordering-run-dispatch.log`）：四提交仓下 A(seq1, `data-pipeline@HEAD~2`, 3s) vs B(seq2, `web-console@HEAD`) 顺序保证仍成立，`ORDERING GUARANTEE VERIFIED`。
- `BASE_URL=http://127.0.0.1:8080 bash scripts/sample_api_requests.sh` → **rc=0**（本版复跑日志 `docs/sample-run-dispatch.log`）：HEAD(T) web-console 准备、下载、解包、执行位/符号链接/净化环境离线复检全部 OK，第二次 HEAD~1(O) 准备完成。基线日志 `docs/sample-run.log`、`docs/ordering-run.log`、`docs/selftest-final.log` 保留。

### 8.4 其他核对

- **Compose 配置**：本沙箱仍无 Docker 守护进程/root（`docker info` 不可用，无 `docker`/`dockerd` 可执行文件）。已用官方静态 Docker CLI 29.10.1 与 PyYAML 对 `docker-compose.yml` 做结构化渲染核对（35 项断言全过：build context/Dockerfile、8080 端口、只读 `./source-repo` 挂载、`service-data` 命名卷、健康检查、全部环境变量含 `DISPATCH_CONCURRENCY`、Dockerfile 的 git/curl 安装与 `COPY app`/uvicorn CMD）；基线版曾用 Docker CLI + Compose 插件执行 `docker compose config --quiet` rc=0（见旧版记录）。评审环境 `docker compose up --build` 为首要复现路径。
- 依赖按 `requirements.txt` 精确安装到 `.pydeps/`（fastapi 0.115.6、uvicorn 0.34.0、pydantic 2.14.4），与 Docker 镜像内 `pip install -r requirements.txt` 同一约束；原生跑通全部流程即对镜像内运行时的等价验证。
- `bash -n` 全部 shell 脚本、`python3 -m py_compile` 全部 Python 文件通过；`scripts/demo_dispatch.py` 仅用标准库（urllib/tarfile/subprocess）。
- 派单接口手工/脚本验证的边界：目标 SHA 非 40 位 → 422；空 lines / 非法 line_id → 422；目标 SHA 不存在 → 400；重复线去重；`/api/v1`、`/api`、根三套前缀均挂载 `/dispatch`（OpenAPI 业务路径 30 个）。

---

## 9. 交付前核对

- 改动均在 `/workspace` 工作树（该目录本身是初始平台归档提交的 Git 仓，索引为空、工作树即交付内容；本次未执行 commit，按要求保留为工作区交付）。
- 新增/修改文件：`app/dispatch.py`（新）、`app/models.py`、`app/store.py`、`app/gitops.py`、`app/main.py`、`app/worker.py`、`app/config.py`；`tests/test_dispatch.py`（新）；`scripts/demo_dispatch.py`（新）、`scripts/self_test.py`、`scripts/create_sample_repo.sh`；`docker-compose.yml`、`Dockerfile`、`README.md`；重新生成的 `source-repo/`（含 `.git`，4 提交）；新增实测日志 `docs/dispatch-selftest.log`、`docs/dispatch-demo.log`、`docs/ordering-run-dispatch.log`、`docs/sample-run-dispatch.log`。
- `bash -n` 校验全部 shell 脚本；`python3 -m py_compile` 校验全部 Python 文件；`tests.test_units` + `tests.test_dispatch` 共 **22 项单测通过**；`scripts/self_test.sh` 端到端 **160/160 通过**（退出码 0）；`demo_dispatch.py` / `demo_ordering.py` / `sample_api_requests.sh` 对原生 uvicorn 实跑均 rc=0。
- `.gitignore` 忽略 `.pydeps/`、`.runtime*/`、`.demo-artifacts/`、`__pycache__`；`.dockerignore` 排除依赖目录与本地运行数据；Docker 构建只 `COPY requirements.txt` 与 `app/`（新模块随 `app/` 一起进入镜像，无需改 Dockerfile 拷贝清单）。
- 实测用的临时 uvicorn 进程已停止（8080/8081 均已释放）；临时 DATA_DIR 与下载的 Docker CLI 仅在 `/tmp`，不污染交付目录；`docs/` 留存本轮原始日志。

---

## 10. 待完成项 / 已知限制

1. **未在本沙箱实际构建/运行容器**：环境无 Docker 守护进程且无 root（无 `docker`/`dockerd`，无法启动 dockerd）。本轮已用官方静态 Docker CLI + PyYAML 对 Compose 做 35 项结构核对，并在宿主机以与镜像相同的 Python 3.11.2 / Git 2.39.5 和 `requirements.txt` 锁定版本原生跑通全部 160 项端到端检查与三个演示脚本；评审环境 `docker compose up --build` 为首要复现路径，若构建期 PyPI 不可达需配置内网 pip 镜像（可在 Dockerfile 增加 `PIP_INDEX_URL` 构建参数）。
2. **派单 API 面向"目录内容即全部依赖"的构建线**：判定依据是目录树 OID，不解析构建线是否还依赖目录外的共享库/符号链接目标（样例 web-console 含指向 `../../libs/common` 的跨目录符号链接——树 OID 仍只覆盖链接条目本身；若合并后 `libs/common` 变化而组件目录树不变，本 API 会判复用。对"只依赖组件目录内容"的线这正是需求前提；若某线还锁定目录外依赖，应继续用 `/prepare` 全量或扩展为多路径树比对）。
3. **单进程状态存储**：`jobs.json/lines.json` + 线程池面向单副本部署（Compose 默认 `uvicorn` 单进程）。派单的屏障水位与 CAS 都依赖同一 Store 锁；若多副本/多 worker 高可用，需把 Store 换成 SQLite/Postgres/Redis 并把产物放共享卷/对象存储，`confirm_reuse` 的"复验指针+写屏障"需改为数据库事务/唯一约束。
4. **复用屏障为每线单条最新记录**：后一次派单确认会覆盖前一条 `reuse_guard`（水位单调不减，语义安全）；未提供屏障查询/撤销的独立端点（可经 `GET /api/v1/lines/{line}` 查看）。屏障只拦截"确认时已受理且尚未发布"的作业；极长期运行的僵尸作业若在数小时后才发布，仍会被屏障拦截（符合需求字面），如需 TTL 可在 Store 加屏障过期。
5. **产物保留策略**：每个作业的 `repo/` 与 tar.gz 持久保留在命名卷，未做 TTL/容量 GC；现行指针与屏障钉住的作业不可删（清理任务需一并检查 `reuse_guard.pinned_job_id`）。
6. **源仓形态**：默认本地 `file://` 源仓（隔离网场景）。`SOURCE_URL` 可改远端 http/ssh，但凭据/known_hosts 需挂载或注入；派单的树比对只需要 commit/tree 对象（blob-none 缓存即可），目标 SHA 必须能在源仓解析（完整 SHA 校验 + `resolve_commit` 兜底 fetch）。
7. **Git LFS / 子模块**：覆盖普通文件、可执行位、符号链接；gitlink（子模块）条目在准备流程跳过；树 OID 比对对 gitlink 也按其 commit OID 计入（子模块指针变化会使树 OID 变化 → 判派单，但准备流程不递归子模块内容）。若用 Git LFS 需镜像装 `git-lfs` 并启用 smudge。
8. **测试旋钮与演示数据**：`delay_seconds`/`wait` 对所有调用方开放用于确定性演示；`source-repo/` 为固定日期的演示仓（含为本功能新增的第 4 提交）；接入真实单体仓时替换 `SOURCE_REPO` 只读挂载即可，建议预配置 `uploadpack.allowFilter=true`（或依赖服务注入的 `GIT_CONFIG_*`）。

---

## 附：环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `APP_HOST` / `APP_PORT` | `0.0.0.0` / `8080` | 监听地址 |
| `DATA_DIR` | `/data` | 状态/缓存/产物根目录 |
| `SOURCE_REPO` | `$DATA_DIR/source-repo` | 本地源仓路径 |
| `SOURCE_URL` | `file://$SOURCE_REPO` | 缓存 origin（可指远端） |
| `WORKER_CONCURRENCY` | `4` | 并发准备线程数（乱序完成需要 >1） |
| `DISPATCH_CONCURRENCY` | `8` | 一个 `POST /dispatch` 批次内各线树比对的并发线程数 |
| `DISPATCH_MAX_REJUDGE` | `6` | 换副本重判的最大轮数（超过后该线返回 `error/current_copy_replaced_repeatedly`） |
| `GIT_TIMEOUT_SECONDS` | `600` | 单条 git 命令超时 |
| `MAX_DELAY_SECONDS` | `60` | 请求 `delay_seconds` 的服务端夹紧上限 |
| `SYNC_CACHE_ON_START` | `1` | 启动/每任务是否 `git fetch --filter=blob:none` 同步 |
| `ARCHIVE_COMPRESS_LEVEL` | `6` | tar.gz 压缩级别 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
