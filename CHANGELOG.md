# 变更记录

按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 分组，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。
只记**用户能感知的变化**与**必须知道的限制**，不逐条罗列 commit。

## [Unreleased]

### 新增

- **第二种 LLM 接入方式：ChatGPT 会员登录，且为默认**。不想申请 API key 的人直接 `python3 -m service llm login` 用 ChatGPT 账号授权会员额度，写稿与分类走官方 Sign in with ChatGPT 的 Responses API。原有的 API key 方式仍可用，显式设 `PIPE_LLM_MODE=api`。凭据只存本机 `data/state/chatgpt_auth.json`（权限 0600），不进仓库、不进日志。
- 一键流水线按六步在终端显示进度、耗时与结果，子进程输出统一缩进；管道/重定向下自动退回纯文本，不靠颜色单独表达状态。
- **ChatGPT 授权改为官方要求的本地回调流程**：`llm login` 默认先在前台启动 `127.0.0.1` 随机端口监听，再打开浏览器，授权完成后直接保存 issued client_id 与 token；不再出现浏览器跳回「无法访问」。只占一个前台命令，不开后台任务。显式 `--no-wait` 时才生成地址并手动 `llm login --callback-url '<地址>'` 补完；新旧 state 分文件保存，不会互相覆盖。token 交换不再误用 `dynamic_agent_client`。

### 修复

- 汇总状态记录的 `md_path` 现在会随知识库根目录变化而更新；换 `--vault` 后即使正文一字未改、判为 `unchanged`，状态也会落到新路径，不再指向旧文件。

## [1.1.0] - 2026-11-29

范围见[里程碑](https://github.com/WhyKathy/xhs-likes-pipeline/milestone/2)。
AC-8 已测量：30 篇判定，可用率 80%。AC-7 已测量：20 张均值 3.16%，单张最大值 12.5%，见「已知限制」。

### 变更

- **内部文档移出仓库**：立项说明、PRD、流程规范、方法论不再随仓库分发，改为本地 `internal/` 目录并加入 `.gitignore`。它们是维护者自己的判断依据，不是使用者需要的东西；放在公开仓库里只会让人分不清哪些文件该读。README 与 CONTRIBUTING 已覆盖使用与协作所需的全部信息，不再指向仓库内不存在的文件。
- **提交前闸门改用 `pre-commit`**：原来靠 `git config core.hooksPath .githooks` 手动指目录，现在走标准做法 `pip install pre-commit && pre-commit install`，钩子定义在 `.pre-commit-config.yaml`，两个脚本在 `tools/`。
- 闸门补两类拦截：`internal/`（内部文档）与 `browser-profile/`（登录态，原来只靠 `data/` 间接覆盖）。凭证扫描改为独立脚本，识别 `a1=`、`web_session=`、`xsec_token=` 的真实值形态，模板占位符不会误报。
- **`requirements.txt` 不再是空的**：Playwright 从「代码里偷偷 import」变成显式声明的必需依赖。README 原来把「零第三方依赖」和「装油猴脚本」写成安装步骤，实际主路径早就需要浏览器驱动，照文档走会撞 `ModuleNotFoundError`。
- **图片 403 降级到浏览器通道**：裸连接遇到 403 时在已登录页面内取图（TLS 指纹、cookie、Referer 都是浏览器的），不再在分钟级封锁窗口里秒级重试。实际通道写进 `meta.json` 的 `pipeline_version`（`media=direct|browser|mixed`），便于归因。两条通道仍受同一速率上限约束。
- **`processing` 残留自动回收**：认领时记 `claimed_at`，新进程启动把超时作业（默认 15 分钟）放回队列，attempts 不增；老库自动加列，`kill -9` 后不必手工 `requeue`。
- **会话到点给出续跑信息**：输出本轮完成数、队列剩余数、冷却建议和可复制命令，不再只报「到点了」。
- **节奏判据能判红**：`pacing` 补 12 项单测，AC-18 从看运行日志变成能自动判定。判红暴露并修掉两处实现缺陷：jitter 向前抖会突破 60s 窗口上限、会话截止在睡眠前检查导致越线仍放行。
- **离线测试进 CI**：GitHub Actions 在 ubuntu + macOS 的 Python 3.12 上跑全量；macOS 装 `ocrmac`，ubuntu 不装以验证降级。测试数从 135 增至 195。
- **批量脚本随仓库分发**：`run_batch.py` / `backfill_ocr.py` 从被 gitignore 的 `data/` 移入 `tools/`，带 `--help` 与参数说明；新 clone 直接可用。
- **tempfile 残留根因修复**：测试临时目录显式钉在 `.test-tmp`，`Config` 与 `tests` 职责边界写清，删除 `.gitignore` 的 `/????????` 兜底。
- **分类建议可以补跑了**：`tools/classify_run.py` 给已落盘素材批量补 LLM 分类建议，只写 `system_suggest_*`、不碰人工复核字段；没配 key 时报错退出，不写空建议。抽检工具加 `--include-pending`，建议在人工复核前也能先测准确率。
- **标注集改为本地私有**：OCR 标注图与校对文本放 `data/audit/ocr/`，仓库只留测量方法与规范。参考文本必须与 OCR 独立产生，避免自证。
- **分类建议可不依赖 key 落库**：`tools/classify_apply_self.py` 把本地逐篇判定的 TSV 写入 `system_suggest_*`，不请求任何接口；来源标记为 `self`，与模型生成可区分。806 条素材已全部补分类（792 条有分类、14 条留空），抽检 30 篇可用率 80%，AC-8 通过。判定记录放 `data/audit/`，不随仓库分发。

### 移除

- **油猴脚本通道**（`userscript/xhs-likes.user.js` 与 `tests/userscript.test.mjs`，共 1480 行、30 项测试）：`capture` 命令用 Playwright 驱动本机 Chrome，做的是同一件事——扫码一次、自动进赞过页、自动下滑、读页面自己发出的响应挖 `(note_id, xsec_token)`，且不必装扩展、不必手动开页。两套采集器意味着两份文档、两套测试、两种故障模式，只留一条。
- **升级注意**：之前只装油猴、没装 Playwright 的用户，升级后需 `pip install -r requirements.txt` 才能采集（不需要 `playwright install`，代码调用本机已装的 Chrome）。`data/raw/` 下已采素材不受影响；脚本侧的 `processed` / `pending` 缓存可直接丢弃——服务端以 `raw/note_{id}/` 与队列为准。

### 已知限制

- AC-7：20 张 normal 标注集 CER 均值 3.16%（达标），单张最大值 12.5%（超限）。核对原图确认是 OCR 真错，不是标注失真，未改标注也未放宽阈值，#2 保持 open。

## [1.0.0] - 2026-11-29

一期交付。真实账号实测：**806 条全量归档，全部 `ok`，0 条缺媒体，2983 个媒体文件，OCR 416 篇**。

### 新增

- **列表采集**：MAIN world 注入旁听页面自身发出的 `fetch`/`XHR`，按「响应里同时含 `note_id` 与 `xsec_token`」通用挖掘，不硬编码端点；垃圾占位卡片（已删除/私密）过滤；未送达项积压重发。
- **详情解析**：Playwright 真浏览器取 HTML → 解析 `__INITIAL_STATE__` → 归一字段。原始 HTML 以 gzip 存档，改解析规则可离线重放，不必重新请求站点（AC-17）。
- **媒体下载**：图片与视频封面直链下载，单张失败不拖垮整篇；随机间隔 + 退避重试。
- **OCR**：macOS Vision（`ocrmac`）优先、PaddleOCR 兜底；后端不可用时降级为 `ocr=none`，不把素材标成 `partial`。
- **分类建议**：可选 LLM（OpenAI 兼容接口），输出大类 + 置信度；落不落库、落到哪由人决定。
- **队列**：SQLite 持久化，`BEGIN IMMEDIATE` 原子认领，进程重启不丢；消费顺序打散。
- **命令**：`serve` / `capture` / `probe` / `doctor` / `stats` / `dead` / `revive` / `refetch` / `reparse`。
- **数据边界**：`pre-commit` 闸门拦 `data/`、`meta.json`、cookie、`*.log`，`git add -f` 也绕不过。

### 修复

- 774 条解析失败，报「`__INITIAL_STATE__` 内没有 note 数据」：state 里含 `new Map([])` 这类非 JSON 字面量，整段解析失败。解析前做容错替换。
- 详情取数三处断点：`context.request` 的 TLS 指纹非 Chrome（`ECONNRESET`）；固定等 1.2s 只拿到 37KB 空壳；`page.content()` 读的是 SSR 原始 state 而非运行时对象。
- 53 条 / 197 张图静默丢失：`image_count` 记的是下载成功数而非总张数，且缺「有图零媒体」判据。
- 403 窗口期采的 27 条视频（0 媒体）被当作完成永久固化：完成判据改为对图文与视频都校验 `image_count == len(media)`，并新增 `refetch` 重排缺口。
- 单条「当前笔记暂时无法浏览」（`error_code=300031`）被误判为风控：落地页 URL 带 `verifyMsg=` 参数，旧判据匹配整条 URL 里的 `verify`，于是一条过期 token 就让整轮停机。改为只看路径，错误页单独抛 `NoteUnavailable`。

### 变更

- **采集节奏**：从「固定间隔」改为「速率上限」——6 篇/分、25 张/分、每 18 篇停 20–60s、单次会话 25 分钟。固定间隔会被处理耗时吞掉，视频密集段吞吐实测翻倍。
- **消费顺序**：从 `created_at` 改为 `shuffle_key`。入库顺序恒等于点赞时间线逆序，逐条访问等于把点赞历史按时间念一遍，属形态特征，与速率无关。
- **完成判据**：全项目统一为 `store.is_done()`，`refetch` 复用同一口径，不另写一套。

### 已知限制

- 视频不做 ASR（D6），只存封面与文案；`video_url` 已落盘，二期接 ASR 不必重抓。
- 无管理界面。复核靠改 `meta.json` 的 `review_status` / `migrate_targets`。
- AC-7（OCR 质量）与 AC-8（分类可用性）**没有正式测量**——前者缺标注集，后者需人工判定 30 篇。
- 无 CI，测试结论目前只来自本机（135 Python；v1.0.0 时另有 30 项脚本测试，已在 Unreleased 移除）。
- 限速只降低风控概率，不能消除。被要求验证时按 README「出问题怎么查」停机冷却，不要硬扛。
