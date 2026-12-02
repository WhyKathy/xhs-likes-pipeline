# xhs-likes-pipeline

把自己在小红书点过赞的笔记存到电脑上。在终端可以离线搜标题、正文和已经识别的图片文字。

## 下载即用

> 我用在线采集时收到过小红书的「账号异常提醒」。小红书提示，多次违规可能影响账号权益和流量。收到提醒、碰到验证码或访问受限时，请停止采集。已经存好的笔记还能离线搜。

![收到的小红书账号异常提醒截图](docs/assets/account-warning.png)

需要 Git、Python 3.10+ 和 Chrome。Python 的 SQLite 要支持 FTS5 和 trigram 分词。Windows 在 PowerShell 里用 `py -3` 代替下面的 `python3`。

### 1. 克隆仓库，启动服务

```bash
git clone https://github.com/WhyKathy/xhs-likes-pipeline.git
cd xhs-likes-pipeline
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

让服务在第一个终端继续运行。

### 2. 采集自己的「赞过」

在同一项目目录另开一个终端。

```bash
python3 -m service capture
```

在平台允许的情况下使用自己的小红书账号。命令会打开本机 Chrome，如果提示登录，就在窗口里完成小红书登录。采集程序会打开「赞过」并把发现的笔记放进队列。

### 3. 等队列处理完，再入库

采集窗口关掉后，服务会逐条取正文。用下面这条命令看队列。

```bash
python3 -m service stats
```

等 `queued` 和 `processing` 都变成 0，检查 `failed` 和 `dead` 里有没有处理失败的笔记。然后把存好的档案导入 SQLite。

```bash
python3 -m service db import
```

## 搜索入库的笔记

把「正文里的词」换成你想找的内容。搜索会列出命中的标题、笔记 ID 和匹配片段。用其中一个笔记 ID 可以看完整正文。

```bash
python3 -m service db search "正文里的词"
python3 -m service db show NOTE_ID --full
```

下次备份新的点赞，重复采集和入库即可。

## 离线试用

克隆仓库后，在项目目录导入两条内置样例。试用和搜索无需登录。

```bash
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

![终端实跑样例：导入两条笔记，搜「沿河走」命中周末散步路线](docs/assets/terminal-demo.png)

## 导入自己的笔记

手上已经有标题和正文的话，存成 `notes.jsonl`。一行一条，链接用完整的笔记地址。

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000003","title":"旧书店","text":"二楼靠窗的位置有一排二手旅行书。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "旅行书"
```

同一篇重复导入会保留原记录。手头已有本工具保存的 `note_*` 目录时，把它们放进 `data/raw/`，再跑 `python3 -m service db import`。

## 文件放在哪

原文和已有图片放在 `data/raw/`，搜索索引是 `data/state/library.sqlite`。索引可以用原始档案重建。换电脑时备份整个 `data/`，然后把 `PIPE_DATA_DIR` 指向备份目录。`data/` 还可能存着 Chrome 登录状态和模型凭据，留在自己电脑上。

## 写进 Obsidian

已有 Obsidian 库和复核过分类的笔记，可以先跑一次预演。

```bash
python3 -m service run --dry-run --all --vault "/你的/Obsidian库"
```

配置模型后，去掉 `--dry-run` 就会按主题写稿。参与汇总的正文和 OCR 文字会发给你配置的模型服务。已经写过的手写段会保留。

`python3 -m service --help` · [OCR 依赖](requirements-ocr.txt) · [开发说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可](LICENSE)
