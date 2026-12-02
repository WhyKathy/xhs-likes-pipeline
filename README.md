# xhs-likes-pipeline

把自己在小红书点过赞的笔记存到电脑上。在终端可以离线搜标题、正文和已经识别的图片文字。

## 下载即用

需要 Git 和 Python 3.10+。Python 的 SQLite 要支持 FTS5 和 trigram 分词。Windows 在 PowerShell 里用 `py -3` 代替 `python3`。

```bash
git clone https://github.com/WhyKathy/xhs-likes-pipeline.git
cd xhs-likes-pipeline
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

空库导入两条样例后，搜「沿河走」会找到《周末散步路线》。这两步都可以离线跑。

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

## 采集自己的「赞过」

> 我用在线采集时收到过小红书的「账号异常提醒」。小红书提示，多次违规可能影响账号权益和流量。收到提醒、碰到验证码或访问受限时，请停止采集。已经存好的笔记还能离线搜。

![收到的小红书账号异常提醒截图](docs/assets/account-warning.png)

在平台允许的情况下，需要用自己的小红书账号在本机 Chrome 登录。先在项目目录启动服务。

```bash
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

让服务留在第一个终端。同一目录再开一个终端，启动采集。

```bash
python3 -m service capture
```

Chrome 采集窗口关掉后，服务会逐条取正文。用 `python3 -m service stats` 看队列。等 `queued` 和 `processing` 都变成 0，检查 `failed` 和 `dead`，最后跑 `python3 -m service db import`，就能搜刚存下来的笔记。

## 文件放在哪

原文和已有图片放在 `data/raw/`，搜索索引是 `data/state/library.sqlite`。索引可以用原始档案重建。换电脑时备份整个 `data/`，然后把 `PIPE_DATA_DIR` 指向备份目录。`data/` 还可能存着 Chrome 登录状态和模型凭据，留在自己电脑上。

## 写进 Obsidian

已有 Obsidian 库和复核过分类的笔记，可以先跑一次预演。

```bash
python3 -m service run --dry-run --all --vault "/你的/Obsidian库"
```

配置模型后，去掉 `--dry-run` 就会按主题写稿。参与汇总的正文和 OCR 文字会发给你配置的模型服务。已经写过的手写段会保留。

`python3 -m service --help` · [OCR 依赖](requirements-ocr.txt) · [开发说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可](LICENSE)
