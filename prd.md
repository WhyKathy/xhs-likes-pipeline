# PRD：小红书点赞笔记采集与知识库归档流水线

## 文档信息

| 项 | 内容 |
| --- | --- |
| 文档版本 | V1.6.1 |
| 状态 | 一期已交付（v1.0.0，806 条全量归档完成） |
| 日期 | 2026-11-29 |
| 覆盖范围 | 一期：采集—OCR—分类建议—人工闸门；二期：汇总入库（设计稿） |
| 读者 | 开发协作者、后续维护者 |
| 上游文档 | [project-outline.md](./project-outline.md)（为什么做、做到什么算完、什么情况停手） |
| 下游文档 | [docs/流程规范.md](./docs/流程规范.md)（怎么改、怎么发） |

**本文件是唯一需求源。** Issue 只是它的拆分，不得定义本文档之外的新需求；想加功能先改这里，再进任务流程（见流程规范 §3）。

### 0.1 变更记录

| 版本 | 日期 | 变更摘要 | 落点 |
| --- | --- | --- | --- |
| V1.0 | 2026-11-28 | 初版：问题定义、取数驱动、目录契约、接口契约、验收标准 | §1–§8 |
| V1.1 | 2026-11-28 | 投递改「受理即返回」；补 `meta` 字段与状态枚举 | §6.2 §7.1 |
| V1.2 | 2026-11-28 | 章节重构；补视频笔记分支 | §6.6 |
| V1.3 | 2026-11-28 | 确立取数驱动；`migrate_targets` 改为数组；补视频分支 | §6.5 |
| V1.4 | 2026-11-28 | 重写取数架构：`__INITIAL_STATE__` 直取 + 旁听挖 token；评论降级为被动旁听；新增参考实现 | §5.3 §13 |
| V1.5 | 2026-11-28 | 按实现回填：新增 `/v1/comments`、`/v1/revive`、`/v1/dead`；D4/D5 定稿；服务端零第三方依赖；OCR/LLM 降级策略 | §7 §11 |
| V1.6 | 2026-11-29 | 用 806 条真实采集结果回填，修正三处「文档说 A、实际是 B」：① 节奏保护不是「≥3s 间隔」而是**速率上限**（固定间隔会被处理耗时吞掉，视频密集段吞吐翻倍）；② 消费顺序恒等于点赞时间线是**形态特征**，必须打散；③ 单条「暂时无法浏览」与「要求验证」必须分流，否则一条过期 token 让整轮停机。另补 AC-18…AC-20、口径参数表、术语表 | §8 §9 §12 |
| V1.6.1 | 2026-11-29 | 修正赞过页参数笔误：`tab=likes` → `tab=liked`。站点真实参数是 `liked`，写 `likes` 不报错、会静默落到「笔记」标签采到自己发的帖子。代码（`userscript/xhs-likes.user.js`）早已两者都认并排除 `note`，只有文档与一条报错文案写错。无需求变化 | §0.2 |

### 0.2 术语表

| 术语 | 含义 |
| --- | --- |
| 赞过 | 小红书网页版 `/user/profile/{id}?tab=liked`（是 `liked`，不是 `likes`；写错不报错，会静默落到「笔记」标签），按点赞时间倒序的列表，本项目的唯一数据源 |
| 旁听（self-broadcast） | 脚本 hook 页面自己的 `fetch`/`XHR` 读**页面已经发出**的响应。不发请求、不造签名，风控看到的是用户在浏览 |
| MAIN world | 与页面共享 JS 上下文的注入环境。只有它能拿到页面真实的 `window.fetch` 与接口响应 |
| `xsec_token` | 详情页访问票据。赞过卡片 href 里**没有**，只出现在页面接口响应中；缺失时该条进 `rejected` 待补 |
| `__INITIAL_STATE__` | 详情页 HTML 内嵌的服务端状态，正文/图片/作者/互动数都在里面。拿它比读 DOM 稳 |
| `sns-webpic` | 图片 CDN 域名。直链不校验 Referer，但会对单客户端做短时限速（403） |
| pacing | 采集节奏控制：限制**每分钟请求数**，不是限制两条之间的间隔 |
| `shuffle_key` | 队列取出顺序的随机键。入队时掷一次，避免「按点赞时间线逐条念」这个形态 |
| `partial` | 素材不完整（如图文笔记有图未落全）。**不算完成**，会被 `refetch` 重排 |
| `invalid` | 单条笔记不可用（被删/私密/`error_code=300031`）。记 `dead` 口径，不重试、不累加失败计数 |
| 人工闸门 | 分类结果只是建议，落不落库、落到哪个目录由人决定（N7） |
| AC | 验收标准编号（§8）。改需求要同步改 AC，否则验收无依据 |

## 1. 问题定义

1. **点赞是零成本收藏，也是零检索资产。** 赞过的笔记不产生任何可复用的结构化知识，无法检索、无法复盘、无法迁移。
2. **平台侧无解。** 赞过/收藏不支持全文检索（图片内文字不可搜）、不支持导出、不与本地 Obsidian 知识库互通。
3. **采集本身有账号成本。** 自动轮询、并发请求、逆向私有接口都会抬高风控概率，代价是账号，不可接受。

设计前提：**人触发、低频、串行、可中断**。凡涉及"采集完整度 vs 账号安全"的取舍，一律选安全。

本工具定位为：**素材归档器 + 人工分类闸门**，而非抓取器。

## 2. 目标与非目标

### 2.1 一期目标

| 编号 | 目标 | 达成判据 |
| --- | --- | --- |
| G1 | 增量采集：二次打开赞过页只处理新增点赞，历史累积一次性补齐 | AC-1 |
| G2 | 素材可检索：图片文字落为独立文本，与正文一起支持本地全文检索 | AC-7 |
| G3 | 分类建议：LLM 输出大类与置信度，人工持有最终决定权 | AC-8 |
| G4 | 零硬编码映射：素材分类与知识库目录解耦，支持一条素材对应多个目标目录 | AC-5 / AC-13 |
| G5 | 数据边界：源码可公开，个人数据与凭证永不进入 git 历史 | AC-9 |

### 2.2 非目标（一期明确不做）

| 编号 | 不做的事 | 理由 |
| --- | --- | --- |
| N1 | 写入知识库、生成卡片 | 二期 §10 |
| N2 | Web 管理界面 | 一期直接编辑 meta.json |
| N3 | 定时/后台采集、APP 端采集 | 违反 §1 前提 |
| N4 | 登录态（cookie / a1 / web_session）落地到本地服务 | 见 §5.3 |
| N5 | 已采集内容的二次更新同步（作者改稿） | 一期只处理"新增" |
| N6 | 复现前端签名算法、绕过验证码、Token 自动刷新 | 合规红线，且算法一改即失效 |
| N7 | 视频文件下载与语音转写 | 详情页已给文案，ASR 成本收益不匹配（二期评估） |
| N8 | 主动采集评论 | 评论走独立分页接口，被动旁听即得即可（§6.6） |

## 3. 场景与交互

| 编号 | 触发 | 输入 | 输出 | 失败处理 |
| --- | --- | --- | --- | --- |
| S1 采集 | 用户主动打开赞过页并滚动 | 页面自身发出的列表接口响应 | 增量 `(note_id, xsec_token)` 批次推送到本地服务 | 推送失败入重试队列，不影响已成功批次 |
| S2 处理 | S1 送达 | 条目批次 | 每篇一个 note 目录：正文/图片/OCR/分类建议 | 单篇失败标状态继续，不阻塞批次 |
| S3 复核 | 用户打开 raw 目录 | meta.json | 人工填分类、目标目录、加工标记 | 无（人工环节） |
| S4 汇总（二期） | 用户执行命令 | 已复核素材 | 知识库内卡片 + 各目标目录索引 | 冲突则跳过并报告，不覆盖 |

人工环节边界写死：**系统只输出建议，分类权、迁移权、落库权全部由人行使。**

## 4. 业务流程与状态机

### 4.1 主流程

```mermaid
flowchart LR
A[打开赞过页并滚动] --> B[注入脚本旁听页面自身接口响应]
B --> C[通用挖掘 note_id + xsec_token]
C --> D{服务端已存在?}
D -->|是| E[本地标记, 继续旁听]
D -->|否| F[批量 POST 到本地服务]
F --> G[服务端入队, 立即返回 202]
G --> H[串行: GET 详情页 HTML]
H --> I[解析 __INITIAL_STATE__ 取正文/图/类型]
I --> J[下载图片 + OCR]
J --> K[LLM 出分类建议 + 置信度]
K --> L[落 meta.json 到 raw/note_id]
L --> M[人工复核: 分类/目标目录/加工标记]
M --> N[二期: 汇总写入知识库]
```

### 4.2 增量判定

V1.1 的"遇到已处理 note_id 直接停止"会漏采：列表中段只要有一条未写入 `processed` 的条目（例：上轮该条被 `rejected`），它下方的所有新条目永远不会被再次扫描。

一期规则：

- **服务端为权威去重源**：`processed_note_ids` 只是省请求的本地缓存，允许丢失；服务端以 `raw/note_{id}/` 存在性 + ingest 幂等（§7.3）为准。
- **不写入 `processed` 的情形**：无 `xsec_token`、POST 未成功、服务端返回 `rejected`。这些 note_id 记入 `pending_note_ids`，下轮优先重试。
- **旁听模式不需要"停止条件"**：脚本不主动滚动也不主动发请求，用户停在哪一屏就采到哪一屏；历史累积靠多次访问自然补齐。相比 V1.1–V1.3 的"滚动到底"，风控暴露更小（§5.3）。

### 4.3 单篇状态机

两个正交字段，不用单一枚举：

| 字段 | 取值 | 语义 |
| --- | --- | --- |
| `source_status` | `pending` | 已入队未开始 |
| | `ok` | 正文 + 全部媒体获取成功 |
| | `partial` | 正文成功但媒体不全（图片失败 / OCR 失败），素材仍可用 |
| | `invalid` | 详情页取不到（删除/私密/Token 过期），保留占位目录与原链接 |
| `review_status` | `pending` | 未被人查看 |
| | `confirmed` | 人工已确认分类（进入二期范围） |
| | `skipped` | 人工判定无沉淀价值，永久排除 |

只允许前进：`pending → ok|partial|invalid`；`review_status: pending → confirmed|skipped` 单向。

## 5. 系统架构与职责边界

### 5.1 分层

```
浏览器侧（Tampermonkey）          本地服务（Python）                文件系统
├ MAIN world 注入, 旁听接口响应    ├ HTTP 接口 + 持久队列            ├ data/raw/note_{id}/
├ 通用挖掘 note_id + xsec_token   ├ worker（单消费者，串行）         ├ data/state/
├ 垃圾条目过滤                     ├ detail（GET HTML + 解析）        └ knowledge vault（二期）
├ 批次投递与重试                   ├ downloader（媒体直链）
└ 不发任何请求                     ├ OCR / LLM 分类
                                  └ 零登录态
```

### 5.2 模块职责

| 模块 | 职责 | 明确不做 |
| --- | --- | --- |
| `userscript/xhs-likes.user.js` | 注入 MAIN world 旁听 `fetch`/`XHR`；通用挖掘 `(note_id, xsec_token)`；DOM href 兜底；垃圾过滤；批次投递与重试 | 不主动发请求、不主动滚动、不解析正文、不写本地文件 |
| `service/api` | 接收批次、幂等判定、入队、返回 per-item 状态；本机配对鉴权（§5.4） | 不在请求线程内做重活 |
| `service/worker` | 串行消费队列，编排 detail/downloader/ocr/classifier，落盘 | 并发度恒为 1 |
| `service/detail` | `GET /explore/{id}?xsec_token=…`，解析 `__INITIAL_STATE__` | 不调 `/api/sns/web`、不带 cookie |
| `service/downloader` | 图片/封面直链下载 | 不猜 URL、不带凭证 |
| `service/ocr` | PaddleOCR 出文本，保持媒体顺序 | 不做版面还原 |
| `service/classifier` | LLM 出 `category` + `confidence` | 不写 `human_*` |
| `service/store` | meta 原子写、目录约定、状态迁移校验 | 不删已有素材 |

### 5.3 取数架构（V1.4 重写，依据实测与参考实现）

两个已验证事实（有出处，非推断）：

| # | 事实 | 出处 |
| --- | --- | --- |
| F1 | 笔记详情页 HTML 内含 `window.__INITIAL_STATE__`，路径 `note.noteDetailMap[note_id].note`，含 `desc` / `imageList` / `type` / `tagList` / `interactInfo` / `time` / `user`。带 `xsec_token` 时**匿名 GET 即可取**，不需要 cookie、不需要签名 | `bonchiang96/xiaohongshu-importer`（Obsidian 插件，`requestUrl` 直取 HTML + 正则解析）；`JoeanAmier/XHS-Downloader`（curl_cffi + 可选 cookie 取 HTML 后解析） |
| F2 | 赞过页卡片的 `<a>` href **不含 `xsec_token`**，token 只出现在页面自身接口响应里，或点开笔记后地址栏 URL 中 | `DajiaoFish/Social-favboard`（源码注释记录实测 41 条全为裸链接） |

F2 直接推翻 V1.1–V1.3 的前提：按原方案"从卡片 DOM 取 href，缺 token 则 rejected"，token 命中率接近 0，整批会被自己的校验规则拒掉。

于是拆三段，各用最省事的手段：

| 段 | 位置 | 做法 | 依据 |
| --- | --- | --- | --- |
| 列表 | 浏览器 | MAIN world 注入，hook `window.fetch` 与 `XMLHttpRequest`，旁听 `/api/sns/web` 全量响应，**通用挖掘**：任何对象同时含 `note_id`/`id` 与 `xsec_token` 即记录；DOM href 兜底 | Social-favboard `inject.js` |
| 详情 | 后端 | `GET /explore/{id}?xsec_token=…` → 正则取 `__INITIAL_STATE__` → 解析字段 | F1 |
| 媒体 | 后端 | 图片/封面直链普通 GET | 两个参考实现均未设 `Referer`、未带 cookie |

被否决的方案及原因：

| 方案 | 否决理由 |
| --- | --- |
| 点开弹层读 DOM（V1.3 采用） | 字段残缺（正文与图 URL 要从 class 里抠）、随前端改版失效、每条要等渲染 1.5–3s。旁听接口一次拿到结构化 JSON，没有理由再解析 DOM |
| 后端裸 HTTP 调 `/api/sns/web` | 需 `x-s` / `x-t` / `x-s-common` 签名（前端 JS 计算，输入含 `a1` 与设备指纹），属逆向，违反 N6 |
| 脚本内 `fetch` 同源接口 | content script 的 fetch 不会自动带 `x-s`，仍需自造签名，等价于上一行 |

**"通用挖掘"而非"猜接口名"是关键**：小红书接口路径改得很勤，硬编码 `/api/sns/web/v1/user_posted` 这类端点必然反复失效；而"响应里同时有 note_id 与 xsec_token"这个结构特征是稳定的。旁听范围放到整个 `/api/sns/web` 与 `edith.xiaohongshu.com`，不做端点白名单。

凭证边界：本地服务依然零登录态。列表旁听发生在已登录页面内（页面自己发的请求，脚本只读响应）；详情与媒体走匿名 GET。因此 N4 成立，且整个后端可离线单测（喂 fixture HTML）。

#### 5.3.1 取数链路的四个断点（V1.6，实测记录）

「匿名 GET 即可取」这句话不完整：它成立的前提是**用真浏览器取**。四个断点任何一个没解开，表现都是"拿不到正文"，但修法完全不同。

| # | 现象 | 根因 | 处理 |
| --- | --- | --- | --- |
| B1 | `ECONNRESET`，脚本重试到超时 | Playwright `context.request` 的 TLS 指纹不是 Chrome | 弃用该通道，改由真实页面导航后读 HTML |
| B2 | 取到 37KB 空壳，`state` 里没笔记 | 固定 `wait_for_timeout(1200)` 太早；3s 时才 345KB | 等**条件**（DOM 出现正文 或 运行时 state 就绪），不等时钟 |
| B3 | `noteDetailMap` 是空 Map | `page.content()` 读到的是 `<script>` 里 SSR 的原始 state，真实数据只在 JS 运行时对象里 | `page.evaluate` 取运行时 `__INITIAL_STATE__`，回写进存档 HTML |
| B4 | 774 条解析失败，报"state 内没有 note 数据" | state 含 `new Map([])` 这类非 JSON 字面量，整段 JSON 解析失败 | 解析前把 `new Map([...])` 换成 `{...}`；`undefined` → `null` |

排查顺序建议 B1 → B2 → B3 → B4：前两个是"没拿到页面"，后两个是"拿到了但解析不出"。`probe` 子命令按这个顺序给结论。

### 5.4 本机服务鉴权（借鉴 Social-favboard）

本机端口对任何本地进程可见，不加校验等于把采集入口敞开：

- 启动时生成随机 `token`，写入 `data/state/runtime.json`。
- `GET /ping` 返回 `{"app":"xhs-likes-pipeline","token":"…"}`；脚本按端口段探测（默认 27180–27185），认出 `app` 后才使用。
- 业务接口必须带 `X-Pipe-Token`，不匹配返回 401，脚本清本地缓存并提示重新配对。

### 5.5 垃圾条目过滤（借鉴 Social-favboard）

赞过列表里混着"笔记已删除/私密"的占位卡片，正文是举报页脚文案，直接入库会污染分类与 OCR：

- 标题黑名单：`icon / 头像 / 封面 / logo / img / 图片 / 直播中` 等占位文本。
- 占位页脚正则：`违法和不良信息举报 | 网络文化经营许可证 | 京网文 | 400-xxx-xxxx | xx@xiaohongshu.com`。
- 结构判定：标题形如 `｜…｜` 包裹的一律丢弃。
- 命中即丢弃，**不计入 `processed`**（下次若真能取到正文仍可采）。

## 6. 数据契约

### 6.1 目录结构

```
data/
├─ raw/
│  └─ note_{note_id}/
│     ├─ meta.json
│     ├─ raw_text.md          # desc 正文，首行为标题
│     ├─ ocr_text.md          # 图文笔记才有，按 media 顺序拼接
│     ├─ comments.md          # 可选，仅被动旁听命中时生成
│     ├─ detail.html.gz       # 详情页原始 HTML 存档（排障 / 离线重解析）
│     └─ images/
│        ├─ 01.jpg
│        └─ 02.jpg
└─ state/
   ├─ queue.sqlite
   ├─ runtime.json            # 端口与配对 token
   └─ sync_state.json         # 二期：卡片 hash 与索引时间戳
```

`detail.html.gz` 是有意保留的：解析规则一变可就地重解析，不必重新请求，也就不会二次暴露风控。按详情页 ≤ 500KB、gzip 后 50–80KB 估算。

`data/` 整目录私有，禁止提交。

### 6.2 meta.json（schema_version = 3）

```json
{
  "schema_version": 3,
  "note_id": "string",
  "source_url": "string",
  "capture_time": "2026-11-28T21:30:00+08:00",
  "title": "string",
  "tags": ["string"],
  "author_nickname": "string",
  "note_type": "image|video|longtext",
  "publish_time": "string",
  "like_count": 0,
  "collect_count": 0,
  "comment_count": 0,
  "comment_captured_count": 0,
  "image_count": 0,
  "content_hash": "sha256:...",
  "source_status": "pending|ok|partial|invalid",
  "capture_via": "xhr|dom|nav",
  "media": [
    {"file": "images/01.jpg", "role": "image", "ocr_order": 1, "source_url": "https://..."}
  ],
  "system_suggest_category": "string",
  "system_suggest_confidence": "high|medium|low",
  "system_suggest_model": "string",
  "system_suggest_at": "ISO8601",
  "human_final_category": "string",
  "human_updated_at": "ISO8601",
  "review_status": "pending|confirmed|skipped",
  "migrate_targets": ["面试题库/AI Agent面试题"],
  "need_further_process": true,
  "pipeline_version": "string"
}
```

### 6.3 字段变更记录

| 字段 | 变更 | 理由 |
| --- | --- | --- |
| `schema_version` | 字符串 → 整数 | 便于数值比较与迁移分支 |
| `note_type` | 新增 | 视频笔记无 `ocr_text.md`，需分支 |
| `media[]` | 新增 | 承载"原图名 ↔ OCR 顺序"对应关系 |
| `content_hash` | 新增 | 判定正文变化；二期增量依据 |
| `source_status` | 增 `pending` / `partial` | 原 ok/invalid 二分无法表达"正文成功、图挂了两张" |
| `review_status` | 新增 | 区分"人看过确认"与"人没看" |
| `human_updated_at` | 新增 | 复核新鲜度留痕 |
| `system_suggest_model` / `system_suggest_at` | 新增 | 换模型后可比对质量 |
| `pipeline_version` | 新增 | OCR / 提示词 / 解析器版本，可定位 |
| `comment_captured_count` | 新增（默认 0） | 评论改为被动旁听，需知道到底采没采到 |
| `capture_via` | 新增 | 区分条目来自接口旁听还是 DOM 兜底，排障用 |
| `migrate_target` → `migrate_targets` | 单值 → 数组 | 一条素材可沉淀到多个目录 |

`human_final_category` / `source_url` / `capture_time` / `migrate_targets` 保持扁平，二期可直接映射为 frontmatter。`media[]` 是唯一嵌套结构，二期降级为 `attachment_count`。

### 6.4 校验规则

- `migrate_targets`：数组，可为空。每项须为 `"A"` / `"A/B"` / `"A/B/C"` 形态相对路径；不以 `/` 开头或结尾，不含 `..`、`~`、盘符、协议头；去重后落盘。任一项不合法则整体拒绝（不做静默丢弃）。
- `human_final_category`：自由字符串，无枚举，代码不得内置白名单。
- 二者无强制同名关系（§6.5）。
- `system_suggest_category` 在 `confidence=low` 时允许为空；禁止为填满字段强行选类。

### 6.5 映射示例

| 素材内容 | human_final_category | migrate_targets |
| --- | --- | --- |
| AI Agent 面试题汇编 | AI Agent 面试 | `["面试题库/AI Agent面试题"]` |
| FDE 工程踩坑（同属面试素材） | FDE 工程经验 | `["AI工程沉淀库", "面试题库/FDE踩坑"]` |
| 金铲铲阵容攻略 | 金铲铲阵容 | `["金铲铲阵容研究"]` |
| 日常随笔 | 日常分享 | `[]` |

### 6.6 视频笔记与评论

视频笔记正文不可 OCR，但有 `desc`（视频文案，通常已是作者自己写的要点），主流程不变：

| 维度 | 图文笔记 | 视频笔记（`note_type=video`） |
| --- | --- | --- |
| `raw_text.md` | `desc` 全文 | `desc` 全文（视频文案） |
| `images/` | `imageList` 全部 | 仅封面（`media[0].role=cover`） |
| `ocr_text.md` | 生成 | **不生成**，缺该文件属正常 |
| `comments.md` | 仅旁听命中时生成 | 同左 |
| 分类输入 | 正文 + OCR | 文案（+ 评论摘要，若有） |

**评论的口径（V1.4 修正）**：详情页 HTML 的 `__INITIAL_STATE__` **不含评论**，评论走独立分页接口。因此：

- 一期**不主动采评论**（N8）。主动采就要模拟滚动评论区，风控暴露与实现成本都不划算。
- 被动旁听：用户若自己打开笔记并滑到评论区，页面的评论请求会被旁听捡到，此时存 `comments.md`（最多 10 条、每条 300 字，只留作者本人/置顶/点赞 ≥ 20 的）。**命中即存，不保证有**。
- 合规：评论属他人 UGC，只存本地私有目录，不进 git，卡片里只可摘要引用。

视频口播内容（ASR）一期不做（N7）：文案已覆盖大部分信息。若二期确有需要，走"下载 → 本地 ASR → `transcript.md`"，与 OCR 平级接入，契约不变。

## 7. 接口契约

### 7.1 `POST /v1/ingest`

请求：

```json
{
  "batch_id": "uuid（脚本生成，重投时不变）",
  "captured_at": "ISO8601",
  "items": [{
    "note_id": "65f0a1c2…",
    "source_url": "https://www.xiaohongshu.com/explore/65f0…?xsec_token=…&xsec_source=pc_user",
    "capture_via": "xhr|dom|nav",
    "hint": {"title": "string", "author": "string", "counts": {"like": 0}}
  }]
}
```

- `hint` 可为空，仅用于日志与排障，**不作为权威数据**——正文一律以后端取到的详情页为准。
- 后端只依赖 `note_id` 与 `source_url` 里的 `xsec_token`。

响应 `202 Accepted`：

```json
{"batch_id": "uuid", "results": [{"note_id": "…", "status": "created|skipped|rejected|queued", "reason": "…"}]}
```

- `created`：新入队 → 脚本写 `processed_note_ids`
- `skipped`：服务端已有该 note → 脚本写 `processed_note_ids`
- `rejected`：`source_url` 无 `xsec_token` 或 note_id 非法 → **不写** processed，计入待补采
- `queued`：重复投递且已在队列 → 写 processed

### 7.2 `GET /ping` / `GET /v1/jobs?batch_id=`

`/ping` 供端口探测与配对（§5.4）。`/v1/jobs` 返回批次处理进度，供排障；无此接口则失败只能翻日志。

### 7.3 `POST /v1/comments`（V1.5 新增）

评论只能被动旁听到，且**通常晚于素材到达**：你在赞过页采集时还没有评论，之后点开笔记滑评论区才有。此时那篇早已 `done`，再投 ingest 只会拿到 `skipped`，评论会丢。所以需要独立入口。

```json
{"note_id": "65f0…", "comments": [{"text": "课代表总结…", "author": "某某", "like_count": 320, "is_author": false, "is_pinned": false}]}
```

响应 `{"saved": 2, "mode": "written|stashed|ignored"}`：

- `written`：素材已在盘上 → 直接写 `comments.md` 并更新 `comment_captured_count`
- `stashed`：素材还没采 → 暂存 `data/state/comments/{note_id}.json`，worker 处理这篇时带走
- `ignored`：全部评论为空文本，不落盘

单篇最多 20 条、每条截 300 字（服务端二次截断，不信任客户端）。

### 7.4 `POST /v1/revive` / `GET /v1/dead`（V1.5 新增）

`invalid` 条目进死信后**不自动重试**（每次打开赞过页都重打一遍失效笔记，等于主动送风控特征）。补救方式是显式触发：`/v1/dead` 列出，`/v1/revive` 重新排队（可指定 `note_ids`，留空表示全部）。

### 7.5 幂等与重试

- 幂等键 `note_id`：目录存在且 meta 合法即 `skipped`。
- 同一 `batch_id` 可重复投递，结果一致。
- 队列持久化（SQLite），进程重启不丢。
- 单篇详情请求最多 3 次，退避 5s/15s/45s；仍失败记 `invalid` 进死信列表，等人工触发重跑。
- **积压重发**（借鉴 Social-favboard）：脚本侧 `pending` 队列在每次投递时连历史积压一起发（单批上限 300），送达即清；否则一次没连上本地服务，那批就永远卡住且用户无感知。

### 7.6 相对 V1.1 的架构调整（保留记录）

V1.1 为"同步阻塞 + 进程锁 + 600s 超时返回 503"，两个硬伤：油猴同步等 600s 时标签页关闭即丢失请求；该超时在正常量级下必然触发。改为**受理即返回 + 持久队列 + 单消费者**后，串行约束由"单 worker"天然保证，锁/超时/503 整段删除。

## 8. 验收标准

| 编号 | 验收项 | 判定方法 | 阈值 |
| --- | --- | --- | --- |
| AC-1 | 增量正确性 | 三轮：首轮 20 条、次轮新增 3 条、三轮无新增 | 次轮入库恰 3 条且无重复目录；三轮新增 0 |
| AC-2 | token 命中率 | 打开赞过页滚动两屏，统计挖到的 `(note_id, token)` 对 | ≥ 95% 的 note_id 配到 token；未配到的进待补采而非直接丢弃 |
| AC-3 | 幂等 | 同一 `batch_id` 连投 3 次 | 目录数不变，返回 `created/skipped/skipped` |
| AC-4 | 串行 | 5 个并发 POST | 详情请求时间区间不重叠，并发恒为 1 |
| AC-5 | 契约完整性 | 逐条比对 §6.1/§6.2 | 产物齐全，`media` 顺序与 `ocr_text.md` 段落一一对应 |
| AC-6 | 主键唯一 | 全库扫描 | `note_id` 无重复 |
| AC-7 | OCR 质量 | 固定 20 张标注样本，CER = 字符级编辑距离 / 参考字符数 | 均值 ≤ 5%；单张 ≤ 12%；低清/手写单独统计不计均值 |
| AC-8 | 分类建议有效性 | 随机 30 篇人工判定建议可否直接采纳 | ≥ 60%；`low` 占比仅记录 |
| AC-9 | 隐私隔离 | `git check-ignore -v data/ .env`；`git status --short` | 均命中，`data/` 无文件出现在 status |
| AC-10 | 提交闸门 | 故意 `git add data/raw/note_x/meta.json` | pre-commit 阻断 |
| AC-11 | 链接完整性 | 抽查 10 条 | `source_url` 100% 含 `xsec_token`；无"由 note_id 拼 URL"的代码路径 |
| AC-12 | 视频分支 | 采 3 条视频笔记 | `note_type=video`，无 `ocr_text.md` 且不报错，`media` 含 `cover` |
| AC-13 | 多目标映射 | 填 2 项 + 1 项非法 | 合法项去重落盘；含非法项整体拒绝并报错 |
| AC-14 | 零签名调用 | 静态检查 + 请求日志 | 后端不出现 `/api/sns/web`、不带 cookie；只请求 `www.xiaohongshu.com/explore/*` 与媒体直链 |
| AC-15 | 本机鉴权 | 不带 `X-Pipe-Token` 直接 POST | 401，且不触发任何抓取 |
| AC-16 | 垃圾过滤 | 构造 5 条占位卡片（已删除/私密） | 全部丢弃，不入库、不计入 processed |
| AC-17 | HTML 可重解析 | 删除某篇 `meta.json` 后离线重跑解析 | 从 `detail.html.gz` 完整恢复，不发起网络请求 |
| AC-18 | 节奏上限（V1.6） | 连跑 20 条，日志记录每次详情请求与每张图片的发出时刻 | 任意 60s 窗口内详情 ≤ 6 篇、图片 ≤ 25 张；每 18 篇出现一次 ≥ 20s 停顿（目前靠运行日志判定，单测缺口见 Issue #11） |
| AC-19 | 顺序不跟随点赞时间线（V1.6） | 对比队列取出顺序与 `created_at` 顺序的前 10 条 | 重合 ≤ 2 条；`requeue`/`revive` 后仍成立 |
| AC-20 | 失效与风控分流（V1.6） | 分别喂 `300031` 错误页与 `/verify` 验证页 | 前者记 `invalid`、**不停机**、不计连续失败；后者抛 `SiteRestricted` 并立即终止整个消费循环 |

AC-7 只对"印刷体清晰截图"成立；"随机抽 5 篇人工核对"不可复现，故改为固定标注集 + 脚本计算。

## 9. 风险与运维

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 接口响应结构变化 | token 挖掘失效 | 挖掘基于"note_id + xsec_token 共存"的结构特征，不依赖端点与字段路径；命中率下降时 `pending` 队列会显式堆积，可观测 |
| 前端改版致注入失效 | 采集为零 | 探针：连续 N 次旁听零命中时在控制台显式告警，不静默失败 |
| `xsec_token` 过期 | 单篇 `invalid` | 存 `detail.html.gz` 便于确认失效类型；不刷新、不绕过 |
| `__INITIAL_STATE__` 结构变更 | 解析失败 | 原始 HTML 已存档，改规则可离线重跑（AC-17） |
| 账号风控 | 最坏封号 | 旁听不发请求；详情串行 + **限速率**（6 篇/分、25 张/分）+ 每 18 篇长停顿（20–60s）+ 会话 25 分钟上限；**取出顺序打散**，不按点赞时间线逐条访问；命中验证页立即停机冷却（AC-18/19/20） |
| 图片 CDN 短时限速（403） | 单篇 0/18 张，整篇落成 `partial` | 请求间隔随机 0.08–0.22s、失败退避 1.2/3/6s、重试 3 次。实测约 12 分钟后自动恢复——遇到 100% 403 时先用单条 URL 在干净进程试一次，200 就继续，不要改代码 |
| `/404?...&verifyMsg=` 被误判成验证页 | **一条过期 token 让整轮停机**，队列再也推不动 | 判据只看**路径**（`/verify`、`/captcha`、`/website-login`），不匹配查询串里的错误参数；错误页单独抛 `NoteUnavailable` 记 `invalid`（AC-20） |
| `image_count` 与媒体数不一致 | 视频笔记 0 媒体仍被判完成，缺口被永久固化 | `is_done` 对图文与视频都校验 `image_count == len(media)`；`python3 -m service refetch` 重排缺口，判据复用同一函数 |
| 图片体积膨胀 | 磁盘占用 | 单篇 `imageList > 30` 只取前 30 张并记 `partial` |
| 日志泄露隐私 | 数据外泄 | 日志只打 `note_id`；标题/作者/正文/评论不进 stdout |

`.gitignore` 是弱约束（`git add -f` 可绕过），故加两层：`pre-commit` 路径闸门（`data/`、`*.log`、`meta.json`、`comments.md`、`.env*`）+ 提交前 secret 扫描（`a1=`、`web_session=` 等）。

### 9.1 采集节奏口径（V1.6 新增）

节奏是**验收项**（AC-18），不是实现细节：需求写的是"采到 N 条"，真正决定能不能跑完的是速率与形态。

| 参数 | 默认 | 环境变量 | 依据 |
| --- | --- | --- | --- |
| 详情页速率 | 6 篇/分 | `XHS_NOTES_PER_MIN` | 单条 5–15s（详情 + 图片 + OCR），加间隔约 10s。低于人工浏览速度，高于"批量脚本"特征 |
| 图片速率 | 25 张/分 | `XHS_IMAGES_PER_MIN` | 每篇 5–18 张；不设上限时实测冲到 61 张/分 |
| 长停顿 | 每 18 篇停 20–60s | `XHS_PAUSE_EVERY` / `XHS_PAUSE_MIN` / `XHS_PAUSE_MAX` | 破坏"连续匀速"这个形态，代价远小于整体拉长间隔 |
| 会话时长 | 25 分钟 | `XHS_SESSION_MINUTES` | 到点主动停，把「长时间连续访问」截断成多个人工会话 |
| 降速 | 单次读不到正文 ×1.5；连续 3 篇 ×2 并停机 | — | 区分"这一条读不到"与"环境变了"，前者继续，后者停机 |

两条被实测否定的做法，写在这里防止回退：

- **固定 `sleep 1.2s` 无效**：等待时间从"上一次请求结束"算，处理耗时（OCR 5–8s）会把间隔整段吞掉，视频密集段吞吐从 7.2 篇/分涨到 16.2 篇/分。要限的是**每分钟请求数**，从"上一次请求发出"起算。
- **只调间隔不改顺序无效**：入库顺序恒等于点赞时间线逆序，逐条访问等于把自己的点赞历史按时间念一遍。顺序属于形态，不属于速率（AC-19）。

## 10. 二期：汇总与知识库落库

### 10.1 输入与输出

- 输入：`source_status ∈ {ok, partial}`、`review_status = confirmed`、`migrate_targets` 非空的 note。
- 输出：Obsidian vault 内卡片 + 每个目标目录一份索引 + 可选附件。
- 触发：人工执行 `python -m pipeline.sync --target "…"` 或 `--all`；不做自动触发。

### 10.2 汇总粒度（已定：G-C）

| 方案 | 产出 | 优点 | 代价 | 结论 |
| --- | --- | --- | --- | --- |
| G-A 单篇卡片 | 1 素材 → 1 md | 零失真、可溯源 | vault 退化为素材堆 | 否 |
| G-B 主题综述 | 1 分类 → 1 长文 | 密度最高 | 素材增多须整篇重写，人工修改必被覆盖 | 否 |
| G-C 卡片 + 主题索引 | 不可变卡片 + 可整份重算的索引 | 溯源与密度兼得 | 文档数 ≈ 素材数 ×1.1 | **采用** |

决策依据：G-C 把"人工手写被覆盖"从**流程约束**（靠约定、靠记得别改）变成**结构约束**（索引是纯派生数据，卡片不重生成）。这是唯一不依赖开发者自律的方案。

范围限定：`review_status != confirmed` 或 `migrate_targets` 为空的素材不生成卡片。

派生综述（本期不做）：若需成文综述，作为与索引同级的 `_summary.md` 单独生成，可整份重算、不承载手写内容。

### 10.3 多目标映射的落库结构

`migrate_targets` 支持多值后，卡片不能归属某个目标目录（否则要么复制多份、要么归属模糊）：

```
{vault}/
├─ _xhs_cards/
│  └─ {note_id}.md                    # 全局唯一，append-only
├─ 面试题库/AI Agent面试题/
│  ├─ _index.md                       # 列出所属卡片
│  └─ _assets/{note_id}/01.jpg
└─ AI工程沉淀库/
   └─ _index.md                       # 同一张卡片可被多个索引引用
```

卡片以 `note_id` 命名、全局唯一 → 一条素材物理只存一份；索引通过 `[[note_id]]` 双链引用（vault 级解析，无需复制）；改映射只重算索引，卡片不动。

### 10.4 增量同步与冲突

`state/sync_state.json`：`{"cards": {note_id: content_hash}, "indexes": {target: ts}, "last_run": ts}`。

- 卡片存在且 hash 未变 → 跳过，不调 LLM。
- hash 变化 → 生成 `{note_id}-v2.md`，旧卡片顶部标 `superseded_by`，不原地覆盖。
- 索引整份重算（本地拼装），分类摘要段调一次 LLM。
- 目标文件无 `<!-- generated-by: xhs-pipeline -->` 标记 → 判为人工文档，跳过并报冲突。

### 10.5 产出物模板

卡片 `{vault}/_xhs_cards/{note_id}.md`：

```markdown
---
type: xhs_note
note_id: 65f0...
source_url: https://www.xiaohongshu.com/explore/...?xsec_token=...
author: 某某
captured_at: 2026-11-28T21:30:00+08:00
category: AI Agent 面试
targets: ["面试题库/AI Agent面试题"]
tags: [Agent, 面试]
---
<!-- generated-by: xhs-pipeline -->

## 要点
- （LLM 提炼 3–5 条，必须能在原文/OCR/评论文本中定位）

## 原文摘录
（raw_text.md 前 800 字）

## 图片文字
（ocr_text.md 要点化；视频笔记此段替换为"评论补充"，无评论则省略）
```

索引 `{vault}/{target}/_index.md`：按 `captured_at` 倒序，`- [[{note_id}]] 标题 — 一句话摘要`。

### 10.6 安全约束

- `vault_root` 显式配置；目标路径 `resolve()` 后必须 `startswith(vault_root)`。
- `migrate_targets` 二次校验（§6.4）防路径逃逸。
- 临时文件 + 原子 rename；`--dry-run` 只输出清单。
- 禁止并发，`--all` 为串行循环。

## 11. 待决事项

| 编号 | 议题 | 选项 | 结论 |
| --- | --- | --- | --- |
| D1 | 取数架构 | — | **已定**：列表旁听 + 详情 HTML 解析（§5.3），A/A'/C 全部否决 |
| D2 | 二期汇总粒度 | — | **已定**：G-C（§10.2） |
| D3 | 视频笔记 | — | **已定**：存封面 + `desc`，不 OCR（§6.6）；评论改为被动旁听 |
| D4 | OCR 部署 | CPU / GPU | **已定：CPU**。单篇 5–8s 在串行消费下完全够用；GPU 的部署成本换不来收益 |
| D5 | 分类输入口径 | 仅正文 / 正文+OCR / 再加 tags | **已定：标题 + 话题（≤10）+ 正文（≤2500 字）+ OCR（≤2000 字）**。加话题是因为它常常就是作者自拟的分类；截断是因为长文后段信息密度低，全塞只是烧 token |
| D6 | 视频 ASR | 一期不做 / 二期接本地 ASR | **一期不做**（N7）；`video_url` 已存入解析结果，二期接 ASR 时不必重抓 |

D4/D5 的结论已反映在 `service/ocr.py` 与 `service/classifier.py` 的实现里。

## 12. 里程碑

| 阶段 | 交付 | 出口条件 | 状态 |
| --- | --- | --- | --- |
| M0 | spike：图片直链鉴权、详情页可取性 | 结论已写入 §5.3 F1/F2 | 完成（由两个开源实现交叉确认） |
| M0' | spike：本机复现"赞过列表响应含 xsec_token" | 命中率抽样记录 | 完成（真账号 806 条全量入库，缺 token 的由脚本下次补） |
| M0'' | 单条链接匿名可取性（`python3 -m service probe URL`，不装脚本即可跑） | 结论为 `ok` 才能确认 F1 成立 | 完成（真实链接返回 `ok`；F1 成立，但需真 Chrome 指纹，见 §5.3.1） |
| M1 | 骨架：目录契约、幂等 ingest、SQLite 队列、detail 解析器 | AC-3 / AC-5 / AC-15 / AC-17 | 完成（`service/{store,queue,detail,httpapi}.py` + 测试） |
| M2 | userscript：MAIN world 注入、token 挖掘、垃圾过滤、积压重发 | AC-1 / AC-2 / AC-10 / AC-11 / AC-16 | 完成（`userscript/xhs-likes.user.js` + 30 个 vm 测试） |
| M3 | OCR + 分类建议 | AC-7 / AC-8 | 完成（缺环境时降级，不阻塞） |
| M4 | 人工复核辅助 | 全量 AC | 部分：状态机、`/v1/dead`、`revive`、`reparse` 可用；无管理界面（一期范围外） |
| M5（二期） | 汇总入库 | §10 规则在 dry-run 与实跑下一致 | 未开始 |

M1–M3 的完成判据是**离线可复现**：`python3 -m unittest discover -s tests -t .` 135 项 + `node tests/userscript.test.mjs` 30 项全绿，全程不登录、不请求真实站点。AC-1 / AC-2 已在 806 条真实采集上验证；**AC-7（OCR 质量）尚未正式测量**——需要固定 20 张标注样本，已列入 v1.1 待办。

M0'' 单列的理由：F1 与 F2 是两个独立问题，此前被混成一个"待真环境验证"。F1（匿名可用性）只需要一条链接，`probe` 子命令即可给出 `ok / unavailable / login_required / no_state / parse_failed` 五选一的可复现结论；F2（旁听能挖到 token）才需要装脚本跑真实页面。把二者分开，是因为结论不同导致的返工量差一个数量级：F1 不成立要改数据流，F2 不成立只需调挖掘特征。

## 13. 参考实现（V1.4 新增）

读码时间：2026-11-28，各仓库 `main` / `master` 分支。

| 项目 | 引用情况 | 借了什么 | 不借什么 |
| --- | --- | --- | --- |
| `DajiaoFish/Social-favboard` | 直接参考（架构最接近） | MAIN world `inject.js` 挂 `fetch`/`XHR` 旁听；`note_id + xsec_token` 通用挖掘；监听 `pushState`/`replaceState` 取 token；垃圾标题/占位页脚过滤；本机端口段探测 + `/ping` 配对 token；`pending` 积压重发与"送达即清" | Canvas 白板输出；Chrome 扩展形态（我们用 Tampermonkey） |
| `bonchiang96/xiaohongshu-importer` | 直接参考 | `window.__INITIAL_STATE__` → `note.noteDetailMap[id].note` 解析路径；frontmatter 字段设计；图片直链无鉴权下载 | 只处理手动粘贴的分享链接；Obsidian 插件形态 |
| `JoeanAmier/XHS-Downloader` | 交叉验证 | 详情页 HTML 解析路线的旁证；`curl_cffi` impersonate + 可选 cookie 的降级思路；请求间隔与重试策略 | Cookie 落地；GUI/TUI/Docker 全套；批量下载定位 |
| `chubbyguan/chubbyskills` | 二期参考 | 多平台内容入知识库的 skill 组织方式 | 暂不涉及 |
| `cv-cat/Spider_XHS`、`Cialle/RedCrack`、`xhs996/xhs_spider` | 仅作反证 | 证明后端直调 `/api/sns/web` 需整套签名逆向（`x-s`/`x-t`/`x-s-common`、`a1`、设备指纹），维护成本极高 | 不引用其签名代码（违反 N6） |

致谢与合规：以上均为公开仓库。本文档只记录其**实现思路与已验证的行为事实**，不复制代码。

许可证核对（V1.5，逐仓库查过 `LICENSE`）：

| 项目 | 许可证 | 本项目怎么用 |
| --- | --- | --- |
| Social-favboard | MIT | 技术路径与关键常量（旁听范围、垃圾正则）借鉴后重写，可在同一许可下共存 |
| xiaohongshu-importer | MIT | 同上（`__INITIAL_STATE__` 解析路径、`undefined`→`null` 的兼容处理） |
| XHS-Downloader | **GPL-3.0** | 仅做行为层面交叉验证，**未复制任何代码**。复制会让本仓库连带受 GPL 约束 |

V1.5 新增实现细节与本文档的对应关系：`service/store.py` ↔ §6.2/§6.4 契约；`service/detail.py` ↔ §5.3 F1；`service/worker.py` ↔ §8 串行约束与状态机；`service/httpapi.py` ↔ §7；`userscript/xhs-likes.user.js` ↔ §5.3 列表段 + §5.5 过滤 + §7.5 积压重发。
