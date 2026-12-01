# 参与开发

离线功能使用 Python 3.10+ 和支持 FTS5 的 SQLite。要运行浏览器相关测试，先安装 Playwright 依赖。跑测试不需要 Chrome 或小红书账号。

```bash
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -t .
```

本地 API 测试使用回环地址。浏览器、平台和模型调用使用替身或 fixture，测试入口会拦截外部网络请求和打开外部浏览器的操作。OCR 无后端时会降级。CI 在 macOS 和 Ubuntu 上运行。

## 模块

| 路径 | 职责 |
| --- | --- |
| `service/cli.py` | 解析命令并调用对应模块 |
| `service/capture.py`、`browser.py` | 发现点赞条目和投递队列；管理 Chrome 会话和加载详情 |
| `service/httpapi.py`、`queue.py`、`worker.py` | 本地接口、SQLite 队列和单条处理 |
| `service/detail.py`、`downloader.py`、`ocr.py` | 解析详情、下载媒体和识别文字 |
| `service/manual.py`、`store.py`、`library.py` | 离线录入、原始档案和 SQLite 检索库 |
| `service/selection.py`、`compose.py`、`summary.py` | 选择分类、生成草稿和写入 Obsidian |
| `tools/` | 复核、补录和分包所用的命令行脚本 |

定位问题时优先使用脱敏的 HTML、JSON 或 SQLite 样本。请勿提交 `data/`、浏览器会话、授权文件、日志或真实笔记截图。可用 `python3 -m pip install pre-commit` 和 `pre-commit install` 安装仓库检查。

提交 PR 时注明影响的命令、验证结果，以及对现有档案或 SQLite 库的影响。可见行为的变化写入 [CHANGELOG.md](CHANGELOG.md)。

## 发布

发版前运行全量离线测试并执行 [README](README.md) 的离线示例。发布说明列出新增功能、升级步骤和已知限制。在线采集的账号风险见 README。
