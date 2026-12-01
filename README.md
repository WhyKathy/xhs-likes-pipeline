# xhs-likes-pipeline

把小红书笔记归档到本地 SQLite，按标题、正文和已有的 OCR 文本搜索。可以导入以前保存的档案，也可以把自己整理的笔记写进库。Obsidian 汇总是可选功能。

> 实际使用中，项目维护者收到过小红书的「账号异常提醒」。平台提示，重复违规可能影响账号权益和流量。收到提醒、看到验证码或访问受限时，请停止自动采集。已有档案可以继续离线使用。

## 下载即用

打开 [GitHub Releases](https://github.com/WhyKathy/xhs-likes-pipeline/releases/latest)，在 **Assets** 里选电脑对应的包，完整解压：

| 系统 | 下载文件后缀 | 启动 |
| --- | --- | --- |
| macOS，M 系列芯片 | `macos-arm64.tar.gz` | 打开解压目录，在终端运行 `./xhs` |
| macOS，Intel | `macos-x64.tar.gz` | 打开解压目录，在终端运行 `./xhs` |
| Windows，64 位 | `windows-x64.zip` | 双击 `xhs.exe` |
| Ubuntu 22.04+，64 位 | `linux-x64.tar.gz` | 打开解压目录，在桌面环境的终端运行 `./xhs` |

打开窗口后点 **试用样例**，搜索「周末散步」看看效果。导入自己整理的笔记时点 **导入 JSONL**。这里的录入和搜索不需要 Python、Chrome 或账号。桌面版保存在当前用户的数据目录，路径会显示在窗口底部。已有归档可在配置了 `PIPE_DATA_DIR` 后点 **索引现有档案**。下载包保留全部命令，可运行 `./xhs --help`，Windows 用 `.\xhs.exe --help`。首次运行时，操作系统可能显示未公证或未签名提示。

## 从源码离线使用

需要 Python 3.10 或更新版本，并且 Python 的 SQLite 支持 FTS5。CI 在 macOS 和 Ubuntu 上运行。离线录入、导入和检索只用 Python 标准库。

```bash
git clone https://github.com/WhyKathy/xhs-likes-pipeline.git
cd xhs-likes-pipeline
```

有原始档案时，把 `note_*` 目录放在 `data/raw/` 下，或把 `PIPE_DATA_DIR` 指向已有数据目录，然后导入。

```bash
python3 -m service db import
python3 -m service db search "面试题"
```

想新加一条笔记时，把自己已经取得并可保存的标题、正文和完整链接写入 UTF-8 JSONL 文件。每行一个 JSON 对象，例如 `notes.jsonl`：

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000001","title":"周末散步","text":"从公园北门出发，沿河走到老街。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "周末散步"
```

`db add` 会写原始档案并更新 SQLite。同一笔记再次导入时保留原记录。它只保存提供的文字，链接的查询参数会移除。小红书短链接需要先在官方客户端打开，再填写完整笔记链接。若从小红书获得数据副本，可以把所需字段整理为上述格式。[小红书个人信息说明](https://fe.xiaohongshu.com/dittossr/vincent/ae18bde7446e4899a08877e1bc47cd33)

## 在线采集

仅在平台允许且账号没有异常提醒时使用。它驱动本机 Chrome 访问自己的「赞过」页，需要已有的小红书登录态或由本人扫码。平台可以识别自动化浏览。下载版直接运行 `./xhs serve --no-llm` 和 `./xhs capture`（Windows 用 `.\xhs.exe`）。源码版按下面的步骤运行。

```bash
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

另开一个终端，在同一项目目录运行：

```bash
python3 -m service capture
python3 -m service stats
```

采集窗口关闭后，服务开始处理详情。等 `queued` 和 `processing` 归零，检查 `failed` 和 `dead`，然后运行 `python3 -m service db import`。详情正在处理时，请等服务释放 Chrome 再开下一轮采集。图片 OCR 可选，安装见 [requirements-ocr.txt](requirements-ocr.txt)。

## 搜索与汇总

| 目的 | 命令 |
| --- | --- |
| 查看单篇内容 | `python3 -m service db show NOTE_ID --full` |
| 查看库内统计 | `python3 -m service db stats` |
| 检查运行环境 | `python3 -m service doctor` |
| 预演分包 | `python3 -m service run --dry-run --all --vault "$HOME/Documents/Obsidian/小红书"` |

一键汇总需要配置模型和已有的 Obsidian 目录。可以通过 `python3 -m service llm status` 查看本地授权状态，或自行配置兼容 API 的 `PIPE_LLM_MODE=api`、`PIPE_LLM_BASE_URL`、`PIPE_LLM_API_KEY` 和 `PIPE_LLM_MODEL`。

```bash
python3 -m service run --all --vault "$HOME/Documents/Obsidian/小红书"
```

`--all` 会勾选所有分类。想保留现有选择时去掉它，并用 `python3 -m service select` 检查清单。已有文档里的手写段会保留。标记损坏或生成正文被手工改过时，工具会报告冲突。写稿失败后可用 `--from 4` 继续。

## 文件保存在哪里

| 路径 | 内容 |
| --- | --- |
| `data/raw/` | 原始文本、元数据和已有媒体 |
| `data/state/library.sqlite` | 可重导的检索库 |
| `data/state/queue.sqlite` | 在线采集队列 |
| `data/browser-profile/` | Chrome 登录状态 |
| `data/derived/` | 选择清单、分包和汇总草稿 |

整个 `data/` 目录应保存在私有位置。换机器时可备份该目录，再用 `PIPE_DATA_DIR` 指向同一个数据位置。启用模型分类或写稿时，会将所需的标题、正文和 OCR 文本发送至你配置的模型服务。

命令参数见 `python3 -m service --help`。开发与测试见 [CONTRIBUTING.md](CONTRIBUTING.md)，升级变化见 [CHANGELOG.md](CHANGELOG.md)。许可为 [MIT](LICENSE)。
