# xhs-likes-pipeline

把「赞过」从平台里一条越滚越长、却搜不动的列表，搬成自己硬盘上可检索、可归类、可沉淀的素材库。

你的赞过列表只会变长：搜不了、图片里的字搜不到、导不出，跟自己的笔记工具毫无关系。这个项目跑在你自己电脑上——执行一次，它把赞过的笔记连同正文、原图、OCR 文本一起抓下来，附一条分类建议，最后归不归档由你说了算。

> **v1.1.0 已发布** · 真实账号 806 条全量归档（全 `ok`，0 条缺媒体）· 195 项测试在 ubuntu + macOS 全绿
>
> 仓库里只有代码和方法，**不存任何采集数据**。登录态、正文、图片、OCR 都只在你本机。

它能帮你：

- 把赞过列表一次搬到硬盘，不用装扩展、不用手动滚动
- 给每条素材一条分类建议，采纳还是改名由你拍板
- 采坏了能补、卡住了能查，不用重新抓一遍
- 把登录态留在浏览器里，服务代码碰不到 cookie

## 🚀 快速开始

```bash
pip install -r requirements.txt    # 唯一必需依赖：Playwright，驱动本机已装好的 Chrome
python3 -m service serve           # 启动本地服务（另开一个终端跑下一条）
python3 -m service capture         # Chrome 自己弹出，登录、进赞过页、自动下滑
```

第一次跑停在登录页时**扫一次码**。登录态存在 `data/browser-profile/`（Chrome 自己的 profile，已 gitignore），之后复用，不必再扫。采完关掉窗口即可，服务会继续抓正文、下图、OCR、出分类建议。结果在 `data/raw/note_{id}/`，中途停止不丢进度（队列在 `data/state/queue.sqlite`）。

```bash
python3 -m service capture --idle 5          # 连续 5 轮无新条目才算到底（默认 3）
python3 -m service capture --max-rounds 50   # 最多滑 50 轮（默认 400）
python3 -m service capture --keep-open       # 结束后留窗口，便于人工核对
```

跑起来长这样：

```text
$ python3 -m service stats
{
  "queued": 0,
  "processing": 0,
  "done": 806,
  "failed": 0,
  "dead": 0,
  "total": 806
}
```

地址是 `tab=liked` 不是 `tab=likes`。代码写死了正确参数，手动改地址栏时注意：写错不报错，会安静停在「笔记」标签，采到自己发的帖子。

可选增强（不装也能跑完整链路，只是没有 OCR 文本 / 分类建议留空）：

```bash
pip install -r requirements-ocr.txt     # 图片 OCR：macOS Vision 优先，PaddleOCR 兜底
export PIPE_LLM_API_KEY=sk-...          # LLM 分类建议（OpenAI 兼容接口）
export PIPE_LLM_BASE_URL=https://api.openai.com/v1
export PIPE_LLM_MODEL=gpt-4o-mini
```

## 🏷️ 分类是怎么给的

系统给的是**建议**，不是结论。每条素材落盘时带一组 `system_suggest_*`，人工复核字段另放一处，系统永远不会覆盖你填的结果。

几条真实素材（标题节选，数据本身不进仓库）：

| 标题 | 系统建议 | 置信度 | 人做什么 |
| --- | --- | --- | --- |
| 大模型面试面经 | 大模型面经 | high | 直接采纳 |
| 如何快速获得大量铜币和内功，打造材料等 | 逆水寒攻略 | high | 直接采纳 |
| LLM Agent、RAG 开发方向实习机会！ | 大模型学习 | medium | 改名 / 归到「求职机会」 |
| 文献汇报是怎么流行起来的风气啊 | 科研方法 | medium | 复核后采纳 |
| 我男朋友的 20 个女朋友……😅 | 妆容教程 | medium | 标题看不出，标签是妆前妆后 / 换头术 |

`medium` 要看一眼，`high` 也不保证全对——抽检 30 篇里有 6 条需要改名，所以**人工复核是必经闸门**：没填分类和目标目录的素材，永远不会进入知识库。

一条素材的 `meta.json`（节选，URL 已脱敏）：

```json
{
  "note_id": "65f0…",
  "note_type": "image",
  "source_status": "ok",
  "system_suggest_category": "大模型面经",
  "system_suggest_confidence": "medium",
  "system_suggest_model": "llm",
  "human_final_category": "",
  "review_status": "pending",
  "migrate_targets": [],
  "need_further_process": true
}
```

两个正交状态字段，各管一段：

| `source_status` | 抓取状态 | `review_status` | 人工状态 |
| --- | --- | --- | --- |
| `pending` | 已入队未开始 | `pending` | 人还没看 |
| `ok` | 正文 + 媒体全取到 | `confirmed` | 已确认分类（才进知识库） |
| `partial` | 正文成功但媒体不全 | `skipped` | 判定无沉淀价值，永久排除 |
| `invalid` | 笔记失效 / token 过期 | | |

`migrate_targets` 是数组，一条素材可以同时沉淀到多个目录。复核目前直接改 `meta.json`（无管理界面，一期明确的范围外）。

### 批量补分类

素材已经落盘、当时没配 LLM 或想重跑时：

```bash
python3 tools/classify_run.py --help       # 给已落盘笔记补 LLM 分类建议
python3 tools/classify_run.py --dry-run    # 先看会处理哪些，不请求
python3 tools/classify_run.py --limit 30   # 先跑 30 篇看效果
python3 tools/classify_run.py              # 全量；已写过建议的默认跳过
```

要配 LLM：设 `PIPE_LLM_BASE_URL` / `PIPE_LLM_API_KEY` / `PIPE_LLM_MODEL`，或在 `data/state/config.json` 写 `llm` 段；没配时直接报错退出，不写空建议。建议只写 `system_suggest_*`，人工字段一律不动。

没有 key 也能落库：自己逐篇判定写成 TSV（note_id / 分类 / 置信度），用 `tools/classify_apply_self.py` 灌入 `system_suggest_*`，来源标记为 `self`。抽检工具 `tools/classify_audit.py` 按固定 seed 抽 30 篇，判 `adopt` / `rename` / `unusable`，可用率阈值 60%。

## 🔧 常用命令

```bash
python3 -m service doctor    # 环境自检：写权限、OCR、LLM、端口、队列、已采数量
python3 -m service stats     # 队列统计
python3 -m service dead      # 列出失效条目（笔记被删 / 私密）
python3 -m service revive    # 重新排队失效条目
python3 -m service refetch   # 重排「已完成但媒体没落全」的条目
python3 -m service reparse   # 改了解析规则后用存档 HTML 就地回填，不重新请求站点
python3 -m service probe URL # 匿名抓一条笔记，诊断卡在哪一步（不写数据）
```

批量跑队列 / 补 OCR 的脚本：`tools/run_batch.py --help`、`tools/backfill_ocr.py --help`。

## 🩺 出问题怎么查

先跑 `python3 -m service doctor`，再按现象对号。

**先探一条。** 某条采不到正文时，别急着怀疑整条链路。`probe` 按固定顺序给结论：

```bash
python3 -m service probe 'https://www.xiaohongshu.com/explore/xxxxxxxx?xsec_token=xxxx'
```

| 结论 | 含义 | 下一步 |
| --- | --- | --- |
| `ok` | 匿名也拿到了正文 / 图片 / 互动数 | 问题在队列或节奏 |
| `unavailable` | 删除 / 私密 / token 过期 | 换新鲜链接，不是环境问题 |
| `login_required` | 匿名打不开——**正常结果**，正文本就由带登录态的浏览器取 | 不用处理，除非全部如此 |
| `no_state` / `parse_failed` | 没拿到内嵌状态 / 字段对不上 | 加 `--dump page.html`，改 `detail.parse_detail`，不用重抓 |

链接必须是打开某篇笔记后的地址栏 URL（带 `xsec_token`）；APP 分享短链 `xhslink.com` 要先打开再复制。

**三种缺口，三种处置：**

| 现象 | 队列状态 | 处置 |
| --- | --- | --- |
| 请求失败（网络 / 5xx） | `failed` | 自动重试；连续失败记 dead，`revive` 复活 |
| 笔记不可浏览（token 过期 / 已删） | `dead`，meta 为 `invalid` | 不自动重试；下次采集拿到新 token 时自动复活 |
| 请求成功但媒体没落全 | `done`，meta 为 `partial` | `refetch` 重排，再跑一轮 |

完成判据全项目只有一个：`store.is_done()`（正文齐 + `image_count == 媒体数`），报表与磁盘不会各说各话。

**图片整段 403** 是 CDN 侧分钟级瞬时封锁，与防盗链、请求头无关；裸连接遇 403 会直接切到浏览器上下文取图（TLS 指纹 / cookie / Referer 都是浏览器的），通道写进 `pipeline_version` 的 `media=direct|browser|mixed`。两通道都失败仍落 `partial`，用 `refetch` 补。

**「笔记暂时无法浏览」（`error_code=300031`）是单条失效，不是风控**——落地页 `/404?...verifyMsg=`。判据只看**路径**（`/verify`、`/captcha`），不看整条 URL；早期按 URL 匹配时，一条过期 token 就能让整轮停机。

**风控**：连续跑几十分钟可能被转去验证页。三层防线——读不到正文就降速、连续 3 篇失败停机、识别验证页立刻放回队列且不消耗重试次数。恢复顺序是先冷却半小时，再用默认保守节奏 `python3 -m service serve` 接着跑；队列里的作业还在，不用重新采集。限速只降低概率，不能消除。

```bash
python3 -m unittest discover -s tests -t .   # 195 项，全离线，不需要登录
```

## 🚫 它不做什么

没有爬虫矩阵、没有定时任务、没有签名逆向——你跑一次，它停一次。

- **不爬虫**：没有后台轮询、并发抓取。执行一次 `capture` 才动，滑到底就停。
- **不复现签名**：不逆向 `x-s` / `x-t`，不调私有接口，不碰验证码。
- **不把登录态交给服务代码**：cookie / `a1` / `web_session` 只在本机 Chrome profile 里，服务代码不读、不导出、不写日志。
- **不替你做分类**：系统只给建议和置信度，分类权、迁移权、落库权都在人手上。
- **一期不做**：视频 ASR、管理界面、汇总入库到知识库（见版本路线）。

## 🔒 数据边界

仓库里只有代码与方法。以下内容由 `.gitignore` + pre-commit 钩子双层拦截，不会提交：

```text
data/            采集产物（正文、图片、OCR、meta、评论）与浏览器 profile
internal/        立项、PRD、流程规范、设计说明
*.log  logs/     日志
.env  .env.*     环境与密钥
cookie / a1 / web_session 相关文件
```

钩子要手动装一次（git 设计上钩子不随仓库分发）：

```bash
pip install pre-commit
pre-commit install
```

装了之后 `git add -f data/raw/xxx/meta.json` 也会被提交闸门拒绝。`data/` 下的 `meta.json` 含人工分类与迁移记录、`comments.md` 含他人 UGC——截图、贴代码、提 issue 时请自查，别带出去。

## 💡 设计取舍

采集端只做「捡 ID 和 token」一件事，不解析正文：前端改版最多影响一条挖掘规则，不会让整条流水线停摆。列表读页面**自己发出的**接口响应（不自己发请求、不造签名、不依赖 DOM 类名）；正文由同一个浏览器导航后从运行时 `__INITIAL_STATE__` 取。匿名 GET 与 Playwright 的 `context.request` 都拿不到正文（TLS 指纹不同、返回空壳），这是实测结论。

节奏限的是**速率**不是间隔：速率 = 1/(延时 + 处理时间)，处理变快时固定间隔会被吞掉。两条通道分开限速：

| 通道 | 默认 | 环境变量 |
| --- | --- | --- |
| 详情页导航 | 6 篇/分钟 | `XHS_NOTES_PER_MIN` |
| 图片直链 | 25 张/分钟 | `XHS_IMAGES_PER_MIN` |
| 长停顿 | 每 18 篇歇 20–60s | `XHS_PAUSE_EVERY` / `XHS_PAUSE_MIN` / `XHS_PAUSE_MAX` |
| 单次会话 | 25 分钟 | `XHS_SESSION_MINUTES`（0 = 不限） |

消费顺序按入队时掷的随机键（`shuffle_key`），不按时间：入库顺序等于点赞时间线逆序，逐条访问等于把自己的点赞史念一遍，这是与速率无关的形态特征。随机键定一次，顺序打散但每条必然推进。

## 📚 参考实现

| 项目 | 借了什么 |
| --- | --- |
| [DajiaoFish/Social-favboard](https://github.com/DajiaoFish/Social-favboard) | 只读页面自身响应、`note_id + xsec_token` 通用挖掘、垃圾过滤、配对 token、积压重发 |
| [bonchiang96/xiaohongshu-importer](https://github.com/bonchiang96/xiaohongshu-importer) | `__INITIAL_STATE__` → `noteDetailMap[id].note` 的解析路径；图片直链可匿名下载 |
| [JoeanAmier/XHS-Downloader](https://github.com/JoeanAmier/XHS-Downloader) | 详情页解析路线的交叉验证；请求间隔与重试策略 |
| [chubbyguan/chubbyskills](https://github.com/chubbyguan/chubbyskills) | 二期：多平台内容入知识库的组织方式 |

前两个项目是 MIT，本项目借鉴技术路径并重写实现；XHS-Downloader 是 GPL-3.0，**只做行为层面的交叉验证，未复制代码**——把 GPL 代码并进 MIT 项目会让整个仓库连带受 GPL 约束。另有一些项目走复现 `x-s` 签名路线，本项目不采用：要跟着前端 JS 一起改，维护成本远高于收益，也越过合规红线。

## 🗺️ 版本路线

| 版本 | 内容 | 状态 |
| --- | --- | --- |
| v1.0.0 | 采集 → 解析 → 媒体下载 → OCR → 分类建议 → 人工闸门。真实账号 806 条全量归档 | 已发布（2026-11-29） |
| v1.1.0 | OCR 质量测量、分类抽检与补跑、图片浏览器通道、`processing` 回收、CI | 已发布（2026-11-29） |
| v2.0.0 | 汇总入库（多目标映射 + 每目录索引 + 增量冲突），可选视频 ASR | [未开始](https://github.com/WhyKathy/xhs-likes-pipeline/milestone/3) |

想加东西先开 Issue 说清场景与理由，讨论后再动手，不要直接提实现好的 PR。

## 文档导航

| 想知道 | 看 |
| --- | --- |
| 怎么参与：环境、测试、提交前检查 | [CONTRIBUTING.md](./CONTRIBUTING.md) |
| 这个版本改了什么、升上去注意什么 | [CHANGELOG.md](./CHANGELOG.md) |
| 下一步做什么 | [Issues](https://github.com/WhyKathy/xhs-likes-pipeline/issues) 与[里程碑](https://github.com/WhyKathy/xhs-likes-pipeline/milestones) |
| 看得见的介绍页 | [项目主页](https://whykathy.github.io/xhs-likes-pipeline/) |

## 风险声明

平台前端与接口会不定期变更，响应结构与页面结构属于预期维护项。本项目依靠你自己浏览器里已有的登录态工作，不逆向私有接口，尽可能降低账号风险，但**无法完全规避平台风控**。使用即表示你理解并自行承担该风险；请勿用于批量采集、商业抓取或任何违反平台条款的用途。

## License

MIT
