# xhs-likes-pipeline

一开始我只想把自己点过赞的笔记存一份在电脑上。要找一篇旧笔记，标题没记住，正文就记得几个字，再回「赞过」一条条翻，挺费劲。

后来我给这个命令行工具加了搜索。记得一句话就能找回那篇，之前从图片里识别出来的字也能一起搜。原文留在本地文件里，SQLite 负责检索。

> 我用在线采集时收到过小红书的「账号异常提醒」。平台提示，多次违规可能影响账号权益和流量。如果你也收到提醒、碰到验证码或访问受限，就停下来。已经存好的笔记照样能离线搜。

## 下载即用

先拿两条样例试试。电脑上需要 Python 3.10 或更新版本，SQLite 要支持 FTS5。从 [GitHub Releases](https://github.com/WhyKathy/xhs-likes-pipeline/releases/latest) 下载 **Source code (zip)**，解压后进入项目目录，在终端跑下面两条命令。

```bash
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

「沿河走」这几个字在正文里，搜出来的是「周末散步路线」。两条样例会写进项目的 `data/`，整个过程不用登录。

Windows 可以用 `py -3` 代替 `python3`。没装 Python 的话，Releases 的 **Assets** 里也有打包好的命令行程序。解压后用 `./xhs`（Windows 用 `.\xhs.exe`）代替 `python3 -m service`，样例文件就在程序旁边，叫 `sample-notes.jsonl`。系统首次启动时可能提示签名。

## 导入自己的笔记

已经有这工具存过的 `note_*` 目录的话，把它们放在 `data/raw/`，再跑 `python3 -m service db import`。库可以随时重建，笔记原文还在那些目录里。

手头是自己整理的文字，就写个 `notes.jsonl`。每行放一条笔记，填完整的小红书链接、标题和正文。可以照着下面这条写。

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000003","title":"旧书店","text":"二楼靠窗的位置有一排二手旅行书。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "旅行书"
```

同一条链接再导入一次，原记录会保留。短链接请先在小红书打开，再复制完整的笔记链接。

## 采集自己的「赞过」

仅在平台允许且账号没有异常提醒时使用。它会打开本机 Chrome，需要你自己的小红书登录状态。只做采集和搜索的话，可以关掉模型功能。

```bash
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

让第一个终端继续运行。在同一个项目目录另开一个终端。

```bash
python3 -m service capture
python3 -m service stats
```

采集窗口关掉后，服务才开始逐条取正文。等 `queued` 和 `processing` 都归零，检查有没有 `failed` 或 `dead`，然后跑 `python3 -m service db import`。打包版可跳过依赖安装，直接用对应的程序名运行这些命令。[可选 OCR 依赖](requirements-ocr.txt)

## 备份和 Obsidian

换电脑时，把整个 `data/` 带走。笔记原文在 `data/raw/`，索引在 `data/state/library.sqlite`。目录里也有 Chrome 登录状态和可能配置的凭据，自己留一份就好。也可以把 `PIPE_DATA_DIR` 指向你自己的档案目录。打包版可以用 `doctor` 查看实际的数据位置。

手头的笔记已经分好类，想按主题写进现有的 Obsidian 库时，用 `python3 -m service run --all --vault "/你的/Obsidian库"`。加 `--dry-run` 可以先看分包结果。正式跑需要模型配置，会把相关笔记和 OCR 文本发给配置的模型服务。写稿失败后可用 `--from 4` 继续，已有的手写段会保留。

其他命令见 `python3 -m service --help`。[开发说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可](LICENSE)
