# xhs-likes-pipeline

把小红书「赞过」里的笔记存到电脑上，之后就能像搜文档一样搜索它们。我希望将点赞过的内容持续沉淀进个人知识体系，但这条链路上现有工具无法承接：平台内的点赞列表只能在线翻阅，不能导出，正文和图片文字也无法检索；通用爬虫虽能拉取数据，但拉取之后便止步于此，OCR、打标签、归档搜索都需要另行拼接，而“先预生成标签、再由人工选定大类”这套分类流程也没有现成工具配合。因此我编写了一个同步工具，将笔记采集到本地，为标题、正文和图片文字建立全文索引，断网时也能查询，还可按主题整理进 Obsidian。

<a href="#快速开始"><img src="docs/assets/nav-collect.png" alt="采集入库" width="100" height="28"></a> <a href="#搜索"><img src="docs/assets/nav-search.png" alt="搜索笔记" width="100" height="28"></a> <a href="#离线试用"><img src="docs/assets/nav-offline.png" alt="离线试用" width="100" height="28"></a>

## 使用前必读

> [!WARNING]
> 我在使用本工具采集时曾收到小红书的「账号异常提醒」，提醒指出多次违规可能影响账号权益与流量。请谨慎进行采集；若出现提醒、验证码或访问受限提示，应立即停止采集。

<a href="docs/assets/account-warning.png"><img src="docs/assets/account-warning.png" alt="收到的小红书账号异常提醒截图" width="500"></a>

## 核心能力

- 可一次性拉取全部历史点赞记录；后续新增点赞支持增量同步。
- 对帖子内的图片执行 OCR，并基于识别结果生成一组初始标签。
- 初始标签支持手动修改；最终归入哪个大类由人工确认。
- 每篇笔记独立归档于 `data/raw/note_*/`，正文、元信息与图片文字分开存放。
- 搜索基于 SQLite FTS5，标题、正文与 OCR 文字均可命中，离线可用。
- 支持导入外部 `notes.jsonl`；重复导入同一篇时保留原有记录。
- 可按主题整理进 Obsidian，预演输出分包计划，正式写稿时手写段落会保留。
- 附带样例数据，无需登录即可试用搜索。

## 项目边界

- 只读取本人点赞列表，不提供抓取其他用户主页的能力。
- 初始标签仅作参考，工具不会自动完成大类归类。
- 暂不实现批量摘要或内容汇总。

## 前置条件

- Git
- Chrome
- Python 3.10+，且 Python 内置的 SQLite 需要支持 FTS5 的 trigram 分词

Windows 用户在 PowerShell 中操作，下文命令里的 `python3` 换成 `py -3`。

## 快速开始

<a href="docs/assets/backup-flow.png"><img src="docs/assets/backup-flow.png" alt="流程图：采集列表入队，服务保存档案，导入 SQLite 后在终端搜索" width="640"></a>

### 1. 克隆仓库，启动服务

```bash
git clone https://github.com/WhyKathy/xhs-likes-pipeline.git
cd xhs-likes-pipeline
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

这个终端先不要关。第二个终端负责找「赞过」里的笔记，这边的服务接到队列后才会取正文。上面的 `--no-llm` 会关闭模型分类，导入和搜索不受影响。

### 2. 采集「赞过」

另开一个终端，进刚才的 `xhs-likes-pipeline` 目录。

```bash
python3 -m service capture
```

命令会打开 Chrome。如果出现登录页，用本人的小红书账号扫码登录即可。接下来 Chrome 会进入「赞过」，找到的笔记会排进队列。登录状态存在 `data/browser-profile/`，下次用同一份数据目录时可以复用。

采集结束会显示「新入队或重排」和「已受理」各有多少条，这两个数描述的是列表处理了多少条。正文是否存好，还要看下一步的队列。

### 3. 等队列清空，再入库

采集窗口关闭之后，服务才开始取正文。用 `stats` 查看采集队列。

```bash
python3 -m service stats
```

| 字段 | 含义 |
| --- | --- |
| `queued` | 🟠 仍在等待的笔记 |
| `processing` | 🔵 正在处理的 |
| `done` | 🟢 已完成 |

**`queued` 和 `processing` 都归零后，再执行导入。** 如果有 `failed` 或 `dead`，先查看第一个终端的报错信息。`python3 -m service dead` 会列出失效条目的原因。能用的档案可以先入库：

```bash
python3 -m service db import
```

导入过程会输出扫描、导入、未变跳过和排除的条数。新档案入库，改动过的档案更新，原样重跑则计入“未变跳过”。

## 搜索

🔎 把「正文里的词」换成你要搜的词。

```bash
python3 -m service db search "正文里的词"
```

终端会列出标题和笔记 ID。要看全文，把下面命令里的 `NOTE_ID` 换成结果中的 ID。

```bash
python3 -m service db show NOTE_ID --full
```

结果默认最多 20 条，需要更多时在搜索命令末尾加 `--limit 50`。只记得正文里的一小段，直接用那几个字搜即可。

以后点了新赞，再跑一次 `capture`，已经存好的笔记会跳过。等队列处理完，再执行 `db import`，新内容就能搜到。入库之后可以关掉服务，搜索直接读本机数据库。

## 文件结构

```text
data/
├── raw/
│   └── note_xxxx/
│       ├── raw_text.md    # 正文
│       ├── meta.json      # 来源和采集状态
│       └── ...            # 图片或 OCR 结果
├── state/
│   ├── queue.sqlite       # 采集队列
│   └── library.sqlite     # 搜索索引（可从 raw 重建）
└── derived/               # Obsidian 预演输出
```

> [!NOTE]
> 📦 换电脑时把整个 `data/` 目录带走，将 `PIPE_DATA_DIR` 指向它即可。**这个目录里可能包含 Chrome 登录状态和模型凭据，不要上传到公开仓库。**

## 导入已有笔记

📄 把笔记整理成 UTF-8 编码的 `notes.jsonl`，一行一篇，包含完整链接、标题和正文：

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000003","title":"旧书店","text":"二楼靠窗的位置有一排二手旅行书。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "旅行书"
```

链接用来识别是哪一篇笔记。重复导入同一篇时，原有记录会保留。以前存过的 `note_*` 目录放进 `data/raw/` 后，再跑 `db import` 即可。

## 离线试用

> [!TIP]
> 🧪 想先试试搜索，克隆仓库后跑这两条。第一条会导入两篇样例，全程不用登录。

```bash
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

<a href="docs/assets/terminal-demo.png"><img src="docs/assets/terminal-demo.png" alt="终端实跑样例：导入两条笔记，搜「沿河走」命中周末散步路线" width="600"></a>

「沿河走」出现在《周末散步路线》的正文里，所以会搜到这篇。想把样例单独放一份，可以先把 `PIPE_DATA_DIR` 指向一个空目录。

## 文件放在哪

每篇档案在 `data/raw/` 下有一个 `note_*` 目录。成功取到的正文在 `raw_text.md`，来源和采集状态记在 `meta.json`。有保存下来的图片或识别结果，也在这篇笔记的目录里。

`data/state/queue.sqlite` 记采集任务进度。`data/state/library.sqlite` 给搜索用，索引可以从原始档案重建。

换电脑时把整个 `data/` 一起带走，再把 `PIPE_DATA_DIR` 指向它。里面也可能有 Chrome 登录状态和模型凭据，别把这个目录上传。

## 写进 Obsidian

💎 在已有的 Obsidian 库上先跑一次预演，查看分包计划：

```bash
python3 -m service run --dry-run --all --vault "/你的/Obsidian库"
```

预演输出在 `data/derived/`。正式写稿前需要先配好模型，再去掉 `--dry-run`。参与汇总的正文和 OCR 文字会发送到你选择的模型服务。之前手写的段落会保留。

## 常见问题

| 症状 | 可能原因 | 处理 |
| --- | --- | --- |
| `queued` 长期不降 | `serve` 终端已关闭，或采集窗口未完全关闭 | 确认 `serve` 仍在运行，等采集窗口自行关闭 |
| `dead` 有记录 | 笔记受限 / 已删除 / 取正文失败 | `python3 -m service dead` 查看原因；可用档案先 `db import` |
| 搜不到刚采集的内容 | 未执行 `db import`，或队列尚未归零 | 先 `stats` 确认归零，再 `db import`，然后搜索 |
| Windows 下 `python3` 不可用 | 未替换为 `py -3` | 使用 `py -3 -m service ...` |
| 需要重建搜索索引 | `library.sqlite` 损坏或迁移 | 原始档案在 `data/raw/`，重跑 `db import` |

## 更多

- 命令帮助 `python3 -m service --help`
- [OCR 依赖](requirements-ocr.txt)
- [开发说明](CONTRIBUTING.md)
- [变更记录](CHANGELOG.md)
- [MIT 许可](LICENSE)
