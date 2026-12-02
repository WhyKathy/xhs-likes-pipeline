# xhs-likes-pipeline

把小红书「赞过」里的笔记存到电脑上。断网时也能在终端搜标题、正文和已经识别的图片文字。

采集和入库是两步。采集把能取到的内容写成本地文件，入库再把这些文件整理进 SQLite。以后搜笔记，查的是你电脑上这份档案。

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

这个终端先别关。第二个终端负责找「赞过」里的笔记，这边的服务接到队列后才会取正文。上面的 `--no-llm` 会关掉模型分类，照样可以导入和搜索。

### 2. 采集自己的「赞过」

另开一个终端，进刚才的 `xhs-likes-pipeline` 目录。

```bash
python3 -m service capture
```

命令会打开 Chrome。要是看到登录页，用自己的小红书账号登录。接下来 Chrome 会进入「赞过」，找到的笔记会排进队列。

登录状态存在 `data/browser-profile/`，下次用同一份数据目录时可以接着用。采集结束会显示「新入队或重排」和「已受理」各有多少条，这两个数说的是列表处理了多少条。正文有没有存好，还要看下一步的队列。

### 3. 等队列处理完，再入库

等采集窗口关了，服务才开始取正文。用 `stats` 看还有多少篇在等。

```bash
python3 -m service stats
```

`queued` 是还在等的笔记，`processing` 是正在处理的，`done` 是已处理完成的任务。`queued` 和 `processing` 都归零后，再导入 SQLite。

有 `failed` 或 `dead` 时，先看第一个终端的报错。`python3 -m service dead` 可以列出失效条目的原因。能用的档案可以先入库。

```bash
python3 -m service db import
```

导入时会显示扫描、导入、未变跳过和排除的条数。新档案会入库，改过的档案会更新。原样再跑一次，结果会计入「未变跳过」。

## 搜索入库的笔记

第一行填你要搜的词，终端会列出标题和笔记 ID。想看全文，把第二行的 `NOTE_ID` 换成结果里的 ID。

```bash
python3 -m service db search "正文里的词"
python3 -m service db show NOTE_ID --full
```

只记得正文里的一小段，就拿那几个字搜。结果默认最多 20 条，想多看一些，把 `--limit 50` 加在搜索命令末尾。

以后点了新赞，再采集一次。已经存好的笔记会跳过。等队列处理完，再跑 `db import`，新存下来的内容就能搜到了。入库之后可以关掉服务，搜索直接读本机数据库。

## 离线试用

想先试试搜索，克隆仓库后跑这两条。第一条会导入两篇样例，全程不用登录。

```bash
python3 -m service db add templates/sample-notes.jsonl
python3 -m service db search "沿河走"
```

![终端实跑样例：导入两条笔记，搜「沿河走」命中周末散步路线](docs/assets/terminal-demo.png)

「沿河走」出现在《周末散步路线》的正文里，所以会搜到这篇。想把样例单独放一份，可以先把 `PIPE_DATA_DIR` 指向一个空目录。

## 导入自己的笔记

把手头的笔记存成 UTF-8 编码的 `notes.jsonl`。一行一篇，填完整链接、标题和正文。

```jsonl
{"url":"https://www.xiaohongshu.com/explore/000000000000000000000003","title":"旧书店","text":"二楼靠窗的位置有一排二手旅行书。"}
```

```bash
python3 -m service db add notes.jsonl
python3 -m service db search "旅行书"
```

这一步会用你填的标题和正文写一份本地档案，同时更新 SQLite。链接用来识别是哪篇笔记。重复导入同一篇时，原来的记录会保留。以前存过的 `note_*` 目录直接放进 `data/raw/`，再跑 `python3 -m service db import`。

## 文件放在哪

每篇档案在 `data/raw/` 下有一个 `note_*` 目录。成功取到的正文在 `raw_text.md`，来源和采集状态记在 `meta.json`。有保存下来的图片或识别结果，也在这篇笔记的目录里。

`data/state/queue.sqlite` 记采集任务进度。`data/state/library.sqlite` 给搜索用，索引可以从原始档案重建。

换电脑时把整个 `data/` 一起带走，再把 `PIPE_DATA_DIR` 指向它。里面也可能有 Chrome 登录状态和模型凭据，别把这个目录上传。

## 写进 Obsidian

笔记确认过分类后，可以先在已有的 Obsidian 库上跑一次预演，看看会分成哪些主题。

```bash
python3 -m service run --dry-run --all --vault "/你的/Obsidian库"
```

预演会生成分包计划和素材包，可以在 `data/derived/` 里查看。要正式写稿，先配好模型，再去掉 `--dry-run`。参与汇总的正文和 OCR 文字会发到你选的模型服务。以前手写的段落会保留。

`python3 -m service --help` · [OCR 依赖](requirements-ocr.txt) · [开发说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可](LICENSE)
