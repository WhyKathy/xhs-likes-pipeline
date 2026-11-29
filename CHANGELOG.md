# 变更记录

按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 分组，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。
只记**用户能感知的变化**与**必须知道的限制**，不逐条罗列 commit。

## [Unreleased]

下一个版本 v1.1.0 的范围见[里程碑](https://github.com/WhyKathy/xhs-likes-pipeline/milestone/2)：
OCR 质量测量（AC-7）、图片走浏览器通道、`processing` 残留自动回收、临时脚本归位、CI。

### 变更

- **内部文档移出仓库**：立项说明、PRD、流程规范、方法论不再随仓库分发，改为本地 `internal/` 目录并加入 `.gitignore`。它们是维护者自己的判断依据，不是使用者需要的东西；放在公开仓库里只会让人分不清哪些文件该读。README 与 CONTRIBUTING 已覆盖使用与协作所需的全部信息，不再指向仓库内不存在的文件。
- **提交前闸门改用 `pre-commit`**：原来靠 `git config core.hooksPath .githooks` 手动指目录，现在走标准做法 `pip install pre-commit && pre-commit install`，钩子定义在 `.pre-commit-config.yaml`，两个脚本在 `tools/`。
- 闸门补两类拦截：`internal/`（内部文档）与 `browser-profile/`（登录态，原来只靠 `data/` 间接覆盖）。凭证扫描改为独立脚本，识别 `a1=`、`web_session=`、`xsec_token=` 的真实值形态，模板占位符不会误报。
- **`requirements.txt` 不再是空的**：Playwright 从「代码里偷偷 import」变成显式声明的必需依赖。README 原来把「零第三方依赖」和「装油猴脚本」写成安装步骤，实际主路径早就需要浏览器驱动，照文档走会撞 `ModuleNotFoundError`。

### 移除

- **油猴脚本通道**（`userscript/xhs-likes.user.js` 与 `tests/userscript.test.mjs`，共 1480 行、30 项测试）：`capture` 命令用 Playwright 驱动本机 Chrome，做的是同一件事——扫码一次、自动进赞过页、自动下滑、读页面自己发出的响应挖 `(note_id, xsec_token)`，且不必装扩展、不必手动开页。两套采集器意味着两份文档、两套测试、两种故障模式，只留一条。
- **升级注意**：之前只装油猴、没装 Playwright 的用户，升级后需 `pip install -r requirements.txt` 才能采集（不需要 `playwright install`，代码调用本机已装的 Chrome）。`data/raw/` 下已采素材不受影响；脚本侧的 `processed` / `pending` 缓存可直接丢弃——服务端以 `raw/note_{id}/` 与队列为准。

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
