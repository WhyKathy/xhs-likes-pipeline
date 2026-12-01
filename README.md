# xhs-likes-pipeline

小红书网页版的「赞过」不能搜索，图片里的字搜不到，也导不出来。这个项目在本机跑一条流水线，把赞过的笔记抓成正文、原图和 OCR 文本，给每条素材附一个分类建议。最终分类由人填。

**当前版本 v2.2.1。** 真实账号在两轮增量验收中将临时库从 812 条增至 814 条，重跑新增 0 条。离线测试由 Ubuntu 和 macOS 的 CI 覆盖。仓库不含采集数据。原始归档和登录态保存在本机。启用 LLM 功能时，标题、正文和 OCR 文本会发送至配置的模型服务。

它能做什么：

- `capture` 打开本机 Chrome，进赞过页自动下滑，从页面自己发出的响应里取 note_id 和 token
- 服务串行取正文、下图、OCR，把建议写进 `system_suggest_*`
- 素材落在 `data/raw/note_{id}/`，人工复核字段不会被系统覆盖
- `doctor` / `stats` / `probe` / `refetch` 等命令用来查状态、补缺口

## 🚀 快速开始

```bash
python3 -m pip install -r requirements.txt  # Python 3.10+，使用本机已安装的 Chrome
python3 -m service serve --no-llm         # 启动采集应用，仅归档到本地
# 另开一个终端，在同一项目目录运行
python3 -m service capture               # 浏览器按需扫码登录，自动采集赞过列表
python3 -m service stats                 # 等 queued 和 processing 都变为 0
python3 -m service db import             # 导入 data/state/library.sqlite，增量可重复执行
python3 -m service db search "关键词"
```

第一次运行会停在登录页，扫一次码。登录态存在 `data/browser-profile/`，之后复用。采集窗口关闭后，服务才会打开 Chrome 处理队列。待队列跑空后，服务会释放 Chrome，可直接再次运行 `capture`。详情正在处理时，`capture` 会提示稍后重试。中途停止不会丢进度，队列在 `data/state/queue.sqlite`。原始素材在 `data/raw/note_{id}/`。数据目录默认在项目根目录的 `data/`，也可用绝对路径 `PIPE_DATA_DIR` 指定，所有终端应使用同一个目录。

```bash
python3 -m service capture --idle 5          # 连续 5 轮无新条目才算到底（默认 3）
python3 -m service capture --max-rounds 50   # 最多滑 50 轮（默认 400）
python3 -m service capture --keep-open       # 结束后留窗口，便于人工核对
```

`stats` 的输出：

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

地址是 `tab=liked` 才是赞过页。写成 `tab=likes` 会停在「笔记」标签，采到自己发的帖子，且不报错。代码里写死了正确的地址，手动改地址栏时注意。

可选增强，不装也能跑完整链路，只是没有 OCR 文本、分类建议留空：

```bash
pip install -r requirements-ocr.txt     # 图片 OCR：macOS Vision 优先，PaddleOCR 兜底
```

需要自动分类时，去掉 `serve --no-llm` 的 `--no-llm`。LLM 默认走 ChatGPT 会员登录，不需要 key：`python3 -m service llm login`，再用 `llm models` 选一个 slug 设为 `PIPE_LLM_MODEL`。要用自己的 key 见下文「一键流水线」一节。

## 🏷️ 分类

系统建议和人工字段分开存。系统只写 `system_suggest_*`，不改 `human_final_category` 和 `review_status`。

真实素材举例（标题节选，素材本身不进仓库）：

| 标题 | 系统建议 | 置信度 | 复核 |
| --- | --- | --- | --- |
| 大模型面试面经 | 大模型面经 | high | 采纳 |
| 如何快速获得大量铜币和内功，打造材料等 | 逆水寒攻略 | high | 采纳 |
| LLM Agent、RAG 开发方向实习机会！ | 大模型学习 | medium | 改成「求职机会」 |
| 文献汇报是怎么流行起来的风气啊 | 科研方法 | medium | 采纳 |
| 我男朋友的 20 个女朋友……😅 | 妆容教程 | medium | 标题看不出，标签是妆前妆后 / 换头术，采纳 |

抽检 30 篇里有 6 条需要改名。只有复核后填了分类、且 `review_status` 改成 `confirmed` 的素材才会进知识库。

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

`source_status` 记抓取结果，`review_status` 记人工结果，两者独立：

| `source_status` | 含义 | `review_status` | 含义 |
| --- | --- | --- | --- |
| `pending` | 已入队未开始 | `pending` | 人还没看 |
| `ok` | 正文 + 媒体全取到 | `confirmed` | 人已确认分类 |
| `partial` | 正文成功但媒体不全 | `skipped` | 判定无沉淀价值，永久排除 |
| `invalid` | 笔记失效 / token 过期 | | |

`migrate_targets` 是数组，一条素材可以同时沉淀到多个目录。复核目前直接改 `meta.json`，没有管理界面。

### 批量补分类

素材已经落盘、当时没配 LLM 或想重跑时：

```bash
python3 tools/classify_run.py --help       # 给已落盘笔记补 LLM 分类建议
python3 tools/classify_run.py --dry-run    # 先看会处理哪些，不请求
python3 tools/classify_run.py --limit 30   # 先跑 30 篇看效果
python3 tools/classify_run.py              # 全量；已写过建议的默认跳过
```

要配 LLM：默认 `chatgpt` 模式，先 `llm login`、`llm models`，再设 `PIPE_LLM_MODEL`；要用 key 则显式设 `PIPE_LLM_MODE=api` 并配 `PIPE_LLM_BASE_URL` / `PIPE_LLM_API_KEY`，也可写进 `data/state/config.json` 的 `llm` 段。没配时脚本报错退出，不写空建议。建议只写 `system_suggest_*`，人工字段一律不动。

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

### 选类与汇总

源数据进库之后，只有你勾选的大类才会汇总成 md 进 Obsidian：

```bash
python3 -m service db import                                   # 把 data/raw 导入源数据库（可重复执行）
python3 -m service select --list                               # 看有哪些大类、多少条
python3 -m service select                                      # 逐行勾选：y / n / 回车取方括号里大写那个 / q 退出
python3 -m service select --set "AI与大模型,求职与职场"          # 或者一条命令指定，其余置否
python3 -m service summary build --vault ~/Documents/Obsidian/小红书           # 预演，不写盘
python3 -m service summary build --vault ~/Documents/Obsidian/小红书 --apply   # 实际写入
```

勾选结果落在 `data/derived/selection.csv` 的「入库」列，**程序只认「是」**，填「否」和留空都不进库。清单是唯一开关，换一批大类不需要改代码，重跑 `select` 再 `build` 即可。已经汇总过的 md 不会被重复覆盖：正文段整段替换、你写的补充段原样保留，正文被你手改过则判冲突跳过。

### 一条命令跑完

采集完之后，剩下的入库、分类、分包、写稿、组装可以一条命令串起来：

写稿和分类支持两种 LLM 接入方式，默认走第一种：

**1）ChatGPT 会员（默认）**——不用申请 API key，用你已有的 ChatGPT 账号额度（OpenAI 官方 Sign in with ChatGPT）：

```bash
python3 -m service llm login                 # 前台监听本地回调并打开浏览器，授权完自动完成
python3 -m service llm login --no-browser    # 终端里只打印地址、不开浏览器时用
python3 -m service llm models                # 查这个账号可用的模型 slug
export PIPE_LLM_MODEL=上面查到的某个 slug
```

**2）API key**——已有 key 或用中继服务，显式切模式：

```bash
export PIPE_LLM_MODE=api
export PIPE_LLM_BASE_URL=https://你的端点/v1
export PIPE_LLM_API_KEY=你的key
export PIPE_LLM_MODEL=模型名
```

凭据只存本机 `data/state/chatgpt_auth.json`（权限 0600），不进仓库、不进日志。运行 `python3 -m service llm status` 可查本地授权状态。访问令牌将过期时，下一次模型请求会自动续期。会员通道走官方 Responses API，不支持调温度参数，图像生成等能力也用不上——写稿只需要文本，不受影响。

默认登录会先启动本地回调监听再打开浏览器，只占当前这一个前台命令，不开后台任务；授权成功后命令自动结束。

只有显式用 `--no-wait` 时才不监听。那种模式下浏览器跳回会显示「无法访问此网站」，把地址栏完整地址贴回来补完即可，不用重新授权：

```bash
python3 -m service llm login --no-wait
python3 -m service llm login --callback-url 'http://127.0.0.1:端口/auth/callback?code=...&state=...'
```

授权链接和 PKCE 状态按 `state` 分别落盘；必须用发起那条链接时生成的本机状态补完，不能用另一套代码或另一条链接的回调地址。

授权状态保存在本机，只在这一次、这台机器上有效；`code` 用过一次即作废。会员通道走官方 Responses API，不支持调温度参数——写稿只需要文本，不受影响。

配置好后：

```bash
python3 -m service run --all --vault ~/Documents/Obsidian/小红书
```

`--all` 表示全选大类，省掉逐行勾选；想自己选就先跑 `select`，去掉 `--all`。`--dry-run` 会导入 SQLite 并更新本地分包，跳过自动分类和写稿，也不写 Obsidian。`--from 4` 从第 4 步续跑（分类和分包已完成时用），`--rebuild` 整库重建。

两个步骤人必须参与，代码不代劳：首次 Chrome 扫码登录，以及 md 里 `## 我的补充` 段的内容。

没配 LLM 时 `run` 会在写稿前退出，说清楚缺什么；前几步的产物保留，配好后 `run --from 4` 接着跑，不会重复烧 token。写稿按主题出正文，每个 `note_id` 都要在来源索引里出现，漏了重试一次仍不过就保留旧草稿。其他主题会继续写稿。只要有主题写稿失败，命令会列出失败并以非零退出，保留成功草稿，修正后可从 `--from 4` 继续写入知识库。修改原文、OCR 或素材分组会使相关草稿重写。旧版无输入指纹的草稿会在下次正式写稿时更新一次。

类目体系默认用仓库里的 `templates/topic_map.json`，不合用就在 `data/derived/topic_map.json` 写自己的版本覆盖，不用改代码。

## 🩺 出问题怎么查

先跑 `python3 -m service doctor`。某条采不到正文时，用 `probe` 单独抓它：

```bash
python3 -m service probe 'https://www.xiaohongshu.com/explore/xxxxxxxx?xsec_token=xxxx'
```

`probe` 按固定顺序给结论：

| 结论 | 含义 | 下一步 |
| --- | --- | --- |
| `ok` | 匿名也拿到了正文 / 图片 / 互动数 | 问题在队列或节奏 |
| `unavailable` | 删除 / 私密 / token 过期 | 换一条新鲜的链接，不是环境问题 |
| `login_required` | 匿名打不开。这是正常结果，正文本来就由带登录态的浏览器取 | 不用处理，除非所有条目都这样 |
| `no_state` / `parse_failed` | 没拿到内嵌状态 / 字段对不上 | 加 `--dump page.html`，改 `detail.parse_detail`，不用重抓 |

链接从打开某篇笔记后的地址栏复制，带 `xsec_token`。APP 分享短链 `xhslink.com` 不含 note_id，要先打开再复制。

三种缺口，处置不同：

| 现象 | 队列状态 | 处置 |
| --- | --- | --- |
| 请求失败（网络 / 5xx） | `failed` | 自动重试；连续失败记 dead，用 `revive` 复活 |
| 笔记不可浏览（token 过期 / 已删） | `dead`，meta 为 `invalid` | 不自动重试；下次采集拿到新 token 时自动复活 |
| 请求成功但媒体没落全 | `done`，meta 为 `partial` | 用 `refetch` 重排，再跑一轮 |

完成判据全项目只有一个：`store.is_done()`，要求正文齐全且 `image_count == len(media)`。

**图片整段 403** 是 CDN 侧的瞬时封锁，窗口是分钟级的，与防盗链和请求头无关。裸连接遇 403 会切到浏览器上下文取图，TLS 指纹、cookie、Referer 都用浏览器的，实际通道写进 `pipeline_version` 的 `media=direct|browser|mixed`。两通道都失败仍落 `partial`，用 `refetch` 补。

**「笔记暂时无法浏览」（`error_code=300031`）是单条失效**，落地页是 `/404?...verifyMsg=`。判据只看路径（`/verify`、`/captcha`），不看整条 URL。早期按 URL 匹配时，一条过期 token 就能让整轮停机。

**风控**：连续跑几十分钟可能被转去验证页。三层处理：读不到正文就降速 1.5 倍，连续 3 篇失败就停机，识别到验证页立刻把作业放回队列且不消耗重试次数。恢复时先冷却半小时，再跑 `python3 -m service serve` 接着处理队列，不用重新采集。限速只降低概率，不能消除风控。

```bash
python3 -m unittest discover -s tests -t .   # 300+ 项，全离线，不需要登录
```

## 🚫 它不做什么

- **不爬虫**：没有定时任务、后台轮询、并发抓取。执行一次 `capture` 才动，滑到底就停。
- **不复现签名**：不逆向 `x-s` / `x-t`，不调私有接口，不碰验证码。
- **不把登录态交给服务代码**：cookie / `a1` / `web_session` 只在本机 Chrome profile 里，服务代码不读、不导出、不写日志。
- **不替你做分类**：系统只给建议和置信度，分类权、迁移权、落库权都在人手上。
- **不做**：视频 ASR（可选二期）、管理界面。汇总入库已由 `run` 完成，见「一条命令跑完」。

## 🔒 数据边界

仓库里只有代码与方法。以下内容由 `.gitignore` + pre-commit 钩子双层拦截：

```text
data/            采集产物（正文、图片、OCR、meta、评论）、浏览器 profile、ChatGPT OAuth 凭据
internal/        立项、PRD、流程规范、设计说明
*.log  logs/     日志
.env  .env.*     环境与密钥
cookie / a1 / web_session 相关文件
```

钩子要手动装一次，git 钩子不随仓库分发：

```bash
pip install pre-commit
pre-commit install
```

装了之后 `git add -f data/raw/xxx/meta.json` 也会被提交闸门拒绝。`.gitignore` 只是默认不跟踪，`-f` 能绕过，而素材一旦 push 到公开仓库就没法收回。`data/` 下的 `meta.json` 含人工分类与迁移记录，`comments.md` 含他人 UGC，截图、贴代码、提 issue 时请自查。

## 💡 设计取舍

采集端只捡 ID 和 token，不解析正文，这样前端改版最多影响一条挖掘规则。列表只读页面自己的赞过列表响应，不自己发请求、不造签名、不依赖 DOM 类名。正文由同一个浏览器导航后从运行时 `__INITIAL_STATE__` 取。匿名 GET 和 Playwright 的 `context.request` 都拿不到正文，前者返回空壳，后者 TLS 指纹不是 Chrome 的，会被 `ECONNRESET` 重置。

节奏限的是速率，不是间隔。速率 = 1/(延时 + 处理时间)，处理变快时固定间隔会被吞掉。两条通道分开限速：

| 通道 | 默认 | 环境变量 |
| --- | --- | --- |
| 详情页导航 | 6 篇/分钟 | `XHS_NOTES_PER_MIN` |
| 图片直链 | 25 张/分钟 | `XHS_IMAGES_PER_MIN` |
| 长停顿 | 每 18 篇歇 20–60s | `XHS_PAUSE_EVERY` / `XHS_PAUSE_MIN` / `XHS_PAUSE_MAX` |
| 单次会话 | 25 分钟 | `XHS_SESSION_MINUTES`（0 = 不限） |

消费顺序按入队时掷的随机键 `shuffle_key`，不按时间。入库顺序等于点赞时间线逆序，逐条访问等于把自己的点赞史念一遍。随机键定一次，顺序打散但每条都会推进。用 `ORDER BY RANDOM()` 每次重抽，会让某些作业一直排在队头。

## 📚 参考实现

| 项目 | 借了什么 |
| --- | --- |
| [DajiaoFish/Social-favboard](https://github.com/DajiaoFish/Social-favboard) | 只读页面自身响应、`note_id + xsec_token` 通用挖掘、垃圾过滤、配对 token、积压重发 |
| [bonchiang96/xiaohongshu-importer](https://github.com/bonchiang96/xiaohongshu-importer) | `__INITIAL_STATE__` → `noteDetailMap[id].note` 的解析路径；图片直链可匿名下载 |
| [JoeanAmier/XHS-Downloader](https://github.com/JoeanAmier/XHS-Downloader) | 详情页解析路线的交叉验证；请求间隔与重试策略 |
| [chubbyguan/chubbyskills](https://github.com/chubbyguan/chubbyskills) | 二期：多平台内容入知识库的组织方式 |

前两个项目是 MIT，本项目借鉴技术路径并重写实现。XHS-Downloader 是 GPL-3.0，只做了行为层面的交叉验证，未复制代码；把 GPL 代码并进 MIT 项目会让整个仓库连带受 GPL 约束。另有一些项目走复现 `x-s` 签名的路线，本项目不采用：要跟着前端 JS 一起改，维护成本高于收益，也越过合规红线。

## 🗺️ 版本路线

| 版本 | 内容 | 状态 |
| --- | --- | --- |
| v1.0.0 | 采集 → 解析 → 媒体下载 → OCR → 分类建议 → 人工闸门。真实账号 806 条全量归档 | 已发布（2026-11-29） |
| v1.1.0 | OCR 质量测量、分类抽检与补跑、图片浏览器通道、`processing` 回收、CI | 已发布（2026-11-29） |
| v2.0.0 | 汇总入库（多目标映射 + 每目录索引 + 增量冲突），可选视频 ASR | 汇总入库随 v2.2.1 交付，视频 ASR 仍可选 |
| v2.1.0 | 一条命令跑完入库→分类→分包→写稿→组装，类目模板，终端步骤提示 | 随 v2.2.1 交付 |
| v2.2.0 | ChatGPT 会员登录作为第二种 LLM 接入方式（官方 SIWC + Responses） | 随 v2.2.1 交付 |
| v2.2.1 | 默认走 ChatGPT 会员模式，api key 改为显式切换；采集与 worker 串行使用 Chrome 配置；刷新凭据、重导与汇总保护 | 当前版本 |

想加东西先开 Issue 说清场景与理由，讨论后再动手，不要直接提实现好的 PR。

## 文档导航

| 想知道 | 看 |
| --- | --- |
| 怎么参与：环境、测试、提交前检查 | [CONTRIBUTING.md](./CONTRIBUTING.md) |
| 这个版本改了什么、升上去注意什么 | [CHANGELOG.md](./CHANGELOG.md) |
| 下一步做什么 | [Issues](https://github.com/WhyKathy/xhs-likes-pipeline/issues) 与[里程碑](https://github.com/WhyKathy/xhs-likes-pipeline/milestones) |
| 看得见的介绍页 | [项目主页](https://whykathy.github.io/xhs-likes-pipeline/) |

## 风险声明

平台前端与接口会不定期变更，响应结构与页面结构属于预期维护项。本项目依靠你自己浏览器里已有的登录态工作，不逆向私有接口，尽可能降低账号风险，但无法完全规避平台风控。使用即表示你理解并自行承担该风险；请勿用于批量采集、商业抓取或任何违反平台条款的用途。

## License

MIT
