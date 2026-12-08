<div align="center">

# hghub-studio

**自托管的媒体目录工作台：浏览 → 竖屏播放 → 按集下载，一站式落盘到你的 NAS。**

浏览目录 · 标签/下载状态筛选 · 未下载优先 · 自动追更 · 竖屏短剧播放器 · 边看边下 · 断点续播 · 三件套落盘

[![version](https://img.shields.io/badge/version-2.6.0-2563eb)](CHANGELOG.md)
[![python](https://img.shields.io/badge/python-3.12-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![docker](https://img.shields.io/badge/docker-ready-2496ed?logo=docker&logoColor=white)](Dockerfile)
[![tests](https://img.shields.io/badge/e2e-85%20passed-16a34a)](tests/e2e.py)
[![license](https://img.shields.io/badge/license-MIT-111111)](LICENSE)

</div>

---

## 目录

- [它是什么](#它是什么)
- [截图](#截图)
- [功能一览](#功能一览)
- [架构](#架构)
- [快速开始](#快速开始)
- [首次配置](#首次配置)
- [配置项](#配置项)
- [落盘结构与数据文件](#落盘结构与数据文件)
- [接入你自己的内容源](#接入你自己的内容源)
- [HTTP API](#http-api)
- [几个关键实现](#几个关键实现)
- [部署到 NAS](#部署到-nas)
- [本地开发与测试](#本地开发与测试)
- [排错 FAQ](#排错-faq)
- [安全与合规](#安全与合规)
- [路线图](#路线图)
- [License](#license)

---

## 它是什么

hghub-studio 是一个用 Flask 写的单容器应用，解决的问题很具体：

> **我有一批自建/授权的内容源，想在家里 NAS 上像刷短剧 App 一样翻着看，看中了就把它连封面带元数据一起存到硬盘里。**

它把三件事缝合在一个 Web UI 里：

| 环节 | 做什么 |
|---|---|
| **看** | 拉取源站的目录与详情，渲染成内容站（分类、搜索、卡片、详情抽屉） |
| **播** | 9:16 竖屏播放器，上下滑动切集、断点续播、HLS 多级代理 |
| **存** | SQLite 任务队列 + ffmpeg 落盘，视频、封面、元数据三件套一起保存，可暂停、可恢复、已下载自动跳过 |

**设计取向**

- **单文件级简单**：没有前端构建、没有 ORM、没有消息队列。模板 + 原生 JS + SQLite + 一个后台线程池。`docker compose up -d` 就能跑，镜像约 300 MB（大头是 ffmpeg）。
- **源站可插拔**：抓取逻辑全在 `sources/` 下的适配器里，主程序只认三个方法（列表 / 详情 / 播放地址）。换站点只改一个 `.py`。
- **数据是你的**：所有产物是普通文件（`S01E001.mp4` + `cover.jpg` + `metadata.json`），直接能被 Emby / Jellyfin / Plex 之类识别，删掉容器也不丢。
- **不做全站爬取**：只在你在页面上明确提交的范围（整部或指定集）内下载，单次上限 100 集。默认每集间隔 1.5 秒、并发 1。

**它不是什么**

- 不是下载站、不是内容聚合器，仓库里**不含任何音视频资源**。
- 不提供绕过付费墙、鉴权或 DRM 的能力；源站以自己的凭据返回什么，它就处理什么。
- 不是 Emby / Jellyfin 的替代品——它是"把内容搬到硬盘"的那一段，播放大库还是交给专业媒体服务器。

---

## 截图

**内容站**：分类、搜索、每页条数、封面虚化；卡片直接显示 `已下 5`、`已看 3` 标记。

![首页](docs/screenshots/01-home.jpg)

**筛选**：标签与下载状态两行筛选条，可组合；基于本地全站索引，覆盖源站全部作品而不是只扫前几页。

![筛选](docs/screenshots/08-filters.jpg)

**作品详情**：封面、标签、播放量/点赞/评论、分集列表，每集可单独下载，已下载的会打标。

![详情](docs/screenshots/02-detail.jpg)

**竖屏播放器**：9:16 舞台，右侧竖排「下载本集 / 选集 / 详情」，底部切集，↑↓ 或滚轮也能切。

![播放器](docs/screenshots/03-player.jpg)

**下载队列**：视频、封面、元数据分条列进度与体积，支持取消 / 重试 / 清除已完成。

![下载队列](docs/screenshots/04-tasks.jpg)

<table>
<tr>
<td width="50%"><b>设置</b>：源站地址、源码模块、下载目录（可浏览 / 新建）、并发、间隔、编码偏好<br><img src="docs/screenshots/05-settings.jpg" alt="设置"></td>
<td width="50%"><b>运行日志</b>：内存缓冲 + 落盘轮转，可按级别过滤、下载完整日志<br><img src="docs/screenshots/06-logs.jpg" alt="日志"></td>
</tr>
<tr>
<td colspan="2"><b>封面虚化</b>：列表与详情封面打码，鼠标悬停临时看清，偏好存 localStorage<br><img src="docs/screenshots/07-blur.jpg" alt="封面虚化"></td>
</tr>
</table>

> 截图取自仓库自带的 mock 源（`tests/preview_server.py` + Big Buck Bunny 素材），不含任何真实内容。
> 复现方式见[本地开发与测试](#本地开发与测试)。

---

## 功能一览

### 浏览

- 分类 chips、关键词搜索（标题 / 标签 / 作者）、每页 24/36/48
- **页码条翻页**：底部 `‹ 上一页` + 可点选页码 + `下一页 ›`，页数多时折成 `1 2 3 4 … 82`；翻页替换列表并回到顶部，不是无限累加
- **全站索引**（`catalog_index.py`）：后台把源站所有分页扫一遍落到 `data/cache/catalog_index.json`，
  标签筛选、下载状态筛选、未下载优先排序、分页都在这份索引上做，**覆盖源站真实总数**，
  不再受「临时扫 N 页」的 960 部上限限制。索引 30 分钟自动过期并在后台重建；
  首次构建时页面提示进度，建完自动刷新，不用手动操作
- **标签筛选**：工具条下方一行标签 chips（带命中数），点一下只看该标签，再点取消；11 个以上标签自动按数量排序取前 14
- **下载状态筛选**：全部 / 未下载 / 已下载 / 部分下载，与标签可自由组合，一键「清除筛选」
- **未下载优先**（默认开）：目录按「未下载 → 部分下载 → 已下载」稳定排序，同级保持源站顺序；
  排序基于全站索引，所以源站最后一页的作品也能被排到前面；设置里可关
- 索引尚未建好时退回「扫源站前 N 页」的临时视图，并标注扫描范围（`已扫 120 部，源站还有更多`）；
  搜索走源站 search 接口，不参与索引
- 卡片展示封面、标签、集数、评分、播放量
- **封面**：走 `/api/cover` 代理，白名单按「精确域名 + 同注册域 + 源站实际返回过的域名」三重放行，
  源站换 CDN 子域不用改配置；抓取失败前端自动退避重试两次再出占位块
- 右侧详情抽屉：简介、作者、发布时间、播放/点赞/评论、分集网格
- **封面虚化**：一键给列表和详情封面打码，hover 临时恢复；状态持久化
- **进度标记**：卡片角标 `已下 N/M`、`已看 N`，详情页每集标 `已下`

### 播放

- **9:16 竖屏舞台**，按短剧 App 的观看逻辑组织：顶部返回 + 标题、右侧竖排操作栏、底部上下集
- 切集手势：舞台内**上滑下一集 / 下滑上一集**（避开底部 84px 原生控制条区域），桌面支持 `↑ ↓ ← →` 与鼠标滚轮
- 播完自动下一集；打开作品时自动续播到上次位置（偏差 > 5 秒才跳）
- 每 8 秒上报一次进度到 `data/watch.db`，暂停 / 切集 / 关播放器时补报
- HLS 走同源代理，绕开源站 CORS 与 Referer 校验；`hls.js` 本地内置不依赖 CDN，
  且改为**点播放时才懒加载**（400KB+ 不再拖慢首屏）

### 全量下载

首页顶部的控制条，一句话：**把整个目录的作品全部下到本地**，可以随时停、随时续。

- **开始 / 暂停 / 继续**：`开始全量下载` 之后按页扫源站目录、逐部取详情、把所有分集塞进队列；
  `暂停` 停在当前作品之前（已入队的当前集下完），`继续` 从断点那一页接着扫。
- **看得见的进度**：总进度条 + `已下 X / Y 集` + `速度 3.4 MB/s` + `扫描 3 / 82 页` +
  `剩余 约 2 小时` + 队列里排队/下载中/失败的数量。速度是真实字节速率（ffmpeg `total_size` 采样），
  多路并发时是合计值。
- **不重复下载**：每部作品入队前都会跳过盘上已有的分集，所以中途停掉再开、或者重启容器后继续，
  不会把已经下好的再下一遍。
- **断点落盘**：扫描进度写在 `data/batch.json`，服务重启后停在暂停态，点「继续」接着扫。
- **共用一条队列**：全量下载只是“往队列里塞”，下载仍由原来的队列按 `workers` 并发执行，
  和手动下载不会互相抢带宽、也不会撞车。
- **视频不和封面抢槽**：封面/元数据走独立的小线程池，视频独占下载槽，
  所以即使目录里还有大量封面待补，视频也会一直下、速度一直有数。

### 自动追更

首页「全量下载」下方的控制条，一句话：**源站有新作品 / 新分集时自动入队下载**。

- **开启 / 关闭 / 立即检查**：三个按钮都在控制条上；旁边实时显示跟踪作品数、上次/下次检查时间、
  上轮结果（新 N 部 · 更新 N 部 · 入队 N 集）。
- **首轮只建基线**：第一次开启只记录现有作品的集数，**不下载存量内容**；之后的每轮扫描
  才把新作品（全部集数）和已知作品的新增集入队，不会一开开关就全量下载。
- **定时扫描**：默认每 30 分钟扫源站前 3 页（间隔/页数/每轮上限都在设置里可调），
  每部之间按 `delay_seconds` 限速；与全量下载互斥，batch 在跑时本轮自动跳过。
- **共用一条队列**：和全量下载同一取向——只负责「发现 + 入队」，去重、暂停、失败重试都在原队列里。
- **断点落盘**：基线与运行状态写 `data/auto.json`，重启不丢；超出每轮上限的作品顺延到下一轮，不会漏。
- **接口**：`GET /api/auto`、`POST /api/auto/toggle`、`POST /api/auto/scan`（可传 `reset: true` 重建基线）。

### 下载

- **整部下载 / 选集下载 / 边看边下**：播放器右侧「下载本集」是显式按钮，点了才入队，播放不中断；
  按钮实时反映 `排队中 → 37% → 已下载`，失败可点重试
- **队列**：SQLite 持久化（重启不丢任务），显示进度、速度、体积、错误
- **暂停 / 继续**：顶栏一键停整条队列——正在下的那集下完才停，不会留下半截文件；
  暂停状态由后端持有，换设备/刷新页面仍能看到当前是暂停还是运行
- **不重复下载**：入队前扫盘，`S01E***.mp4` 且 ≥ 1 MB 视为已存在并跳过，响应里 `skipped` 给出数量；
  确实要重下可传 `force: true`
- **三件套**：`S01E001.mp4` + `cover.jpg` + `metadata.json`；封面如果是 AES 加密的也能解
- **失败自动重试**：网络抖动、`ffmpeg` 超时这类可恢复的错，按 15s → 60s → 180s 退避重试，
  最多 3 次，退避期间任务仍留在队列里（界面显示「排队中 · 第 N 次重试」）；
  「没有可用的播放地址」「HTTP 404」这类确定性错误不重试，直接判失败，不白烧带宽
- **手动重下失败资源**：队列抽屉底部「重试失败 (N)」一键把全部失败任务放回队列，
  单条失败任务右侧也有「重新下载」；重试会重置次数，所以又能自动退避重试一轮
- `ffmpeg` 走 `-f mp4` 直出，避免 `.mp4.part` 报 `Invalid argument`

### 运维

- **运行日志**：内存最近 1200 条 + `data/logs/app.log`（2 MB × 3 轮转）+ 容器 stdout，页面抽屉实时看
- **版本可见**：顶栏标题旁显示 `v2.6.0`，与镜像标签、`/api/bootstrap` 的 `version` 同源
- **前端不缓存**：HTML 发 `no-store`，静态资源带 `?v=<版本号>`，升级后不会"改了看不到"
- **健康检查**：`/healthz` + Dockerfile `HEALTHCHECK`，compose 里可直接依赖
- **可选 Basic Auth**：`WEB_USER` / `WEB_PASS` 两个环境变量，局域网暴露时建议开
- **单容器**：waitress 起 24 线程，无反向代理也能直接跑

---

## 架构

```mermaid
flowchart LR
    subgraph browser[浏览器]
        UI[index.html + app.js<br/>原生 JS，无构建]
    end

    subgraph app[Flask / waitress 容器]
        API[app.py<br/>路由 + SSRF 白名单]
        CI[catalog_index.py<br/>全站目录索引]
        CC[catalog_cache.py<br/>三级缓存 + 回退扫描]
        EN[enrich.py<br/>库状态标记]
        AUTO[auto.py<br/>自动追更]
        SRC[sources/*.py<br/>源适配器（可插拔）]
        HLS[hls.py<br/>m3u8 重写 / 分片代理]
        TQ[tasks.py<br/>SQLite 队列 + worker]
        LIB[library.py<br/>路径 / 封面解密 / 元数据]
        LOG[logs.py<br/>内存 + 轮转文件]
        WATCH[progress.py<br/>观看进度]
    end

    subgraph storage[挂载卷]
        D[/data<br/>settings.json · tasks.db · watch.db · logs · cache/]
        M[/media<br/>library/剧名/S01E001.mp4]
    end

    UPSTREAM[(内容源站<br/>目录 API · 播放地址)]
    CDN[(视频 / 封面 CDN)]

    UI -->|JSON| API
    API --> CC --> SRC --> UPSTREAM
    API --> EN
    API --> AUTO --> SRC
    API --> HLS
    UI -->|video src| HLS --> CDN
    API --> TQ
    TQ -->|ffmpeg| CDN
    TQ --> LIB
    TQ --> M
    API --> WATCH
    API --> LOG
    API --> D
    LIB --> D
```

**为什么这样切**

| 模块 | 职责 | 关键约束 |
|---|---|---|
| `app.py` | HTTP 路由、模板注入、Basic Auth（恒时比较）、SSRF 校验、限流式入队 | 不碰 ffmpeg，只入队 |
| `catalog_cache.py` | 目录三级缓存（内存/磁盘快照/源站）、筛选扫页、未下载优先排序 | 源工厂由 app 启动时注入，不反向依赖 app |
| `enrich.py` | 给目录/详情条目并发补「已下载/已观看」标记 | 只依赖 library 与 progress |
| `auto.py` | 自动追更：定时扫源站前 N 页，新作品/新集入队；首轮只建基线 | 只入队不下载，状态在 `data/auto.json` |
| `sources/*.py` | 把某个站点的接口翻译成统一契约 | 只依赖 `requests`，产出纯 dict |
| `hls.py` | 拉 m3u8 → 重写每一行 URL 为 `/api/hls?u=...` → 返回；分片直通 | 只允许公网主机，回环/内网默认拒绝 |
| `tasks.py` | 一个后台线程 + 条件变量，claim → 下载 → 更新进度；`paused` 在 claim 处拦截；顺带采样字节速率给全量下载汇总 | 状态全在 `tasks.db`，可重启恢复 |
| `batch.py` | 全量下载调度：逐页扫目录 → 逐部取详情 → 整部入队，可暂停可续跑 | 只入队不下载，状态在 `data/batch.json` |
| `library.py` | 目录名净化、分集文件名、已下载扫描、封面解密缓存、metadata 组装 | 所有路径最终解析在 `/media` 之下 |
| `progress.py` | 每集观看位置与完成标记 | 独立 `watch.db`，掉了不影响下载 |
| `logs.py` | 统一日志入口，三路输出 | 2 MB × 3 轮转，避免塞爆 NAS 系统盘 |

**一次下载的时序**

```
浏览器 POST /api/download {media_id, episodes:"all"}
  → app.py 校验 → sources.get_detail() 取分集
  → 扫 /media 里已存在的 S01E***.mp4 → 过滤
  → tasks.enqueue() 写 tasks.db（video / cover / metadata 三类任务）
  → 响应 {count, requested, skipped, task_ids, work_dir}

后台 worker 循环
  → claim 下一条 pending（paused 时卡在这里）
  → HTTP 拉流 → ffmpeg -f mp4 转封装落盘 → 逐行解析 progress 更新百分比
  → 完成后回写 size / 状态，写日志
```

---

## 快速开始

### 方式一：直接用镜像（最快）

镜像已发布到 Docker Hub（公开仓库，无需登录）：`yeweilong/hghub-studio:latest`

```bash
mkdir -p hghub-studio && cd hghub-studio
curl -O https://raw.githubusercontent.com/yeweilong2020/hghub-studio/main/deploy/docker-compose.hub.yml
mv docker-compose.hub.yml docker-compose.yml
# 改两处：image 换成上面那个地址；volumes 里 /vol1/1000 换成你自己的下载根目录
docker compose up -d
```

打开 `http://<NAS_IP>:8321`。

### 方式二：源码构建（想改代码）

```bash
git clone https://github.com/yeweilong2020/hghub-studio.git
cd hghub-studio
cp .env.example .env      # 改端口、下载目录、是否开登录
docker compose up -d --build
```

打开 `http://<NAS_IP>:8080`（`.env` 里 `WEB_PORT` 可改）。

### 方式三：本机直接跑（开发）

```bash
python3 -m venv .venv
.venv/Scripts/pip install -r requirements.txt    # Windows
# .venv/bin/pip install -r requirements.txt      # Linux / macOS

PYTHONPATH=. .venv/Scripts/python.exe tests/preview_server.py
# → http://127.0.0.1:18091   （mock 源 + 可播放示例视频，不需要外网）
```

> 需要 `ffmpeg` 才能真下载。Windows 用 `winget install Gyan.FFmpeg`，macOS `brew install ffmpeg`，
> Debian/Ubuntu `apt install ffmpeg`。只浏览和播放不需要 ffmpeg。

---

## 首次配置

进入页面后点右上角**设置**：

| 步骤 | 说明 |
|---|---|
| 1. 源站地址 | 你的内容源根地址，例如 `https://your-source.example.com`（必须带 `http(s)://`） |
| 2. 源码模块 | 默认 `sources.huangguo_source`；换成自己的适配器就填 `sources.你的模块名` |
| 3. 下载目录 | 相对 `/media` 的子目录，点「浏览」可在容器内浏览 / 新建 |
| 4. 并发 / 间隔 | 默认 1 并发、1.5 秒间隔；源站扛得住可以调 2 并发 |
| 5. 保存 | 立即生效，写入 `data/settings.json` |

设置保存前会做校验：`base_url` 必须是合法 http(s)、`source_module` 只允许字母数字下划线点、
下载子目录不允许 `..` 穿越。校验失败返回 400 并在页面提示。

---

## 配置项

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATA_DIR` | `./data` | 设置、任务库、观看进度、日志、封面缓存 |
| `MEDIA_ROOT` | `./media` | 下载根目录，页面里选的子目录都在它下面 |
| `PORT` | `8080` | 容器内监听端口（compose 里映射到宿主机） |
| `WEB_USER` / `WEB_PASS` | 空 | 同时非空才启用 Basic Auth |
| `ALLOW_PRIVATE_HOSTS` | `0` | 允许 `/api/hls` 代理内网/回环地址；**仅本地测试用** |
| `BUILTIN_SOURCES_DIR` | `/app/sources.builtin` | 内置源回退目录 |
| `TZ` | `Asia/Shanghai` | 容器时区，影响日志与任务时间戳 |
| `APT_MIRROR` / `PIP_INDEX` | 阿里云 | **构建期**镜像源；海外网络置空走官方源 |

### `data/settings.json`

| 字段 | 类型 | 说明 |
|---|---|---|
| `base_url` | str | 源站根地址 |
| `referer` | str | 请求源站时带的 Referer，多数源会校验 |
| `source_module` | str | 适配器模块路径，热加载（按文件 mtime） |
| `library_subdir` | str | 下载子目录（相对 `MEDIA_ROOT`），默认 `library` |
| `workers` | 1\|2 | 并发下载数 |
| `delay_seconds` | float | 每集之间额外 sleep，默认 1.5 |
| `codec_prefer` | `h264`\|`hevc` | 多码流时优先选哪个 |
| `cover_key` / `cover_iv` | str | 封面 AES-128-CBC 的 key / iv（明文图片会自动识别） |
| `cover_hosts` | [str] | `/api/cover` 允许拉取的域名白名单 |
| `categories` | [{id,label}] | 顶部分类 chips |
| `fanout_limit` | int | 单次下载最多多少集，默认 100 |
| `undownloaded_first` | bool | 未下载优先排序，默认 `true` |
| `auto_download` | bool | 自动追更开关，默认 `false`（页面控制条切换） |
| `auto_interval_minutes` | int | 追更间隔，5..1440，默认 30 |
| `auto_scan_pages` | int | 每轮追更扫源站前 N 页，1..20，默认 3 |
| `auto_max_per_scan` | int | 每轮最多入队多少部作品，1..500，默认 50；超出顺延下轮 |
| `authorization_reference` | str | 自用备注（合同号/授权单号），不参与鉴权 |

---

## 落盘结构与数据文件

```
/media/library/
└── 某部剧的名字/
    ├── cover.jpg
    ├── metadata.json
    ├── S01E001.mp4
    └── S01E002.mp4
```

- **目录名只用作品标题**（净化掉 `/\:*?"<>|` 和长度截断，最长 60 字符），不带任何数据库编号前缀。
  老版本留下的 `06221_剧名` 目录，会在下次下载同一作品时自动改名迁移，不会落第二份。
- **分集命名** `S01E%03d.mp4`，兼容 Emby / Jellyfin / Plex 的剧集刮削。
- `metadata.json`：源地址、适配器模块名、作品 ID、抓取时间、授权备注、完整详情
  （标题/简介/标签/作者/统计/分集）、实际落盘文件清单。

运行数据都在 `DATA_DIR`：

| 文件 | 用途 |
|---|---|
| `settings.json` | 见上一节 |
| `tasks.db` | 下载队列与历史任务（含 progress / size / error / paused） |
| `watch.db` | 观看进度：每部作品看到第几集、第几秒、是否看完 |
| `logs/app.log` | 运行日志，2 MB × 3 轮转 |
| `cache/covers/` | 解密后的封面缓存（按 URL 哈希命名） |

---

## 接入你自己的内容源

适配器是一个普通 Python 模块，暴露一个 `Source` 类，实现三个方法。复制模板开始：

```bash
cp sources/custom_source.py.example sources/custom_source.py
# 在设置里把「源码模块」改成 sources.custom_source
```

```python
class Source:
    def __init__(self, settings):
        self.settings = settings          # dict，含 base_url / referer / codec_prefer …
        self.base = settings["base_url"].rstrip("/")

    def list_items(self, page, size, category=None, query=None, sort=None): ...
    def get_detail(self, media_id): ...
    def resolve_play(self, media_id, episode): ...
```

### 数据契约

`list_items(...)` 返回：

```json
{
  "items": [
    {
      "id": "12",
      "title": "作品标题",
      "cover": {"raw": "https://cdn.example.com/a.jpg", "url": "/api/cover?u=https%3A%2F%2F..."},
      "description": "一句话简介",
      "tags": ["都市", "逆袭"],
      "score": 9.1,
      "episode_count": 21,
      "finished": true,
      "author": "作者名",
      "stats": {"plays": 123000, "likes": 4567}
    }
  ],
  "page": 1, "pages": 10, "total": 200
}
```

`get_detail(media_id)` 返回一张卡片，额外带分集：

```json
{"episodes": [{"episode": 1, "title": "第 1 集", "duration": 120}], "category": "都市"}
```

`resolve_play(media_id, episode)` 返回播放地址（主程序会自动套上 `/api/hls` 代理）：

```json
{"streams": [{"codec": "h264", "url": "https://cdn.example.com/x/index.m3u8"}], "duration": 120}
```

**约定**

- `cover.url` 若为空，主程序会用 `cover.raw` 拼一个 `/api/cover?u=` 代理链接。
- 封面是 AES 加密的就配 `cover_key` / `cover_iv`；已经是明文图片的会自动跳过解密。
- 适配器抛 `SourceError(msg, code=...)` 会被渲染成页面上的「源站读取失败」+ 原始信息。
- 适配器模块名只能用字母/数字/下划线/点，防止任意 import。
- 改完文件不用重启：保存设置或刷新页面时按 mtime 重新加载。

---

## HTTP API

所有接口返回 JSON（页面本身是 `/`）。`/api/hls`、`/api/cover` 返回二进制/文本流。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查，容器 `HEALTHCHECK` 用它 |
| GET | `/api/bootstrap` | 设置、分类、`version`、`authorized` |
| GET | `/api/catalog?page=&size=&category=&q=&sort=` | 目录列表 |
| GET | `/api/catalog?...&tag=都市&state=undownloaded&scan=5` | 筛选模式：`tag` 可逗号分隔多个（AND）；`state` 取 `all`/`downloaded`/`partial`/`undownloaded`；`scan` 为扫描页数（默认 5，上限 20） |
| GET | `/api/media/<id>` | 详情 + 分集 + 已下载/已观看标记 |
| GET | `/api/play/<id>/<ep>` | 解析播放地址，返回已代理的 URL |
| GET | `/api/cover?u=` | 封面代理（解密 + 缓存 + 域名白名单） |
| GET | `/api/hls?u=` | m3u8 重写 / 分片 / mp4 代理（SSRF 白名单） |
| POST | `/api/download` | `{media_id, episodes:"all"\|[1,2], force?}` |
| GET | `/api/tasks?limit=` | 队列与进度、`paused` 状态 |
| POST | `/api/tasks/<id>/cancel` | 取消单条任务 |
| POST | `/api/tasks/clear` | 清除已完成 / 失败 / 取消 |
| POST | `/api/tasks/retry` | `{ids?: [...]}`，把失败任务放回队列；不传 `ids` 就是全部失败任务 |
| POST | `/api/tasks/pause` | `{paused: true\|false}`，暂停 / 继续整条队列 |
| GET | `/api/batch` | 全量下载状态：`status` / `phase` / `page` / `pages` / `percent` / `speed` / `eta_seconds` / 队列计数 |
| POST | `/api/batch/start` | 开始全量下载；已在暂停态则继续 |
| POST | `/api/batch/pause` | `{paused: true\|false}`，暂停 / 继续（会连带暂停下载队列） |
| GET | `/api/auto` | 自动追更状态：`enabled` / `scanning` / `baseline_done` / `known_count` / `last_result` / `next_scan_at` |
| POST | `/api/auto/toggle` | `{enabled: true\|false}`，开关自动追更（首轮只建基线） |
| POST | `/api/auto/scan` | `{reset?: true}`，立即检查一轮；`reset` 重建基线 |
| POST | `/api/library/status` | `{ids: [...]}` 批量查已下载分集与观看位置 |
| GET | `/api/progress?ids=` | 读观看进度 |
| POST | `/api/progress` | 写观看进度 `{media_id, episode, position, duration}` |
| GET | `/api/logs?limit=&level=` | 最近日志 |
| GET | `/api/logs/file` | 下载完整日志文件 |
| POST | `/api/logs/clear` | 清空内存日志视图 |
| GET | `/api/settings` / POST | 读取 / 保存设置（保存前校验） |
| GET | `/api/dirs?path=` / POST | 浏览 / 新建下载子目录 |

### 用 curl 驱动

```bash
BASE=http://127.0.0.1:8321

# 1. 看目录
curl -s "$BASE/api/catalog?page=1&size=12" | jq '.total, (.items[0] | {id, title})'

# 2. 整部入队（已下载的会自动跳过）
curl -s -X POST "$BASE/api/download" -H 'Content-Type: application/json' \
     -d '{"media_id":"12","episodes":"all"}'

# 3. 只下第 3、4 集
curl -s -X POST "$BASE/api/download" -H 'Content-Type: application/json' \
     -d '{"media_id":"12","episodes":[3,4]}'

# 4. 看队列
curl -s "$BASE/api/tasks?limit=10" | jq '.paused, (.tasks[] | {episode, progress, state})'

# 5. 暂停 / 继续
curl -s -X POST "$BASE/api/tasks/pause" -H 'Content-Type: application/json' -d '{"paused":true}'
curl -s -X POST "$BASE/api/tasks/pause" -H 'Content-Type: application/json' -d '{"paused":false}'

# 6. 标签筛选 + 只留未下载的，返回里带扫描范围与标签分布
curl -s "$BASE/api/catalog?page=1&size=24&tag=都市&state=undownloaded&scan=8" \
  | jq '{total, scanned, exhausted, pages, tags: .tags[:5]}'

# 7. 日志
curl -s "$BASE/api/logs?limit=20&level=WARNING" | jq '.items[].message'
```

---

## 几个关键实现

**三层缓存与并发控制**（`catalog_cache.py` + `library.py` + `hls.py`）

源站是远端分页接口，高峰期单次列表请求要几秒。为了让"点一下"不等，做了分层：

| 层 | 位置 | TTL / 容量 | 作用 |
|---|---|---|---|
| 内存分页 | `_page_cache` | 180s / 240 条 | 来回切分类、换页不重复打源站 |
| 磁盘快照 | `data/cache/catalog_snapshot.json` | 15 分钟 / 40 组 | 冷启动、重启容器后先秒回上次结果（`stale: true`），后台线程刷新 |
| 作品详情 | `_detail_cache` | 300s / 200 条 | 点卡片不再实时打源站；已下载/已看状态每次重算，不会陈旧 |
| 封面 | `data/cache/covers/` | 永久 + 浏览器 7 天 | 键只取 `host + path`，忽略签名参数，换签名照样命中 |
| 库索引 | `data/cache/library_index.json` | 逐条 300s | 「已下载」不再 stat 云盘：逐条记录、不扫全库，未命中交后台补 |

配套的几个"别把线程耗光"的处理：

- 封面与分片都用**共享 `requests.Session`**（连接池 32/64），不再每张图重新 TLS 握手；
- 封面超时 `(3.05, 8)`，抓不到就快速失败（前端出占位块），不再挂 25 秒；
- `waitress --threads=24`，几十张封面并发时不挤占接口线程；
- 「已下载」判断走库索引（逐条缓存 + 后台扫描，最多 4 并发），**不做整库扫描**：
  云盘上全量 `scandir` 会占住 FUSE，把其它请求一起拖死，这一点踩过坑；
- 筛选扫页并发 4 路，5 页从 5 个往返压到 2 个；某页失败就用已扫到的结果，不整体报错。

**HLS 同源代理与 SSRF 白名单**（`hls.py`）
播放器不直接连源站 CDN：`/api/play` 返回 `/api/hls?u=<原始 m3u8>`，代理拉回播放列表后**逐行重写**
其中的分片、嵌套 m3u8、`EXT-X-KEY` 地址，全部再套一层 `/api/hls?u=`。这样 CORS、Referer、
加密 key 的相对路径都统一在服务端处理。白名单只封回环 / 链路本地 / 保留地址，
公网主机放行（CDN 域名事先不可知）；本地联调用 `ALLOW_PRIVATE_HOSTS=1` 放开。

**封面解密**（`aes.py` + `library.py`）
不引入 C 扩展：`aes.py` 是纯 Python 的 AES-128-CBC 实现，解出来的图按 URL 哈希缓存到
`data/cache/covers/`，二次访问直接读盘。明文图片（JPEG/PNG/WebP magic）会被识别并跳过解密。

**暂停语义**（`tasks.py`）
`paused` 不是在下载中途 kill 进程，而是在 `_claim()` 领取下一条时拦截——**当前这一集一定会下完**，
不会留下半截文件。`set_paused()` 通过同一个条件变量唤醒/阻塞 worker，所以恢复是立即的，
状态写在库里，多端看到的一致。

**去重**（`library.py` + `app.py`）
入队前扫目标目录，`S01E***.mp4` 且 ≥ 1 MB 计为已下载（`< 1 MB` 视为上次中断的残 file，会重下）。
`cover.jpg` / `metadata.json` 已存在则不重复入队。响应里 `skipped` 是跳过数，`force: true` 可强制重下。

**全量下载为什么不另建一套下载器**（`batch.py`）
全量下载只做两件事：扫目录、把作品拆成分集塞进现有队列。真正的下载、并发、去重、失败重试
全部复用 `tasks.py`。这样暂停语义只有一处（队列的 `paused` 拦在 claim 上），不会出现
"两套下载器抢带宽 / 同一集下两遍"。进度条按队列里的 `done+failed / 全部` 算，
所以中途取消几条任务也会体现在进度上；扫描阶段总集数还会继续涨，占比按**高水位**显示，
不会出现"越下进度越少"。

**筛选为什么要"扫页"**（`catalog_cache.py`）
源站只有远端分页，没有服务端的标签/下载状态过滤，而「已下载」这个状态只存在于本地磁盘。
所以筛选模式的做法是：**先扫源站前 N 页（默认 5 页）→ 逐项补本地库状态 → 内存里过滤 → 再按页切片**。
返回里带 `scanned`（扫了多少部）、`exhausted`（源站是否已扫完）、`tags`（当前扫描范围的标签分布），
前端据此显示「已扫 30 部，源站已扫完」；还有没扫的页时，页码条下方会多出「再扫 5 页继续找」，
`scan` 参数一路加到 20 页为止。源站分页有 180 秒 TTL 缓存，扫描按 4 路并发，来回切标签不会把源站打爆。

**断点续播**（`progress.py` + `app.js`）
播放中每 8 秒 `POST /api/progress`，`pause` / `ended` / 切集时补报。打开作品时读回，
位置偏差 > 5 秒才 seek，避免"刚开头就跳"和频繁抖动。

**日志三路输出**（`logs.py`）
内存环形缓冲（1200 条，页面抽屉秒开）+ 文件轮转（2 MB × 3）+ stdout（`docker logs` 可见）。
高峰期不会因为页面轮询把 NAS 系统盘写满。

**前端不缓存**（`app.py` + `index.html`）
HTML 响应 `Cache-Control: no-store`；`style.css` / `app.js` / `hls.min.js` 都带 `?v={{version}}`。
版本号在 `app.py` 顶部 `APP_VERSION`，改完重启容器即全链路刷新。

---

## 部署到 NAS

### 飞牛 fnOS / 群晖 / Unraid 通用要点

1. **下载目录指到大容量存储池**，别留在系统盘：
   `MEDIA_ROOT` 对应宿主机绝对路径，例如 `/vol1/1000/media/hghub`。
2. **端口别撞车**：8080 常被 qbittorrent 占用，示例里用 `8321:8080`。
3. **权限**：容器以 root 跑（写 `/media` 需要），但如果宿主机目录属主严格，
   必要时 `chown -R 1000:1000 /你的下载目录`。
4. **构建慢**：Dockerfile 默认把 apt / pip 换到阿里云镜像源（`APT_MIRROR` / `PIP_INDEX`），
   海外环境在 `.env` 里把这两项置为空串即可走官方源。
5. **反向代理**：要用 Nginx / Traefik 套域名，记得放开大 body 和长连接——
   视频走 `/api/hls` 是流式转发，`proxy_buffering off;` 更顺。

### 从本机推送到 NAS（一条命令）

仓库带两个部署脚本，都走环境变量取凭据，不含任何硬编码地址：

```bash
# SSH/SFTP + 远端 docker compose 重建（推荐）
NAS_HOST=192.168.1.10 NAS_USER=admin NAS_PASS='你的密码' \
NAS_DIR=/vol1/1000/docker/hghub-studio \
python deploy/ssh_deploy.py all      # upload / build / verify / image / all

# 纯 bash 版（scp + ssh，支持密钥或密码）
SSH_PASSWORD='你的密码' ./deploy.sh --host 192.168.1.10 --user admin
./deploy.sh --host 192.168.1.10 --user admin --key ~/.ssh/id_ed25519
```

`ssh_deploy.py` 会做：递归收集 `templates/ static/ sources/` → SFTP 上传到临时目录 →
`sudo` 备份旧文件后落盘 → **逐文件 sha256 校验** → 远端 `docker compose up -d --build` →
轮询健康状态。任何一步失败都会打印远端日志并退出非 0。

### 推到自己的 Docker Hub

```bash
NAS_HOST=... NAS_USER=... NAS_PASS=... \
DH_USER=yourname DH_TOKEN=dckr_pat_xxx IMAGE_NAME=hghub-studio TAG=20261127 \
python deploy/push_dockerhub.py
```

token 只经 stdin 传给 `docker login`，不会出现在命令行和进程列表里。

### 推回 GitHub（git 协议不可用时）

如果所在网络拦截了 `github.com:443` 的 git 协议（`CONNECT tunnel failed`），
而 `api.github.com` 仍可访问，用 Git Data API 绕过：

```bash
GITHUB_TOKEN=ghp_xxx GH_REPO=yourname/hghub-studio python deploy/push_github.py
```

它会按 `git ls-files` 逐个上传 blob → 建 tree → 建 commit → 移动分支指针，
可反复执行（每次以当前 HEAD 的提交信息为准）。注意它只同步文件内容，
本地 `git log` 与远端 SHA 不共享历史，需要强一致时请在自己机器上 `git push`。

---

## 本地开发与测试

### 端到端自检（85 项）

```bash
PYTHONPATH=. .venv/Scripts/python.exe tests/e2e.py
```

跑在一个临时目录里，用 `tests/mock_upstream.py` 当源站、假 ffmpeg 当下载器，覆盖：

- 目录 / 详情 / 封面代理 / 域名白名单拦截
- m3u8 代理、播放列表重写、分片代理、**`hls.min.js` 可访问且体积正常**（线上播放失效的经典坑）
- 入队 → 落盘 → 目录名不带编号 → 三件套齐全 → 元数据内容
- 已下载跳过、`skipped` 计数、详情页 `已下` 标记
- 观看进度写入 / 读回 / `看到第几集`
- 日志有下载与启动记录
- 暂停后**不领取**新任务、继续后**跑完**、列表接口如实反映 `paused`
- 标签筛选只命中带该标签的作品、不存在的标签筛出空、标签 + 下载状态组合、筛选结果分页
- 未下载优先排序（默认开、排序正确、可关、关后回源站顺序）
- 自动追更（默认关、可开关、首轮只建基线不入队、基线记录作品数）

```
85 checks, 0 failed
ALL CHECKS PASSED
```

### 单测 / API 测试与静态检查

```bash
.venv/Scripts/python.exe -m pytest     # 23 个用例：aes/settings/catalog_cache/hls 纯函数 + Flask test client API
.venv/Scripts/python.exe -m ruff check .   # 静态检查，配置在 pyproject.toml
```

CI（`.github/workflows/ci.yml`）在 ubuntu / windows 上跑 ruff + pytest + e2e 三件套。
依赖区间约束在 `requirements.txt`，可复现构建用 `requirements-lock.txt`。

### 交互预览（不需要外网）

```bash
PYTHONPATH=. .venv/Scripts/python.exe tests/preview_server.py   # http://127.0.0.1:18091
```

mock 源生成 30 部作品，封面是本地 `tests/assets/demo.mp4` 的首帧，播放走真实 HLS 链路，
下载用假 ffmpeg 直接复制示例视频，所以整条链路都能点。

### 重新生成 README 截图

```bash
# 1. 预览服务已在 18091
# 2. 无头 Chrome 开调试端口
chrome --headless=new --remote-debugging-port=9223 --window-size=1440,940 about:blank
# 3. 截图（产物在 docs/screenshots/）
python tests/shots.py
```

### 线上实例快速体检

```bash
python tests/live_download_check.py http://127.0.0.1:8321     # 或 NAS_HOST=... 的地址
```

会按真实源站跑一遍"取目录 → 入队一集 → 等完成 → 校验文件体积"。

---

## 排错 FAQ

**页面能开，目录报「源站读取失败」**
源站不可达或被墙。先在容器里直连验证：
`docker exec -it hghub-studio curl -s "<base_url>/api/videos?page=1&size=1" | head -c 300`。

**点一下要等好几秒、封面一直转圈**
先确认版本 ≥ 2.3.1（顶栏版本号）。旧版本有四个叠加问题：封面按完整 URL 做缓存键
（源站签名一变就全量重抓）、每张图新建连接且超时 25 秒、worker 线程只有 8 个、
详情与目录无缓存。2.3.1 起改成「键忽略签名 + 连接池 + 8 秒快速失败 + 24 线程 +
目录快照」，首屏命中快照、封面命中磁盘缓存，正常情况应当是秒开。

自检两步：
```bash
# 1. 封面是否已在本地缓存（第二次应当 200/304 且几毫秒）
curl -s -o /dev/null -w "%{http_code} %{time_total}s\n" "<本地地址>/api/cover?u=<封面地址>"
# 2. 目录快照是否生效（冷启动首次返回 stale:true）
curl -s "<本地地址>/api/catalog?page=1&size=24&category=all" | jq '.stale'
```
如果封面仍然每次都慢，多半是源站本身限速：`docker logs hghub-studio | grep 封面` 能看到
「封面抓取失败」，此时页面会显示占位块而不是卡住整页。

**播放一直转圈 / 黑屏**
按顺序看：① 页面「日志」里有没有 403；② `curl -I http://<host>:8321/static/vendor/hls.min.js`
是不是 200 且 > 100 KB（缺它播放器必然不工作）；③ 分片域名是否被 `/api/hls` 拒绝——
本地/内网源站要开 `ALLOW_PRIVATE_HOSTS=1`。

**下载报 `ffmpeg 失败`**
容器里 `docker exec hghub-studio ffmpeg -version`。自定义镜像记得装 ffmpeg。
早期版本 `.mp4.part` 的 `Invalid argument` 已通过 `-f mp4` 修复。

**下载卡在 0%，队列不动**
看顶栏是不是处于「暂停下载」状态（后端持有状态，刷新页面也会保持）。

**改了 `sources/*.py` 不生效**
确认容器里挂的是同一份（`docker exec hghub-studio ls -l /app/sources`）；
保存设置或刷新页面会按 mtime 重新加载。镜像内置了 `/app/sources.builtin` 兜底，
即使把空目录挂到 `/app/sources` 也不会报「找不到源码模块」。

**筛选结果为什么不是全部作品**
源站只有远端分页，「已下载」又是本地磁盘状态，所以筛选只能覆盖已经扫描到的范围。
筛选条下方会写明 `命中 N 部（已扫 M 部…）`；没扫完时页码条下方是「再扫 5 页继续找」，
每点一次多扫 5 页（上限 20 页）。想筛得更全就先在首页多翻几页、或用搜索把范围缩小再筛。

**升级后页面还是旧的**
HTML 是 `no-store`、静态资源带版本号，硬刷新一次即可（`Ctrl/Cmd + Shift + R`）。

**群晖 / fnOS 写盘权限错误**
`data/`、`media/` 必须容器可写；`chown -R 1000:1000` 或改用 root 运行。

---

## 安全与合规

- **不做全站枚举**：只处理你在页面上明确提交的范围，单次上限 `fanout_limit = 100` 集。
- **SSRF 防护**：`/api/hls` 只允许公网主机，回环 / 链路本地 / 保留地址一律拒绝；
  封面另有 `cover_hosts` 域名白名单。
- **路径穿越防护**：`library_subdir` 禁止 `..`，最终路径恒在 `MEDIA_ROOT` 之下。
- **模块名白名单**：`source_module` 只允许 `[A-Za-z0-9_.]`，避免任意 import。
- **凭据不入库**：仓库里没有任何账号、密码、token、cookie；部署脚本全部从环境变量取。
- **建议开启 Basic Auth**：`WEB_USER` / `WEB_PASS` 都填上，或只在局域网内使用。

> **合规声明**
> 本项目只提供工具，不含任何内容资源，也不提供绕过授权、付费墙或 DRM 的手段。
> 使用者须自行确认对所处理内容拥有合法权利（自有版权、已获授权、或法律允许的个人使用），
> 并自行承担使用后果。请勿用于二次分发或商业转售。

---

## 路线图

- [ ] 多源并发聚合（同时挂多个适配器，目录合并去重）
- [ ] 下载限速与时间段限速（夜间满速）
- [ ] 剧集自动刮削 / 生成 NFO，直接给 Emby 用
- [ ] 移动端 PWA（添加到主屏、离线壳）
- [ ] 队列优先级与手动排序
- [ ] 更完整的适配器示例（分页游标型、需要登录态型）

---

## 致谢

- [hls.js](https://github.com/video-dev/hls.js) —— 本地内置，无 CDN 依赖
- [Flask](https://flask.palletsprojects.com/) / [waitress](https://github.com/Pylons/waitress) / [ffmpeg](https://ffmpeg.org/)
- mock 素材 [Big Buck Bunny](https://peach.blender.org/)（CC-BY 3.0，Blender Foundation）

## License

[MIT](LICENSE) © 2026 Yeweilong

> AI生成
