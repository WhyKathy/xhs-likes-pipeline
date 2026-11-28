# PRD：小红书点赞笔记采集与知识库归档流水线

## 文档信息

| 项 | 内容 |
| --- | --- |
| 文档版本 | V1.3 |
| 状态 | Draft（一期架构、二期汇总粒度已定；实现前需完成 M0 spike） |
| 日期 | 2026-11-28 |
| 覆盖范围 | 一期：采集—OCR—分类建议—人工闸门；二期：汇总入库（设计稿） |
| 读者 | 开发协作者、后续维护者 |
| V1.3 变更摘要 | ① 确立取数驱动方案（§5.3）：否决后端裸 HTTP，改"浏览器侧取结构 + 后端下静态资源"；② `migrate_target` → `migrate_targets` 数组，支持一条素材映射多个知识库目录，卡片改全局唯一存储（§10.3）；③ 补齐视频笔记分支与评论采集口径（§6.6）；④ 更新待决清单与里程碑（加 M0 spike） |
| V1.2 变更摘要 | 章节重构为「目标—契约—验收」三段式；投递模型由同步阻塞改为受理即返回；补齐 meta 字段与状态枚举；新增汇总入库设计 |

## 1. 问题定义

1. **点赞是零成本收藏，也是零检索资产。** 赞过的笔记不产生任何可复用的结构化知识，无法检索、无法复盘、无法迁移。
2. **平台侧无解。** 赞过/收藏不支持全文检索（图片内文字不可搜）、不支持导出、不与本地 Obsidian 知识库互通。
3. **采集本身有账号成本。** 自动轮询、并发请求、逆向私有接口都会抬高风控概率，代价是账号，不可接受。

由此确立设计前提：**人触发、低频、串行、可中断**。凡涉及"采集完整度 vs 账号安全"的取舍，一律选安全。

本工具定位为：**素材归档器 + 人工分类闸门**，而非抓取器。

## 2. 目标与非目标

### 2.1 一期目标

| 编号 | 目标 | 达成判据 |
| --- | --- | --- |
| G1 | 增量采集：二次打开赞过页只处理新增点赞，历史累积一次性补齐 | AC-1 |
| G2 | 素材可检索：图片文字落为独立文本，与正文一起支持本地全文检索 | AC-7 |
| G3 | 分类建议：LLM 输出大类与置信度，人工持有最终决定权 | AC-8 |
| G4 | 零硬编码映射：素材分类与知识库目录解耦，且支持一条素材对应多个目标目录 | AC-5 / AC-13 |
| G5 | 数据边界：源码可公开，个人数据与凭证永不进入 git 历史 | AC-9 |

### 2.2 非目标（一期明确不做）

| 编号 | 不做的事 | 理由 |
| --- | --- | --- |
| N1 | 写入知识库、生成卡片 | 二期 §10 |
| N2 | Web 管理界面 | 一期直接编辑 meta.json，成本最低 |
| N3 | 定时/后台采集、APP 端采集 | 违反 §1.3 |
| N4 | 登录态（cookie / a1 / web_session）落地到本地服务 | 见 §5.3 |
| N5 | 已采集内容的二次更新同步（作者改稿） | 一期只处理"新增"，不做 diff |
| N6 | 复现前端签名算法、绕过验证码、Token 自动刷新 | 合规红线，且算法一改即失效 |
| N7 | 视频文件下载与语音转写 | 体积与成本不成比例，二期评估 |

## 3. 场景与交互

| 编号 | 触发 | 输入 | 输出 | 失败处理 |
| --- | --- | --- | --- | --- |
| S1 采集 | 用户主动打开赞过页 | 页面卡片列表 | 增量条目推送本地服务 | 推送失败入重试队列，不影响已成功批次 |
| S2 处理 | S1 送达 | 条目批次 | 每篇一个 note 目录：正文/图片/OCR/分类建议 | 单篇失败标状态继续，不阻塞批次 |
| S3 复核 | 用户打开 raw 目录 | meta.json | 人工填写分类、目标目录、加工标记 | 无（人工环节） |
| S4 汇总（二期） | 用户执行命令 | 已复核素材 | 知识库内卡片 + 各目标目录索引 | 冲突则跳过并报告，不覆盖 |

人工环节边界写死：**系统只输出建议，分类权、迁移权、落库权全部由人行使。**

## 4. 业务流程与状态机

### 4.1 主流程

```mermaid
flowchart LR
A[打开赞过页] --> B[脚本读取卡片 note_id 与完整链接]
B --> C{本地已处理?}
C -->|否| D[依次打开详情弹层, 取正文/图片直链/首屏评论]
C -->|是| E[累计命中数, 达阈值停止滚动]
D --> F[批量 POST 到本地服务]
F --> G[服务端入队, 立即返回 202]
G --> H[worker 串行: 下载图片 + OCR]
H --> I[LLM 出分类建议 + 置信度]
I --> J[落 meta.json 到 raw/note_id]
J --> K[人工复核: 分类/目标目录/加工标记]
K --> L[二期: 汇总写入知识库]
```

### 4.2 停止条件

V1.1 的"遇到已处理 note_id 直接停止"会漏采：只要列表中段存在一条未写入 `processed` 的条目（例：上轮该条链接缺 token 被跳过），它下方的所有新条目永远不会被再次扫描。

一期规则：

- **连续命中阈值停止**：自上而下扫描，连续命中 `STOP_AFTER_CONSECUTIVE_HITS`（默认 3）条已处理条目才停止滚动。
- **不写入 `processed` 的情形**：链接缺 `xsec_token`、POST 未成功、服务端返回 `rejected`。这些 note_id 记入 `pending_note_ids`，下轮优先重试。只有服务端确认 `created` 或 `skipped` 才写入。
- **权威去重源在服务端**：`processed_note_ids` 仅是省请求的本地缓存，允许丢失。服务端以 `raw/note_{id}/` 存在性 + ingest 幂等（§7.3）为准。脚本重装重跑不产生重复目录。

### 4.3 单篇状态机

两个正交字段，不用单一枚举（否则枚举随流程膨胀）：

| 字段 | 取值 | 语义 |
| --- | --- | --- |
| `source_status` | `pending` | 已入队未开始 |
| | `ok` | 正文 + 全部媒体获取成功 |
| | `partial` | 正文成功但不全（图片部分失败 / OCR 失败），素材仍可用 |
| | `invalid` | 正文获取失败（删除/私密/Token 过期），保留占位目录与原始链接 |
| `review_status` | `pending` | 未被人查看 |
| | `confirmed` | 人工已确认分类（进入二期范围） |
| | `skipped` | 人工判定无沉淀价值，永久排除 |

只允许前进：`pending → ok|partial|invalid`；`review_status: pending → confirmed|skipped` 单向。

## 5. 系统架构与职责边界

### 5.1 分层

```
浏览器侧（Tampermonkey）        本地服务（Python）              文件系统
├ 扫描 / 增量判定                ├ HTTP 接口 + 持久队列          ├ data/raw/note_{id}/  （私有）
├ 详情弹层取正文与媒体直链        ├ worker（单消费者，串行）       ├ data/state/
├ 图片兜底下载（含凭据）          ├ downloader（静态图，带 Referer）└ knowledge vault（二期）
├ 批次投递与指数退避              ├ OCR / LLM 分类
└ 无凭证外发                     └ 无登录态
```

### 5.2 模块职责

| 模块 | 职责 | 明确不做 |
| --- | --- | --- |
| `userscript/xhs-likes.user.js` | 扫描、增量判定、完整链接提取、**详情弹层取正文/媒体/首屏评论**、批次投递与重试 | 不做 OCR、不做分类、不写本地文件 |
| `service/api` | 接收批次、幂等判定、入队、返回 per-item 状态 | 不在请求线程内做重活 |
| `service/worker` | 串行消费队列，编排 downloader/ocr/classifier，落盘 | 并发度恒为 1 |
| `service/fetcher` | 只负责静态资源下载（图片，带 `Referer`）；对外暴露 `capture` 契约，一期由 DOM driver 供给，二期可加 Playwright driver | 不请求需签名的业务接口 |
| `service/ocr` | PaddleOCR 出文本，保持媒体顺序 | 不做版面还原、图表理解 |
| `service/classifier` | LLM 出 `category` + `confidence` | 不写 `human_*` 字段 |
| `service/store` | meta 原子写、目录约定、状态迁移校验 | 不删已有素材 |

### 5.3 取数驱动与凭证边界（V1.3 核心决策）

**事实约束**：小红书 Web 业务接口（`edith.xiaohongshu.com`）要求 `x-s` / `x-t` / `x-s-common` 签名头，签名由前端 JS 在本地计算，输入含请求路径、请求体、`a1` cookie 与设备指纹。纯后端 HTTP 请求不带签名即被拒。

这直接决定了四条路径的可行性：

| 路径 | 做法 | 账号风险 | 凭证风险 | 合规 | 稳定性 |
| --- | --- | --- | --- | --- | --- |
| A 后端裸 HTTP + cookie | 复现签名算法后请求 | 高（无浏览器指纹、请求特征明显） | 高（cookie 明文落盘） | 违反 N6 | 差，算法一改即失效 |
| A' Playwright 持久 profile | 真浏览器发请求，脚本拦截响应 | 低 | 中（凭证在本地浏览器 profile） | 合规 | 好，但重 |
| B 油猴点击卡片读弹层 | 页面内点击，读 DOM | 低 | 无 | 合规 | 受选择器影响 |
| C 脚本内同源 fetch | content script 的 fetch 不会自动带 `x-s`，仍需自造签名 | 中 | 无 | 等价于 A | 差 |

**一期采用 B，理由：**

1. 零逆向。签名由页面自身 JS 处理，脚本只读 DOM，不触碰任何私有接口，符合 N6。
2. 零凭证外泄。本地服务全程无登录态。
3. 最轻。无需额外浏览器实例，无需用户单独授权。
4. 首页卡片只暴露标题/封面/作者；**PC 端点卡片是当前页弹层（非新标签）**，正文、图片、首屏评论都在弹层内已渲染，读弹层 DOM 即可取全。

代价与应对：选择器依赖前端结构 → 选择器集中常量区 + 健康自检（页面无任何卡片时显式报错，不静默失败）。速度约 1.5–3s/条，单轮上限 50 条（§9.1）。

**降级/补采通道**：若需后台重跑或补采历史，二期接入 Playwright driver（A'），与 B 共用同一份 `CapturedNote` 输出契约（即 `capture_payload`），worker 不感知差异。

**图片下载归属**：图片为 CDN 直链，通常校验 `Referer` 而非 cookie，故由后端 `downloader` 带 `Referer: https://www.xiaohongshu.com/` 下载。若 spike 发现直链同样需要登录态，则回退到"浏览器侧下载 → 二进制 POST 给后端"，接口契约不变。

> **M0 前置 spike（必须先做）**：手动抓一次详情弹层的图片请求，确认除 `Referer` 外是否还有第二道校验。结论决定 downloader 位置。

## 6. 数据契约

### 6.1 目录结构

```
data/
├─ raw/
│  └─ note_{note_id}/
│     ├─ meta.json
│     ├─ raw_text.md          # 正文/文案纯文本，首行为标题
│     ├─ ocr_text.md          # 图文笔记才有，按 media 顺序拼接
│     ├─ comments.md          # 可选，首屏评论摘要
│     └─ images/
│        ├─ 01.jpg
│        └─ 02.jpg
└─ state/
   ├─ queue.sqlite
   └─ sync_state.json         # 二期：卡片 hash 与索引时间戳
```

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
| `schema_version` | 字符串 → 整数，升到 3 | 便于数值比较与迁移分支 |
| `note_type` | 新增 | 赞过列表含视频笔记，视频无 `images/`、不可 OCR，V1.1 未覆盖该分支 |
| `media[]` | 新增 | V1.1 §8.4 要求"ocr_text 保留原图名与 OCR 顺序对应"，但无字段承载，实现必然各写各的 |
| `content_hash` | 新增 | 判定正文变化；二期增量汇总依据 |
| `source_status` | 增 `pending` / `partial` | 原 ok/invalid 二分无法表达"正文成功、图挂了两张"这一最常见中间态 |
| `review_status` | 新增 | 区分"人看过确认"与"人没看"；缺此字段二期无法界定汇总范围 |
| `human_updated_at` | 新增 | 复核新鲜度留痕 |
| `system_suggest_model` / `system_suggest_at` | 新增 | 换模型后可比对建议质量，事后可复现 |
| `pipeline_version` | 新增 | OCR / 提示词 / 解析器版本，二期评估准确率必须能定位版本 |
| `comment_captured_count` | 新增 | 视频笔记的主要文本来源，需可度量 |
| `migrate_target` → `migrate_targets` | 单字符串 → 字符串数组 | 一条素材允许沉淀到多个知识库目录（§10.3） |

`human_final_category`、`source_url`、`capture_time`、`migrate_targets` 保持小写下划线、无嵌套对象，二期可直接映射为 YAML frontmatter（数组是 frontmatter 原生类型）。`media[]` 为唯一保留的嵌套结构，二期映射时降级为 `attachment_count`。

### 6.4 校验规则

- `migrate_targets`：数组，可为空（空数组 = 不迁移）。每项须符合 `"A"` / `"A/B"` / `"A/B/C"` 相对路径形态；不以 `/` 开头或结尾，不含 `..`、`~`、盘符、协议头；**去重后**落盘。任一项不合法则整体拒绝并返回明确错误（不做静默丢弃）。
- `human_final_category`：自由字符串，无枚举。代码不得内置任何分类白名单。
- `migrate_targets` 与 `human_final_category` 之间无强制同名关系（§6.5）。
- `system_suggest_category` 在 `confidence=low` 时允许为空字符串；禁止为填满字段而强行选类。

### 6.5 映射示例

| 素材内容 | human_final_category | migrate_targets |
| --- | --- | --- |
| AI Agent 面试题汇编 | AI Agent 面试 | `["面试题库/AI Agent面试题"]` |
| FDE 工程踩坑（同时属面试素材） | FDE 工程经验 | `["AI工程沉淀库", "面试题库/FDE踩坑"]` |
| 金铲铲阵容攻略 | 金铲铲阵容 | `["金铲铲阵容研究"]` |
| 日常随笔 | 日常分享 | `[]` |

### 6.6 视频笔记分支

赞过列表含相当比例视频笔记，其正文不可 OCR，需单独定义：

| 维度 | 图文笔记 | 视频笔记（`note_type=video`） |
| --- | --- | --- |
| `raw_text.md` | 正文全文 | 视频文案（desc），通常已含要点 |
| `images/` | 全部原图 | 仅封面 `01.jpg`（`media[0].role=cover`） |
| `ocr_text.md` | 生成 | **不生成**，缺该文件属正常 |
| `comments.md` | 可选 | **默认采集**，视频的主要补充信息源 |
| 分类输入 | 正文 + OCR | 文案 + 评论摘要（§11 D5） |
| 卡片段落（二期） | 要点 / 原文摘录 / 图片文字 | 要点 / 文案摘录 / 评论补充 |

**评论采集口径**（解决"视频讲了什么拿不到"的核心手段）：

- 弹层内评论区首屏已渲染，在 B 路径下**边际成本≈0**，故一期即采，但只留摘要不存全量。
- 过滤规则：仅保留 ①作者本人评论 ②置顶评论 ③点赞数 ≥ `COMMENT_MIN_LIKES`（默认 20）且长度 ≥ 15 字的评论。丢弃"求链接""111""蹲"类噪声。
- 上限：单篇最多 10 条，每条截断 300 字。
- `comments.md` 格式：`## 评论摘要` 下每行 `- [likes=120, author=yes] 内容...`
- **合规**：评论属他人 UGC，只存本地私有目录，绝不进 git，也不整段写入知识库（仅可摘要进卡片"评论补充"段）。

视频口播内容（ASR）一期不做（N7）：直链体积大、防盗链更严、转写成本与收益不匹配。若后续确有需求，走"下载 → 本地 ASR → `transcript.md`"，与 OCR 平级接入，不改动现有契约。

## 7. 接口契约

### 7.1 `POST /v1/ingest`

请求：

```json
{
  "batch_id": "uuid（脚本生成，重投时不变）",
  "captured_at": "ISO8601",
  "items": [{
    "note_id": "string",
    "source_url": "string",
    "note_type": "image|video|longtext",
    "capture_payload": {
      "title": "string", "desc": "string", "tags": [], "author": "string",
      "counts": {"like": 0, "collect": 0, "comment": 0},
      "publish_time": "string",
      "media": [{"url": "https://...", "role": "image|cover", "order": 1}],
      "comments": [{"text": "string", "likes": 0, "is_author": true}]
    }
  }]
}
```

`capture_payload` 由浏览器侧产出（§5.3 B 路径），后端不重新请求业务接口。该字段是 `capture` 抽象的序列化形式，二期 Playwright driver 产出同一结构。

响应 `202 Accepted`：

```json
{"batch_id": "uuid", "results": [{"note_id": "string", "status": "created|skipped|rejected|queued", "reason": "string"}]}
```

- `created`：新入队 → 脚本写 `processed_note_ids`
- `skipped`：服务端已有该 note → 脚本写 `processed_note_ids`
- `rejected`：缺 `xsec_token` 或 note_id 非法 → **不写** processed，计入待补采，console 告警
- `queued`：重复投递且已在队列 → 写 processed

### 7.2 `GET /v1/jobs?batch_id=`

返回该批次各条目处理进度，供排查。无此接口则失败只能翻日志。

### 7.3 幂等与重试

- 幂等键 `note_id`：目录存在且 meta 合法即 `skipped`。
- 同一 `batch_id` 可重复投递，结果一致。
- 队列持久化（SQLite），进程重启不丢。
- 单篇最多重试 3 次，退避 5s/15s/45s；仍失败记 `invalid` 进死信列表，等人工触发重跑。

### 7.4 相对 V1.1 的架构调整

V1.1 为"同步阻塞 + 进程锁 + 600s 超时返回 503"，两个硬伤：油猴同步等 600s 时标签页关闭即丢失请求；且该超时在正常量级下必然触发。改为**受理即返回 + 持久队列 + 单消费者**后，串行约束由"单 worker"天然保证，锁/超时/503 整段删除。

## 8. 验收标准

| 编号 | 验收项 | 判定方法 | 阈值 |
| --- | --- | --- | --- |
| AC-1 | 增量正确性 | 三轮：首轮 20 条、次轮新增 3 条、三轮无新增 | 次轮入库恰 3 条且无重复目录；三轮新增 0 |
| AC-2 | 漏采保护 | 人为使 1 条卡片缺 token | 不入 `processed`，次轮仍在待补采列表 |
| AC-3 | 幂等 | 同一 `batch_id` 连投 3 次 | 目录数不变，返回依次 `created/skipped/skipped` |
| AC-4 | 串行 | 5 个并发 POST，查看抓取时间段 | 区间不重叠，并发数恒为 1 |
| AC-5 | 契约完整性 | 逐条比对 §6.1/§6.2 | 产物齐全，必填字段非空，`media` 顺序与 `ocr_text.md` 段落一一对应 |
| AC-6 | 主键唯一 | 全库扫描 | `note_id` 无重复 |
| AC-7 | OCR 质量 | 仓库内固定 20 张标注样本（`tests/ocr_eval/`，不含隐私），CER = 字符级编辑距离 / 参考字符数 | 均值 ≤ 5%；单张 ≤ 12%；低清/手写样本单独统计不计均值 |
| AC-8 | 分类建议有效性 | 随机 30 篇人工判定建议可否直接采纳 | ≥ 60%（一期目标是降低人工输入量，非替代人工）；`low` 占比仅记录 |
| AC-9 | 隐私隔离 | `git check-ignore -v data/ .env`；`git status --short` | 均命中；`data/` 无文件出现在 status |
| AC-10 | 提交闸门 | 故意 `git add data/raw/note_x/meta.json` | pre-commit 阻断并提示 |
| AC-11 | 链接完整性 | 抽查 10 条入库记录 | `source_url` 100% 含 `xsec_token`；无"由 note_id 拼 URL"的代码路径 |
| AC-12 | 视频分支 | 采 3 条视频笔记 | `note_type=video`，无 `ocr_text.md` 且不报错，`media` 含 `cover`，`comments.md` 存在 |
| AC-13 | 多目标映射 | `migrate_targets` 填 2 项、含 1 项非法路径 | 合法项落盘且去重；含非法项时整体拒绝并报明确错误 |
| AC-14 | 无签名请求 | 静态检查 + 日志 | 服务端不存在调用 `edith.xiaohongshu.com` 的代码路径 |

AC-7 只对"印刷体清晰截图"成立。V1.1 的"随机抽 5 篇人工核对"样本量与口径都不可复现，故改为固定标注集 + 脚本计算。

## 9. 风险与运维

### 9.1 风险表

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 前端改版致选择器失效 | 采集中断 | 选择器集中常量区；页面无任何卡片时显式报错，不静默失败 |
| `xsec_token` 过期 | 单篇 `invalid` | 保留原链接，不刷新不绕过，人工决定是否重采 |
| 弹层加载慢于脚本读取 | 空正文 | 显式等待正文节点出现 + 超时标 `invalid`，不用固定 sleep |
| 账号风控 | 最坏封号 | 单 worker 串行 + 条目间隔 ≥ 3s + 单轮上限 50 条，超限暂停等下一轮 |
| 图片体积膨胀 | 磁盘占用 | 单篇 `image_count > 30` 只取前 30 张并记 `partial` |
| 日志泄露隐私 | 数据外泄 | 日志只打 `note_id`；标题/作者/正文/评论不进 stdout |

### 9.2 提交闸门（把"兜底"做成机制）

`.gitignore` 是弱约束，`git add -f` 即失效。增加两层：

1. `pre-commit` 钩子：暂存区含 `data/`、`*.log`、`meta.json`、`comments.md`、`.env*` 即阻断。
2. 提交前 secret 扫描（gitleaks 或等价）：拦截疑似 cookie / token 字符串（如 `a1=`、`web_session=`）。

## 10. 二期：汇总与知识库落库

### 10.1 输入与输出

- 输入：`source_status ∈ {ok, partial}`、`review_status = confirmed`、`migrate_targets` 非空的 note。
- 输出：Obsidian vault 内卡片 + 每个目标目录一份索引 + 可选附件。
- 触发：人工执行 `python -m pipeline.sync --target "面试题库/AI Agent面试题"` 或 `--all`；不做自动/定时触发（与 §1 一致）。

### 10.2 汇总粒度（已定：G-C）

| 方案 | 产出 | 优点 | 代价 | 结论 |
| --- | --- | --- | --- | --- |
| G-A 单篇卡片 | 1 素材 → 1 篇 md | 零失真、可溯源、LLM 调用短 | vault 退化为素材堆，检索仍靠 grep | 否 |
| G-B 主题综述 | 1 分类 → 1 篇长文 | 密度最高，最像"知识" | 长上下文易失真；素材增多须整篇重写，人工修改必被覆盖 | 否 |
| G-C 卡片 + 主题索引 | 单篇卡片（不可变）+ 每分类一份索引（可整份重算） | 溯源与密度兼得；索引幂等重算 | 文档数 ≈ 素材数 ×1.1 | **采用** |

**决策依据**：G-C 把"人工手写内容被重新生成覆盖"从**流程约束**（靠约定、靠提示词、靠记得别改）变成**结构约束**（索引是纯派生数据，卡片根本不重生成）。这是唯一不依赖开发者自律的方案，故采用。G-B 被否的核心原因不是质量问题，而是它把"每次新增素材"变成"重写一篇有人类编辑痕迹的文档"，冲突不可避免。

**已知代价（接受）**：vault 中 md 数 ≈ 素材数 ×1.1；浏览以索引页与 Dataview 为主，不能像长文那样从头读到尾。

**范围限定**：`review_status != confirmed` 或 `migrate_targets` 为空的素材不生成卡片；因此 `_xhs_cards/` 与索引的条目集合恒等于"已确认且已分配目标"的素材。

**派生综述（本期不做）**：若后续需要一篇成文的主题综述，应作为与索引同级的派生产物单独生成（`{target}/_summary.md`，可整份重算、不承载手写内容），不改变卡片的不可变性。本期不实现，留待 G-C 实跑后评估。

### 10.3 多目标映射的落库结构（V1.3 新增）

`migrate_targets` 支持多值后，**卡片不能归属某个目标目录**（否则一条素材要么复制多份、要么归属模糊）。改为：

```
{vault}/
├─ _xhs_cards/
│  └─ {note_id}.md                    # 全局唯一，append-only
├─ 面试题库/AI Agent面试题/
│  ├─ _index.md                       # 列出所属卡片
│  └─ _assets/{note_id}/01.jpg        # 仅 need_further_process=true 的附件
└─ AI工程沉淀库/
   └─ _index.md                       # 同一张卡片可被多个索引引用
```

- 卡片以 `note_id` 命名，全局唯一 → **一条素材物理只存一份**。
- 每个目标目录的 `_index.md` 通过双链 `[[note_id]]` 引用卡片；Obsidian 双链是 vault 级解析，跨目录引用无需复制文件。
- 改映射关系只需重算索引，不触碰卡片 → 人工在卡片上追加的笔记不会被冲掉。
- 未填任何 target 的素材不生成卡片，只留 raw。

### 10.4 增量同步与冲突

`state/sync_state.json`：

```json
{
  "cards": {"note_abc": "sha256:...", "note_def": "sha256:..."},
  "indexes": {"面试题库/AI Agent面试题": "2026-11-28T22:00:00+08:00"},
  "last_run": "ISO8601"
}
```

- 卡片已存在且 `content_hash` 未变 → 跳过，不调 LLM。
- 卡片不存在 → 生成。
- `content_hash` 变化 → 生成 `{note_id}-v2.md`，旧卡片顶部标 `superseded_by`，**不原地覆盖**。
- 索引整份重算（纯本地拼装），仅分类摘要段调一次 LLM。
- 目标文件存在但无 `<!-- generated-by: xhs-pipeline -->` 标记 → 判为人工文档，跳过并输出冲突报告。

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
（ocr_text.md 要点化，保留"图1/图2"顺序；视频笔记此段替换为"评论补充"）
```

索引 `{vault}/{target}/_index.md`：按 `captured_at` 倒序，每行 `- [[{note_id}]] 标题 — 一句话摘要`，末尾附可选 Dataview 片段。

### 10.6 安全约束

- `vault_root` 配置显式指定；目标路径 `resolve()` 后必须 `startswith(vault_root)`，否则拒绝。
- `migrate_targets` 二次校验（同 §6.4），防路径逃逸。
- 写盘用临时文件 + 原子 rename；`--dry-run` 输出清单不落盘。
- 二期同样禁止并发，一次只跑一个 target（`--all` 为串行循环）。

### 10.7 二期非目标

- 不做卡片间自动合并去重（语义重复由人工判断）。
- 不做向量检索。
- 不改动人工已写内容。

## 11. 待决事项

| 编号 | 议题 | 选项 | 建议 |
| --- | --- | --- | --- |
| D1 | 取数驱动 | A 后端裸 HTTP / A' Playwright / B 油猴读弹层 / C 脚本同源 fetch | **B（一期）+ A'（二期补采）**，见 §5.3 |
| D2 | 二期汇总粒度 | ~~G-A~~ / ~~G-B~~ / G-C | **已定：G-C**（§10.2） |
| D3 | 视频笔记 | A 不采 / B 只存封面+文案+评论 | **B**（已纳入 §6.6） |
| D4 | OCR 部署 | A CPU（单篇 5–8s）/ B GPU | A |
| D5 | 分类输入口径 | A 仅正文 / B 正文+OCR / C 再加 tags 与评论摘要 | B + 评论摘要（tags 噪声大） |
| D6 | 视频 ASR | A 一期不做 / B 二期接本地 ASR | A（N7） |

## 12. 里程碑

| 阶段 | 交付 | 出口条件 |
| --- | --- | --- |
| M0 | spike：确认图片直链是否只需 `Referer`；确认弹层 DOM 可取到正文/图/首屏评论 | 结论写入 §5.3 |
| M1 | 骨架：目录约定、store 原子写、幂等 ingest、持久队列（fixture 驱动，不连真站） | AC-3 / AC-5 通过 |
| M2 | userscript + DOM capture（含视频分支与评论） | AC-1 / AC-2 / AC-10 / AC-11 / AC-12 通过 |
| M3 | OCR + 分类建议 | AC-7 / AC-8 通过 |
| M4 | 人工复核辅助（校验脚本 + 缺失字段报告） | 全量 AC 通过 |
| M5（二期） | 汇总入库（多目标索引） | §10 规则在 dry-run 与实跑下一致 |
