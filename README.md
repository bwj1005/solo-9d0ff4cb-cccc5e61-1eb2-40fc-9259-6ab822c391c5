# ZIP 复现对齐 · 最少环境变量实验台

同一份源码换台机器打包，ZIP 字节就变了。本应用让发布员通过受控试跑，
找出**要对齐的最少环境变量**：每轮把基准机的一组变量值覆盖到复现机重新打包，
与基准 ZIP 逐字节对照；按"改动变量数"升序枚举候选，第一个成功配置即改动最少的
成功配置，只有当所有更小的改法都验证失败后，才标记为 **已证最少**。

## 1. 目录结构

```
.
├── docker-compose.yml          # 一键启动（单副本，状态在进程内存）
├── Dockerfile                  # python:3.11-slim + gunicorn
├── docker-entrypoint.sh        # 生成样例源码 -> 启动 gunicorn
├── requirements.txt            # 依赖版本全部锁定
├── packager/
│   ├── zip_packager.py         # 内置可运行样例打包器（仅标准库、确定性）
│   ├── make_sample_src.py      # 确定性生成内置样例源码
│   └── sample-src/             # 5 个样例源文件（构建/启动时生成）
├── web/
│   ├── app.py                  # Flask 路由与 ZIP 下载
│   ├── experiment.py           # 实验引擎：候选枚举、试跑调度、最少性判定、成品条目复用
│   └── templates/index.html    # 单页界面（无外部 CDN 依赖）
├── tests/
│   ├── e2e_test.py             # 端到端测试（45 项断言）
│   └── reuse_test.py           # 成品复用专项测试（85 项断言）
```

## 2. 样例打包器与六个环境变量

`packager/zip_packager.py` 是真实可运行的 ZIP 打包器（`python -I` 隔离模式可用），
固定 ZIP 的 DOS 时间、UNIX 属主属性、条目顺序与注释，使**同配置必然逐字节相同**。
六个变量中五个会真实改变 ZIP 字节，一个只影响日志：

| 变量 | 含义 | 对 ZIP 字节的影响 |
| --- | --- | --- |
| `PACK_COMPRESS` | 压缩开关 0/1 | 0=STORE，1=DEFLATE |
| `PACK_COMPRESS_LEVEL` | 压缩级别 1..9 | **仅开关=1 时生效**；开关=0 时级别 1 与 9 产物完全一致 |
| `PACK_TIMESTAMP` | 固定 UNIX 秒 | 写入每个条目的 DOS 日期时间 |
| `PACK_SORT` | `name`/`reverse` | 条目写入顺序 |
| `PACK_OWNER` | `uid:gid` | 写入自定义 ZIP 扩展字段 |
| `PACK_LOG_LEVEL` | DEBUG/INFO/WARN/ERROR | 只改 stdout 日志，不进 ZIP |

命令行直跑：

```bash
PACK_COMPRESS=1 PACK_COMPRESS_LEVEL=6 PACK_TIMESTAMP=1700000000 \
PACK_SORT=name PACK_OWNER=1000:1000 PACK_LOG_LEVEL=INFO \
python -I packager/zip_packager.py --src packager/sample-src --out /tmp/demo.zip
```

变量非法时进程以退出码 2 失败并打印原因；Web 层会在建实验前统一校验。

## 3. 实验调度规则（对应需求）

1. 填两台机器最多六个变量的值，建实验时**各打一次原始 ZIP** 并展示哈希/大小/下载。
2. 再设试跑次数。候选 = 两台机器**值不同**变量的非空子集，按子集大小升序枚举
   （k 个差异变量共 2ᵏ−1 个候选）；值相同的变量无需对齐，不产生候选。
3. 每轮取一组基准机变量值替换复现机对应值，重新打包并与基准 ZIP **逐字节对照**
   （整文件 `bytes` 比较，不一致时记录首个差异偏移）。
4. 第一个成功的配置即"改动最少的成功配置"；仅当所有更小的子集都已跑且失败，
   才置 `proven_minimal=true`（页面显示"已证最少"）。
5. 次数用完可追加：沿用原输入与全部历史结果，从上次断点继续，**同一配置只跑一次**。
6. 页面列出原始 ZIP、最少成功配置及其 ZIP（可下载）、每轮试跑的子集/结果/日志。

### 3.1 成品条目复用（省掉重新压缩）

ZIP 试跑里只改时间（`PACK_TIMESTAMP`）或属主（`PACK_OWNER`）这类头部字段时，
条目压缩数据完全不变，原实现仍会把源码重新压缩一遍。本版本引入条目级复用：

- 每轮先算**复用指纹** = 条目顺序 + 压缩方式 + 生效压缩级别。
  STORE 模式不压缩，级别被刻意排除在指纹外（级别 1 与 9 视为相同）；
  DEFLATE 模式下级别是指纹的一部分，级别不同绝不复用。
- 同一次实验中，只要已有**成功成品**的指纹与本轮相同，就直接复用该成品每个条目的
  压缩后字节，只按本轮参数重写本地头/中央目录（DOS 时间、属主扩展字段等），
  跳过 zlib 压缩。时间、属主、日志级别的差异不影响复用。
- **逐字节一致性保证**：复用路径与全量路径共用同一套 `ZipInfo` 字段构造，
  本地头只写一次但字段值与常规路径"先占位再回写"的最终头完全相同；
  每条复用记录都在测试里与"按本轮参数单独全量打包"的 ZIP 做整文件 `bytes` 比对。
- 复用前还会用当前源码对 donor 的每个条目做 CRC/尺寸校验（不解压）：
  源码已变更、donor 损坏/截断/结构不兼容时自动回退全量打包，本轮仍成功。
- 复用**仍算一次试跑**，沿用原计次规则，仍参与逐字节比对、哈希展示与 ZIP 下载；
  页面试跑明细用蓝色「复用成品」徽章标出复用轮次及其来源 run，并在状态卡统计
  「复用成品轮次」。
- **复用写盘失败**（目录只读、磁盘满等）直接把本轮标记为打包失败，不会留下半截
  ZIP；此前的成品不受影响，仍可按原 SHA-256 摘要下载。失败轮同样计入试跑次数。
- DEFLATE 压缩级别不写入 ZIP 格式、无法从成品字节反推，其一致性由实验引擎按
  指纹选定 donor 时保证（打包器命令行入口不使用 donor，行为不变）。

## 4. 用 Docker Compose 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f
docker compose down          # 加 -v 同时清空试跑产物卷
```

产物 ZIP 落在命名卷 `zip-workdata`（容器内 `/data/workdata`）。
实验状态保存在单进程内存中，因此 Compose 固定 `replicas: 1`，请勿水平扩容；
重启容器会开始一个新实验（产物目录在卷中保留）。

## 5. 本地不使用 Docker 的运行方式

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python packager/make_sample_src.py
EXPERIMENT_WORKDIR=./workdata gunicorn --workers 1 --threads 4 \
    --chdir . "web.app:app"
# 或：python -m web.app
```

## 6. 测试

```bash
python tests/e2e_test.py     # 原有端到端：45 项断言
python tests/reuse_test.py   # 复用专项：85 项断言
```

`e2e_test.py` 覆盖：初始化与非法输入、候选升序枚举与去重、追加试跑断点续跑、
组合改动（单改/双改全失败、三变量组合才成功并已证最少）、单变量即成功、
原始包已一致的零改动情形、磁盘字节与结论一致性、HTTP API 与 ZIP 下载。

`reuse_test.py` 覆盖：

- 只改时间/属主/日志级别时复用条目，产物与全量打包**逐字节一致**（DEFLATE）；
- STORE 模式忽略级别，级别 1/9 差异仍可复用且逐字节一致；链式复用（复用产物再当 donor）；
- 压缩开关切换、DEFLATE 级别变化、条目顺序变化时指纹不同、不得复用；
- donor 损坏/缺失/截断、源码内容变更（CRC 不符）时自动回退全量打包；
- 引擎层复用标记、来源 run、计次/比对/下载行为，以及复用轮与独立全量打包的交叉比对；
- 复用时写盘失败 → 本轮失败且无半截 ZIP，历史 ZIP 摘要不变、仍可下载；
- HTTP 层 state/首页徽章/下载链路携带复用信息。

## 7. 验证结果摘要（本次交付实测）

- 单元/端到端：`tests/e2e_test.py` 45 项 + `tests/reuse_test.py` 85 项断言全部通过，
  共 130 项；所有复用轮均与"按本轮参数单独全量打包"的 ZIP 整文件比对一致。
- 打包器：同配置两次打包 SHA-256 完全一致；五个变量改动均产生字节差异，
  `PACK_LOG_LEVEL` 不影响字节；STORE 模式下压缩级别 1 与 9 产物一致（门控生效）；
  非法变量退出码 2；命令行入口不使用 donor，行为与改造前一致。
- 真实服务黑盒（gunicorn 单进程多线程，等价于 Compose 启动方式）：6 个差异变量
  63 个候选的实验中，跑完 57 轮（已证最少后按原规则停跑），其中 53 轮命中复用；
  成功配置轮复用基准成品、SHA-256 与基准 ZIP 相同，下载文件与磁盘 `cmp` 一致、
  与独立全量打包逐字节一致；页面正确渲染「复用成品」徽章与复用轮次统计；未知 ID 404。
- 写盘失败：把工作目录置为只读后触发复用写盘，本轮返回"打包失败"且计 1 次，
  基准 ZIP 字节与 SHA-256 保持不变、仍可下载，失败轮无残留文件；恢复可写后复用成功。

## 8. 已知余项

- 本环境未安装 Docker（无 docker 命令、无 dockerd），无法实际执行
  `docker compose up --build`；Compose/Dockerfile 本次未改动，已做 YAML 与指令
  静态核对，并用等价的 `gunicorn --workers 1 --threads 4` 命令完成运行时黑盒验证。
- 实验状态为内存态且设计为单副本；如需跨重启保留或多实例部署，需引入外部存储。
- 候选数随差异变量数指数增长（六个变量最多 63 个候选），页面会显示剩余候选数，
  发布员可分批追加试跑次数。
- DEFLATE 压缩级别不记录在 ZIP 格式中，打包器无法从成品字节反推级别；级别一致性
  依赖实验引擎的复用指纹匹配，打包器层另有源码 CRC 校验防 donor 错配/源码漂移。
- 复用读取 donor 依赖 CPython `zipfile` 的底层文件对象属性（3.11 已验证）；
  基础镜像锁定 `python:3.11-slim`，升级 Python 大版本时需重跑复用测试。
