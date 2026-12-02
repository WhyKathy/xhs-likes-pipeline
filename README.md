# xhs-likes-pipeline

把小红书「赞过」里的笔记存到电脑上。断网时也能在终端搜标题、正文和已经识别的图片文字。

## 下载即用

> 我用这个工具采集时收到过小红书的「账号异常提醒」。提醒里说，多次违规可能影响账号权益和流量。只在平台允许时采集。看到提醒、验证码或访问受限的提示，先停止采集。

![收到的小红书账号异常提醒截图](docs/assets/account-warning.png)

先装好 Git、Chrome 和 Python 3.10+。Python 的 SQLite 要能用 FTS5 的 trigram 分词。Windows 用 PowerShell，把命令里的 `python3` 换成 `py -3`。

### 1. 克隆仓库，启动服务

```bash
git clone https://github.com/WhyKathy/xhs-likes-pipeline.git
cd xhs-likes-pipeline
python3 -m pip install -r requirements.txt
python3 -m service serve --no-llm
```

这个终端先别关，服务还要继续取正文。

### 2. 采集自己的「赞过」

另开一个终端，进刚才的 `xhs-likes-pipeline` 目录。

```bash
python3 -m service capture
```

命令会打开 Chrome。要是看到登录页，用自己的小红书账号登录。接下来 Chrome 会进入「赞过」，找到的笔记会排进队列。

### 3. 等队列处理完，再入库

等采集窗口关了，服务才开始取正文。用 `stats` 看还有多少篇在等。

```bash
python3 -m service stats
```

先看 `queued` 和 `processing`。两项都是 0 时，就可以导入 SQLite。`failed` 和 `dead` 统计的是处理失败的笔记。

```bash
python3 -m service db import
```

## 搜索入库的笔记

第一行填你要搜的词，终端会列出标题和笔记 ID。想看全文，把第二行的 `NOTE_ID` 换成结果里的 ID。

```bash
python3 -m service db search "正文里的词"
python3 -m service db show NOTE_ID --full
```

有了新点赞，再采集一次。等队列跑完，重新入库。

## 离线试用

想先试试搜索，克隆仓库后跑这两条。第一条会导入两篇样例，全程不用登录。

```bash
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

![终端实跑样例：导入两条笔记，搜「沿河走」命中周末散步路线](docs/assets/terminal-demo.png)

## 导入自己的笔记

把手头的笔记存成 `notes.jsonl`。一行一篇，填完整链接、标题和正文。

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000003","title":"旧书店","text":"二楼靠窗的位置有一排二手旅行书。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "旅行书"
```

重复导入同一篇时，原来的记录会保留。以前存过的 `note_*` 目录直接放进 `data/raw/`，再跑 `python3 -m service db import`。

## 文件放在哪

找原文和图片就看 `data/raw/`。搜索用的是 `data/state/library.sqlite`，索引可以从原始档案重建。

换电脑时把整个 `data/` 一起带走，再把 `PIPE_DATA_DIR` 指向它。里面也可能有 Chrome 登录状态和模型凭据，别把这个目录上传。

## 写进 Obsidian

笔记确认过分类后，可以先在已有的 Obsidian 库上跑一次预演，看看会分成哪些主题。

```bash
python3 -m service run --dry-run --all --vault "/你的/Obsidian库"
```

要正式写稿，先配好模型，再去掉 `--dry-run`。参与汇总的正文和 OCR 文字会发到你选的模型服务。以前手写的段落会保留。

`python3 -m service --help` · [OCR 依赖](requirements-ocr.txt) · [开发说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可](LICENSE)
