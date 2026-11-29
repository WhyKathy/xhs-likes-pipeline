# 参与开发

这是一个人维护的素材归档工具。接受 PR，但请先接受它的三条边界：**不并发**、**不逆向签名**、**不收集个人数据**。违反这三条的功能不会被合并——

| 边界 | 具体不做 | 为什么 |
| --- | --- | --- |
| 不并发 | 不做多线程/多进程抓取、不做批量队列加速 | 请求形态是能不能跑完的前提，不是性能选项；并发会直接触发风控 |
| 不逆向签名 | 不破解 `x-sign` 等私有签名 | 与「用你自己的浏览器会话」是两回事，后者不碰平台算法 |
| 不收集个人数据 | 不上传素材、不做云端同步、不做账号池 | 这个工具的承诺是数据只留在本机 |

争议功能的讨论先开 Issue，不要直接提实现好的 PR。

流程很短：从 `main` 开分支 → 改动 → 本地跑测试 → 提 PR（描述里写清改了什么、验证了什么）→ 合并。`main` 受保护，不能直接推。

## 环境

```bash
# 后端零第三方依赖，Python 3.10+ 即可（开发机 3.13）
python3 -m service doctor        # 自检：写权限 / OCR / LLM / 端口 / 队列

# 可选：OCR（不装也能跑完整链路，只是不生成 ocr_text.md）
pip install ocrmac               # macOS Vision，推荐
pip install -r requirements-ocr.txt   # 或 PaddleOCR 兜底

# 提交前闸门
pip install pre-commit && pre-commit install

# 可选：油猴脚本测试
node -v                          # 需要 18+
```

**不要**在仓库里放 cookie、`data/` 下的任何文件、真实笔记截图。钩子会拦，但它只兜底，不替你想：

## 验证

```bash
python3 -m unittest discover -s tests -t .   # 135 项，约 3 分钟（OCR 真跑）
node tests/userscript.test.mjs               # 30 项，无网络
```

两条都是**离线**的：不登录、不请求真实站点。如果你的改动需要真实站点才能验证，那不是测试，是探针——用 `probe`：

```bash
python3 -m service probe "https://www.xiaohongshu.com/explore/<id>?xsec_token=..."
# 五选一结论：ok / unavailable / login_required / no_state / parse_failed
```

## 结构

| 目录 | 职责 | 改动注意 |
| --- | --- | --- |
| `service/store.py` | 目录契约、`meta.json` 读写、`is_done` | 改 schema 要升 `schema_version` 并写迁移说明 |
| `service/queue.py` | SQLite 队列、原子认领、`shuffle_key` | 改表结构必须同时写老库升级分支 |
| `service/pacing.py` | 速率控制（篇/分、张/分、停顿、会话上限） | 这里的数值是验收项（AC-18），不要为"跑快点"调大 |
| `service/browser.py` | Playwright 取详情、验证页识别 | 改了 `classify_guard` 必须补 `tests/test_browser.py` 的用例 |
| `service/detail.py` | `__INITIAL_STATE__` 解析 | 解析失败时保留 HTML 存档，保证能离线重放（AC-17） |
| `service/worker.py` | 单条编排：取数 → 下载 → OCR → 落盘 | 新增状态要同步 PRD §4.3 状态机 |
| `service/ocr.py` | Vision / Paddle 双后端 | 后端不可用要降级，不能让整篇 `partial` |
| `userscript/` | 列表旁听、token 挖掘 | 只读页面已有响应，不主动发请求 |
| `tests/` | 单元 + 端到端（喂 fixture HTML） | 新增 AC 必须新增对应用例 |

## 提交前

- [ ] `python3 -m unittest discover -s tests -t .` 全绿
- [ ] `node tests/userscript.test.mjs` 全绿
- [ ] `git status` 里没有 `data/`、`.env`、`*.log`
- [ ] 改了行为 → PRD 已更新（含变更记录）；只改实现 → 说明为什么 PRD 不用改
- [ ] PR 描述里有 `closes #N` 和 AC 对照

## 环境坑（真实踩过）

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 全量测试成片报 `unable to open database file` / `os.replace` 失败 | 系统 `/tmp` 不可用，或 `tempfile` 探测回退到项目根 | 设 `TMPDIR=$PWD/data/tmp`；项目根出现 8 字符 4 字节文件就是它干的 |
| `git commit` 报 `Unable to create .git/index.lock: File exists` | 上一次提交被中断留下锁 | 确认没有 git 进程后 `rm -f .git/index.lock` |
| 测试看起来"卡住" | OCR 真跑，单条 5–8s，135 项约 3 分钟 | 命令超时给到 600s，不要用默认 120s |
| 采集时图片 100% 403 | CDN 对单客户端的短时限速（约 12 分钟自愈） | 拿一条 URL 在干净进程试一次；200 就继续跑，别改下载器 |
| `git push` 报 `push declined due to email privacy restrictions` | 提交作者邮箱是账号绑定的私有邮箱，而账号开了「阻止命令行推送暴露邮箱」 | `git config user.email "110465004+WhyKathy@users.noreply.github.com"`；已提交的用 `git filter-branch --env-filter` 只改邮箱（内容、时间、说明都不变） |

## 发布（维护者）

```bash
# 前提：里程碑内 Issue 全部关闭，CHANGELOG 已写，测试全绿
git tag -a v1.1.0 -m "v1.1.0"
git push origin v1.1.0
gh release create v1.1.0 --notes-file <(sed -n '/## \[1.1.0\]/,/## \[/p' CHANGELOG.md)
```

Release 说明必须包含：变更内容（新增/修复/变更/移除）、升级注意（要不要迁移数据、要不要重跑）、风险与已知限制。
