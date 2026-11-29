# xhs-likes-pipeline

> 把「赞过」从平台的临时列表，变成自己电脑里可检索、可归类、可沉淀的素材库。

小红书网页版「赞过」是一份只会增长的列表：不能全文检索、图片里的文字搜不到、不能导出、跟本地知识库完全隔离。这个项目在**本地**搭一条流水线，把赞过的笔记抓成原始素材（正文 / 原图 / OCR 文本），给一条 AI 分类建议，剩下的判断权全部留给人。

**状态：v1.0.0 已发布。** 采集链路（启动浏览器 → 扫码一次 → 自动进赞过页下滑 → 读响应挖 token → 详情解析 → 媒体下载 → OCR → 分类建议 → 落盘 → 人工复核）已完整实现，并在真实账号上跑完 **806 条**（全量 `ok`，0 条缺媒体）。185 个 Python 测试离线全绿。说明页见 [项目主页](https://whykathy.github.io/xhs-likes-pipeline/)。

## 文档导航

| 想知道 | 看 |
| --- | --- |
| 怎么装、怎么跑、出问题怎么查 | 本页下文（快速开始 / 排障） |
| 怎么参与：环境、测试、提交前检查 | [CONTRIBUTING.md](./CONTRIBUTING.md) |
| 这个版本改了什么、升上去要注意什么 | [CHANGELOG.md](./CHANGELOG.md) |
| 下一步做什么 | [Issues](https://github.com/WhyKathy/xhs-likes-pipeline/issues) 与[里程碑](https://github.com/WhyKathy/xhs-likes-pipeline/milestones) |

## 快速开始

```bash
# 1. 装依赖。只有一个：Playwright，它驱动你本机已经装好的 Chrome
pip install -r requirements.txt

# 2. 启动本地服务（除浏览器外零依赖，只用标准库）
python3 -m service serve

# 服务会打印接口地址和配对 token，写进 data/state/runtime.json
# Ctrl-C 停止；队列在 data/state/queue.sqlite，进程重启不丢
```

```bash
# 3. 另开一个终端启动采集，Chrome 会自己弹出来
python3 -m service capture
```

第一次跑会停在登录页：**扫一次码**。登录态存进 `data/browser-profile/`（Chrome 自己的 profile 目录，已 gitignore），之后每次都复用，不必再扫。

登录后它自己进「赞过」页、自己往下滑，边滑边把 `(note_id, xsec_token)` 投给本地服务。采集结束关掉浏览器窗口就行，服务会继续串行抓正文、下图、OCR、出分类建议。

结果在 `data/raw/note_{id}/`。中途想停，Ctrl-C 或直接关窗口都可以：已投递的条目在队列里，重启不丢。

```bash
python3 -m service capture --idle 5          # 连续 5 轮没有新条目才算到底（默认 3）
python3 -m service capture --max-rounds 50   # 最多滑 50 轮（默认 400）
python3 -m service capture --keep-open       # 结束后留着窗口，便于人工核对
```

地址里是 `tab=liked` 不是 `tab=likes`。代码写死了正确参数，但你手动改地址栏时要注意：写错不报错，会安静地停在「笔记」标签——采到的是你自己发的帖子。

可选增强：

```bash
pip install -r requirements-ocr.txt     # 图片 OCR
export PIPE_LLM_API_KEY=sk-...          # LLM 分类建议（OpenAI 兼容接口）
export PIPE_LLM_BASE_URL=https://api.openai.com/v1
export PIPE_LLM_MODEL=gpt-4o-mini
```

```bash
python3 -m service doctor    # 环境自检：写权限、OCR、LLM、端口、队列、已采数量
python3 -m service stats     # 队列统计
python3 -m service dead      # 列出失效条目（笔记被删/私密）
python3 -m service revive    # 重新排队失效条目
python3 -m service refetch   # 重新排队「已完成但媒体没落全」的条目（补缺口，见下）
python3 -m service reparse   # 改了解析规则后，用存档 HTML 就地回填，不重新请求站点
python3 -m service probe URL # 匿名抓一条笔记，诊断卡在哪一步（不写数据，见下）
```

### 数据缺口怎么补

三种缺口，三种处置，别混：

| 现象 | 队列里长什么样 | 处置 |
| --- | --- | --- |
| 请求失败（网络、5xx） | `failed` | 自动重试；连续失败记 dead，`revive` 复活 |
| 笔记不可浏览（token 过期/已删） | `dead`，meta 是 `invalid` | 不自动重试。下次采集拿到新 token 时 `enqueue` 会自己复活 |
| 请求成功但媒体没落全 | `done`，meta 是 `partial`，`image_count > 媒体数` | `python3 -m service refetch` 重排，再跑一轮 |

`refetch` 的判据只有一个：`store.is_done()`。它是全项目对「这篇齐不齐」的唯一口径——
口径一多，就会出现「报表说齐了、磁盘上空着」。

### 先探一条，确认卡在哪

某条笔记采不到正文时，别急着怀疑整条链路。`probe` 会单独抓这一条，按固定顺序给出结论：

```bash
python3 -m service probe 'https://www.xiaohongshu.com/explore/xxxxxxxx?xsec_token=xxxx&xsec_source=pc_user'
```

| 结论 | 含义 | 下一步 |
| --- | --- | --- |
| `ok` | 匿名也拿到了正文/图片/互动数 | 这条没问题，问题在队列或节奏 |
| `unavailable` | 笔记删除/私密/token 过期 | 换一条新鲜的链接重试，不是环境问题 |
| `login_required` | 匿名打不开。这是**正常结果**——正文本来就由带登录态的浏览器取 | 不用处理，除非所有条目都这样 |
| `no_state` | 没拿到内嵌状态（被拦 / 改版） | 加 `--dump page.html` 看响应体 |
| `parse_failed` | 有状态但字段对不上 | 加 `--dump`，改 `detail.parse_detail` 即可，不用重新抓站 |

链接从浏览器地址栏复制即可（必须是打开某篇笔记后的地址，带 `xsec_token`）。APP 的分享短链 `xhslink.com` 不含 note_id，要先打开再从地址栏复制。

跑测试：

```bash
python3 -m unittest discover -s tests -t .   # 185 个，全离线，不需要登录
```

---

## 它不做什么

先把边界说清楚，比说功能重要：

- **不爬虫。** 没有定时任务、没有后台轮询、没有并发抓取。只有你执行一次 `capture` 时它才动，滑到底就停。
- **不复现签名算法。** 不逆向 `x-s` / `x-t`，不调私有接口，不碰验证码。
- **不把登录态交给服务代码。** cookie、`a1`、`web_session` 只存在 `data/browser-profile/` 这个 Chrome profile 里，服务代码不读、不导出、不写进日志或配置。
- **不替你做分类。** LLM 只给建议和置信度，最终分类权、迁移权、落库权都在人手上。

## 三条设计原则

| 原则 | 落法 | 为什么 |
| --- | --- | --- |
| 人触发 | 动手的是一次 `capture` 命令，不是定时任务 | 固定周期是风控最容易识别的特征 |
| 串行 | 单消费者，并发恒为 1；限的是每分钟请求数，不是两条之间的间隔 | 间隔会被处理耗时吞掉，速率不会 |
| 凭证不出浏览器 | 取数由 Chrome 带着自己的 cookie 完成 | 服务代码一旦接触登录态，泄露面就从「本机」变成「本机 + 一份长期凭证」 |

## 数据流

```text
采集端（Chrome + Playwright）          本地服务（Python）               文件系统
┌────────────────────────────┐   ┌──────────────────────────┐   ┌──────────────────────┐
│ 1. 自动进赞过页、自动下滑    │   │ 4. 幂等入队（SQLite）     │   │ data/raw/note_{id}/  │
│ 2. 读页面自身的接口响应      │──▶│ 5. 浏览器取详情页 HTML    │──▶│  ├─ meta.json        │
│ 3. 挖出 note_id + token     │   │ 6. 解析 __INITIAL_STATE__ │   │  ├─ raw_text.md      │
└────────────────────────────┘   │ 7. 下图 → OCR → LLM      │   │  ├─ ocr_text.md      │
     采集端不发业务请求           └──────────────────────────┘   │  ├─ detail.html.gz   │
                                                                │  └─ images/01.jpg    │
                                                                └──────────────────────┘
                                                   人工复核 ──▶ 填分类 / 目标目录 / 是否加工
                                                   二期汇总 ──▶ Obsidian vault
```

人工复核是流水线上的必经闸门，不是可选步骤：没填分类和目标目录的素材，永远不会进入知识库。

## 取数为什么这样切

三段数据用三种取法，各自选最省事、最不易失效的那条：

| 段 | 在哪 | 怎么拿 | 为什么不用别的方式 |
| --- | --- | --- | --- |
| 赞过列表 | 采集端（Chrome） | 自动下滑，读页面**自己发出的**接口响应，从响应里挖 `note_id` 与 `xsec_token` | 列表需要登录态；不自己发请求、不造签名、不依赖 DOM 类名 |
| 笔记正文 | 后端（同一个浏览器） | 真实导航一次，从**运行时** `window.__INITIAL_STATE__` 取 `note.noteDetailMap[id].note` | 匿名 GET 与 `context.request` 都拿不到正文，见下 |
| 图片 / 封面 | 后端 | 直链普通 GET | 无需 Referer、无需凭证 |

四条来自实测的硬事实（不是推断）：

1. **匿名 GET 详情页拿不到正文。** 带 token 能拿到 200 和一段 `__INITIAL_STATE__`，但里面没有 note 节点——806 条里 277 条如此。正文是登录后才给的。
2. **`context.request` 也不行。** Playwright 的 request 走自己的 TLS 栈，指纹不是 Chrome 的，实测被 `ECONNRESET` 直接重置；而同一时刻 `page.goto` 畅通。侥幸返回时给的也是 37KB 空壳。所以只走导航。
3. **要取「运行时」的 state，不是 HTML 里的。** `<script>` 里那段是 SSR 直出的原始 state，服务端这次可能压根没填 note（`noteDetailMap` 是个空 Map）；真实数据是前端拿到接口响应后写进 JS 对象的。判据看运行时、内容取文本，两者必然打架。
4. **state 里会混进 `new Map([])`。** `AiNoteDetailStore` 里一个无关的空 Map，会让整段 31KB state 的 JSON 解析失败，报错还指向语法位置。解析器必须容错，否则一个杂质毙掉整页。

另外三条踩过的坑：

- **赞过页卡片的 `<a>` href 里没有 `xsec_token`**（实测 41 条全是裸链接），token 只在页面接口响应里，或点开笔记后的地址栏。这是设计上的关键分岔：按「从卡片链接取 URL」的思路做，拿到的全是裸链接，一条都打不开。
- 赞过页的 query 是 `tab=liked`，不是 `tab=likes`。写成 likes 不报错，会安静地落到「笔记」标签，采到自己发的帖子。
- 详情页是客户端渲染，`domcontentloaded` 时只有骨架。固定等 1.2s 拿到 37KB 空壳，等 3s 才是 345KB 完整页——等多久不能拍脑袋，要等「正文出现」这个信号。

第 3、4 条是 2026-11-28 那次「806 条里 774 条解析失败」的根因。当时的表现很有欺骗性：日志说「没有 note 数据」，但同一条笔记手动打开一切正常。

采集端**不解析正文**，只做「捡 ID 和 token」这一件事，所以前端改版最多影响一条挖掘规则，不会让整条流水线停摆。


## 一条素材长什么样

`data/raw/note_{id}/meta.json`（节选）：

```json
{
  "schema_version": 3,
  "note_id": "65f0...",
  "source_url": "https://www.xiaohongshu.com/explore/...?xsec_token=...",
  "note_type": "image",
  "source_status": "ok",
  "media": [{"file": "images/01.jpg", "role": "image", "ocr_order": 1, "source_url": "https://..."}],
  "system_suggest_category": "AI Agent 面试",
  "system_suggest_confidence": "medium",
  "human_final_category": "",
  "review_status": "pending",
  "migrate_targets": [],
  "need_further_process": true
}
```

两个正交状态字段，不用单一枚举：

| `source_status` | 含义 | `review_status` | 含义 |
| --- | --- | --- | --- |
| `pending` | 已入队未开始 | `pending` | 人还没看 |
| `ok` | 正文 + 媒体全取到 | `confirmed` | 人已确认分类（才进知识库） |
| `partial` | 正文成功但媒体不全（仍可用） | `skipped` | 判定无沉淀价值，永久排除 |
| `invalid` | 笔记失效 / Token 过期（保留占位与原链接） | | |

`migrate_targets` 是数组，一条素材可以同时沉淀到多个知识库目录。

## 代码结构

```text
xhs-likes-pipeline/
├─ service/                       # 本地服务 + 采集端
│  ├─ cli.py                      #   capture / serve / doctor / stats / dead / revive / refetch / reparse / probe
│  ├─ httpapi.py                  #   /ping /v1/ingest /v1/jobs /v1/comments /v1/revive
│  ├─ queue.py                    #   SQLite 持久队列，claim_next 用 BEGIN IMMEDIATE
│  ├─ worker.py                   #   单消费者（串行度恒为 1），编排下面五个
│  ├─ pacing.py                   #   两条通道的速率上限 + 长停顿 + 会话预算
│  ├─ browser.py                  #   Playwright：启动采集、自动下滑、CDP 读响应、导航取详情、验证页识别
│  ├─ detail.py                   #   __INITIAL_STATE__ → 归一字段
│  ├─ downloader.py               #   媒体直链下载，单张失败不影响其它
│  ├─ ocr.py                      #   Vision / PaddleOCR 双后端，缺依赖时降级
│  ├─ classifier.py               #   LLM 分类建议，拿不准就返回空 + low
│  ├─ config.py                   #   路径、端口、环境变量
│  └─ store.py                    #   目录契约 + meta 原子写 + 字段校验
├─ tests/
│  ├─ fixtures/                   #   两份模拟详情页 HTML（图文 / 视频）
│  ├─ test_detail.py              #   解析层：字段归一、id 校验、坏 JSON、new Map 容错
│  ├─ test_store.py               #   契约层：路径校验、原子写、人工字段保留、完成判据
│  ├─ test_queue.py               #   队列层：顺序打散、回队重掷、复活、老库升级
│  ├─ test_browser.py             #   取数层：挖掘规则、验证页与「单条失效」的分流判据
│  ├─ test_pipeline.py            #   全链路（fixture 驱动，不联网）
│  ├─ test_api.py                 #   接口层：真起服务，测鉴权与幂等
│  └─ test_probe.py               #   探针：五选一结论的判定
├─ .github/                       # Issue / PR 模板
├─ .pre-commit-config.yaml        # 提交前闸门（私有路径 + 凭证扫描）
├─ tools/                         # 闸门（check_paths / check_secrets）与批量脚本（run_batch / backfill_ocr）
├─ docs/
│  └─ index.html                  #   项目主页
├─ data/                          # 采集产物与浏览器 profile（gitignore）
├─ CHANGELOG.md                   # 每个版本改了什么
└─ CONTRIBUTING.md                # 参与开发：环境、测试、提交前检查
```

除 Playwright 外**没有任何第三方依赖**：服务、队列、OCR 降级、LLM 调用都只用 Python 3.10+ 标准库。这个项目最容易失败的地方在环境配置，不在代码——一个「装不上 paddle 就跑不起来」的采集工具，实际上等于跑不起来。OCR 缺依赖时只降级，`pipeline_version` 记 `ocr=none`，不把每条素材都打成 `partial`。

## 参考实现

这套设计不是凭空想的，取数路径是从几个公开项目里读出来的，四条关键结论都做过交叉验证。

| 项目 | 借了什么 |
| --- | --- |
| [DajiaoFish/Social-favboard](https://github.com/DajiaoFish/Social-favboard) | 只读页面自身响应、不自己发请求这条路；`note_id + xsec_token` 通用挖掘；垃圾标题过滤；本机端口探测 + 配对 token；积压重发 |
| [bonchiang96/xiaohongshu-importer](https://github.com/bonchiang96/xiaohongshu-importer) | `__INITIAL_STATE__` → `noteDetailMap[id].note` 的解析路径；图片直链可匿名下载 |
| [JoeanAmier/XHS-Downloader](https://github.com/JoeanAmier/XHS-Downloader) | 详情页 HTML 解析路线的交叉验证；请求间隔与重试策略 |
| [chubbyguan/chubbyskills](https://github.com/chubbyguan/chubbyskills) | 二期：多平台内容入知识库的组织方式 |

另有一些项目（`Spider_XHS`、`RedCrack` 等）走的是复现 `x-s` 签名的路线。本项目**不采用**——它需要跟着前端 JS 一起改，维护成本远高于收益，也越过了本项目的合规红线。

**许可注意**：Social-favboard 与 xiaohongshu-importer 均为 MIT，本项目借鉴其技术路径并重写实现；**XHS-Downloader 是 GPL-3.0，只做了行为层面的交叉验证，未复制任何代码**——把 GPL 代码并进 MIT 项目会让整个仓库连带受 GPL 约束。

## 出问题怎么查

先跑 `python3 -m service doctor`，它会告诉你环境缺哪一块。再按现象对号入座：

| 现象 | 看哪一节 |
| --- | --- |
| 一条也采不到 | [先探一条，确认卡在哪](#先探一条确认卡在哪) |
| 采完了但某几条缺图 / 媒体数对不上 | [数据缺口怎么补](#数据缺口怎么补) |
| 跑着跑着被要求拖动滑块 / 页面打不开 | [跑着跑着被要求验证怎么办](#跑着跑着被要求验证怎么办) |
| 图片全 403，或整篇只剩正文 | [图片整段 403 与「笔记暂时无法浏览」的区别](#图片整段-403-与笔记暂时无法浏览的区别) |
| 队列一直显示 `processing`、进程已死 | 新进程启动会自动回收超时残留（默认 15 分钟）；要立即处理用 `python3 -m service revive` |
| 测试成片报错、`git commit` 失败 | [CONTRIBUTING「环境坑」](./CONTRIBUTING.md) |

批量操作脚本（随仓库分发，`--help` 看全部参数）：

```bash
python3 tools/run_batch.py --help          # 不开 HTTP 服务，把队列跑到空
python3 tools/backfill_ocr.py --help       # 给已落盘笔记补 OCR，不访问站点
python3 tools/classify_run.py --help       # 给已落盘笔记补 LLM 分类建议
```

分类建议要配 LLM 才能跑：设 `PIPE_LLM_BASE_URL` / `PIPE_LLM_API_KEY` /
`PIPE_LLM_MODEL` 三个环境变量，或在 `data/state/config.json` 写 `llm` 段。
没配时脚本直接报错退出，不会写空建议。建议只写 `system_suggest_*`，
人工复核字段一律不动：

```bash
python3 tools/classify_run.py --dry-run    # 先看会处理哪些，不请求
python3 tools/classify_run.py --limit 30   # 先跑 30 篇看效果
python3 tools/classify_run.py              # 全量；已写过建议的默认跳过
```

## 已知限制

这些是当前实现的真实边界，不是待办清单：

| 限制 | 说明 |
| --- | --- |
| 评论只能被动拿到 | 详情页 HTML 里没有评论，它是独立分页接口。一期不主动去要（要模拟滚动+翻页，风控暴露与收益不成比例）。你自己滑到评论区时，那些请求会被顺路存下来。**字段映射是尽力而为，没在真实响应上验证过**——所以它缺了不会影响 `source_status`，也不会阻塞任何流程 |
| 图片直链走裸连接，403 时降级到浏览器 | 两个参考实现都没设 Referer，说明 CDN 平时不校验来源；实测补 Referer 也不改变 403 结果。浏览器通道是兜底，不是常态，见下面「图片整段 403」 |
| 无管理界面 | 人工复核直接改 `meta.json`。这是一期明确的范围外，不是遗漏 |
| OCR 需要自备环境 | PaddleOCR 在 Apple Silicon 上的安装有坑，先看官方文档。不装不影响采集 |
| 一次一个采集窗口 | `capture` 自己开窗口。同时跑两个会各投各的，靠服务端幂等收敛，不会重复落盘 |
| 节奏是"每分钟几次"，不是"每条隔几秒" | 详情页 6 篇/分钟、图片 25 张/分钟两条通道分开限速，见下节。800 条要一小时以上，这是刻意的 |

### 为什么限的是速率，不是间隔

一开始的做法是"每篇之间随机停 1.5–3 秒"。它没用，因为**速率 = 1/(延时 + 处理时间)**，处理一变快，延时就白设了。

实测数据：一次 44 分钟、501 条的全量采集，前 25 分钟 7.2 条/分钟，后 15 分钟涨到 **16.2 条/分钟**，随即被风控。原因不是间隔缩短，而是后段进入视频密集区——视频笔记只有 1 个媒体、没有 OCR，单条 3.7 秒就处理完，那 1.5 秒的延时被处理时间吞掉了。

第二条通道当时完全没管：图片 2690 张 / 44 分钟 ≈ **61 张/分钟**，而且是裸 `urllib`（无 cookie、无 Referer）。它是先响的那个——某篇 17 图的笔记在两秒内打 17 个请求，整篇 403。

现在两条通道各有速率上限，由 `service/pacing.py` 统一控：

| 通道 | 默认 | 环境变量 |
| --- | --- | --- |
| 详情页导航 | 6 篇/分钟 | `XHS_NOTES_PER_MIN` |
| 图片直链 | 25 张/分钟 | `XHS_IMAGES_PER_MIN` |
| 长停顿 | 每 18 篇歇 20–60s | `XHS_PAUSE_EVERY` / `XHS_PAUSE_MIN` / `XHS_PAUSE_MAX` |
| 单次会话上限 | 25 分钟 | `XHS_SESSION_MINUTES`（0 = 不限） |

长停顿比"把每条间隔拉长"划算：它破坏的是"连续匀速"这个形态，而不增加总时间太多。

### 顺序也是形态：为什么不按点赞时间采

限速只解决了"多快"，没解决"按什么顺序"。队列原来的取用顺序是 `created_at`，
而入库顺序恒等于「赞过」列表的滚动顺序——也就是**点赞时间线的逆序**。
按它逐条访问，等于把自己的点赞历史按时间念一遍给站点听；这个特征跟速率无关，降速降不掉。

现在每条作业在入队时领一个随机键（`jobs.shuffle_key`），取用按它排序（`ORDER BY shuffle_key, rowid`）：

| 场景 | 行为 |
| --- | --- |
| 新入队 | 入队时掷一次，之后稳定不变 |
| 软失败回队 | 重掷，避免"同一条下一秒又被抽中"的连打 |
| `revive` 复活 | 重掷，避免"同一批人工作业"又连成一段 |
| 老库升级 | 启动时给存量行补随机键，否则打乱只对新数据生效 |

为什么不用 `ORDER BY RANDOM()`：它每次重抽，一条作业可能连续多次排在队头，形成饥饿；
随机键定一次，顺序被打散而每条都必然推进。

### 跑着跑着被要求验证怎么办

实测的一次：连续跑了 44 分钟、500 多篇之后，站点开始把详情页**转走**，浏览器窗口里出现验证页。日志特征不是 403，而是

```text
Page.content: Unable to retrieve content because the page is navigating
```

三条笔记里挂一条，接着越来越密——这是页面在被服务端重定向，不是单篇笔记的问题。

现在有三层防线：

1. **早期降速**：任何一次"读不到正文"就把两条通道一起降 1.5×，不等确认
2. **连续失败停机**：连着 3 篇抓不到正文，判定环境已变，降 2× 并停机
3. **识别验证页**：标题/正文命中「安全验证」「拖动滑块」「访问过于频繁」，或路径是 `/verify`、`/captcha`，立刻抛 `SiteRestricted`

后两种情况都会把当前作业**放回队列且不消耗重试次数**。接着请求只会让登录态被标得更重。

恢复顺序：

```bash
# 1. 冷却。别急着试，半小时内重复请求只会延长封锁
sleep 1800

# 2. 用默认的保守节奏接着跑，剩下的作业还在队列里，不用重新采集
python3 -m service serve
```

如果冷却后打开小红书仍要求验证，说明登录态本身被标记了：手动在那个 Chrome 窗口里过一次验证，profile 会带着新状态继续用。

### 图片整段 403 与「笔记暂时无法浏览」的区别

两种情况都表现为「正文拿到了、图没了」，处置完全相反，先分清。

**图片整段 403（CDN 侧瞬时封锁）。** 实测一次：12 分钟内 47 个图片请求 100% 403，跨 35 条笔记，视频封面也不例外。随后同一批 URL 在独立进程里裸请求就 200。为了排除请求头因素，逐个试过：

| 试法 | 结果 |
| --- | --- |
| 裸 urllib / 加 Chrome UA / 加 Referer / 改 https | 全部 200 |
| 浏览器开着但不导航 | 200 |
| 页面正在加载首页、自己刷一堆图 | 200 |
| 取浏览器**刚加载过**的 URL 立刻再拉一次 | 200 |

所以它不是防盗链、不是请求头、不是「同一 URL 重复取用」，也不是页面自己把配额吃掉了。
结论只能落到「这个客户端在一段时间里被 CDN 挡了」，且窗口是分钟级的、会自己恢复。

现在下载器遇到 403 会**直接切到浏览器上下文取图**：在已登录页面里 `fetch`，TLS 指纹、
cookie 与 Referer 都是浏览器自己的，不必在封锁窗口里空等；实际用的通道写进
`meta.json` 的 `pipeline_version`（`media=direct` / `browser` / `mixed`），日后能归因。
两条通道都受同一套速率上限约束。浏览器通道也失败时仍落 `partial`，此时先拿一条 URL
在干净进程里试一次：200 就说明窗口已过，继续跑就行。

代价是这段时间采的笔记会落成 `partial` + 0 媒体。它们会自己回来：
`is_done` 判 `image_count > 媒体数` 为未完成，`python3 -m service refetch` 重排，再跑一轮即可。
本项目实测 35 条（8 图文 + 27 视频）就是这样补回来的，最终 806 条全 `ok`、0 条缺媒体。

**笔记暂时无法浏览（`error_code=300031`）。** 详情页会被转到
`/404?source=/404/sec_xxx&error_code=300031&error_msg=当前笔记暂时无法浏览`。
这是**单条**的事（token 过期/已删除），不是风控。判据里有一个坑：这个 404 落地页的
查询串带 `verifyMsg=`，早期版本用「URL 里有没有 verify」判风控，于是把每一条过期 token
都当成「站点要求验证」，队列第一条就停掉整轮——128 条待抓再也推不动。
现在按**路径**判（`/verify`、`/captcha`、`/website-login`），并单独抛 `NoteUnavailable`
记 `invalid`，等下次采集拿到新 token 由 `enqueue` 复活。

## 隐私

仓库里只有代码。以下内容由 `.gitignore` + pre-commit 钩子双层拦截，绝不提交：

```text
data/            # 全部采集素材（正文、图片、OCR、meta、评论）
internal/        # 立项、PRD、流程规范
*.log  logs/     # 日志
.env  .env.*     # 环境与密钥
cookie / a1 / web_session 相关文件
```

钩子要手动装一次——git 的设计里钩子不随仓库分发：

```bash
pip install pre-commit
pre-commit install
```

装了之后，`git add -f data/raw/xxx/meta.json` 会在提交时被直接拒绝。`.gitignore` 只是「默认不跟踪」，一句 `-f` 就能绕过；而这类失误不可逆——一旦 push 到公开仓库，素材和 cookie 就进了别人的 clone。

`data/` 下的 `meta.json` 含人工分类与迁移记录，`comments.md` 含他人 UGC —— 这两类最容易在截图、贴代码、提 issue 时误带出去，提交前请自查。

## 风险申明

平台前端与接口会不定期变更，响应结构与页面结构属于预期维护项。本项目依靠你自己浏览器里已有的登录态工作，不逆向私有接口，尽可能降低账号风险，但**无法完全规避平台风控**。使用即表示你理解并自行承担该风险；请勿用于批量采集、商业抓取或任何违反平台条款的用途。

## 版本路线

路线图只到里程碑粒度，具体待办在 [Issues](https://github.com/WhyKathy/xhs-likes-pipeline/issues)。想加东西先开 Issue 说清场景与理由，讨论后再动手——不要直接提实现好的 PR。

| 版本 | 内容 | 状态 |
| --- | --- | --- |
| v1.0.0 | 一期交付：自动采集 → 详情解析 → 媒体下载 → OCR → 分类建议 → 人工闸门。真实账号 806 条全量归档 | 已发布（2026-11-29） |
| v1.1.0 | 补强：AC-7 的 OCR 质量测量、图片走浏览器通道、`processing` 残留自动回收、临时脚本归位、CI | [进行中](https://github.com/WhyKathy/xhs-likes-pipeline/milestone/2) |
| v2.0.0 | 二期：汇总入库（多目标映射 + 每目录索引 + 增量冲突），可选视频 ASR | [未开始](https://github.com/WhyKathy/xhs-likes-pipeline/milestone/3) |

## License

MIT
