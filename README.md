# xhs-likes-pipeline

> 把「赞过」从平台的临时列表，变成自己电脑里可检索、可归类、可沉淀的素材库。

小红书网页版「赞过」是一份只会增长的列表：不能全文检索、图片里的文字搜不到、不能导出、跟本地知识库完全隔离。这个项目在**本地**搭一条流水线，把赞过的笔记抓成原始素材（正文 / 原图 / OCR 文本），给一条 AI 分类建议，剩下的判断权全部留给人。

**状态：设计定稿，实现进行中。** 设计文档见 [prd.md](./prd.md)，面向使用者的说明页见 [项目主页](https://whykathy.github.io/xhs-likes-pipeline/)。

---

## 它不做什么

先把边界说清楚，比说功能重要：

- **不爬虫。** 没有定时任务、没有后台轮询、没有并发抓取。只有你亲手打开「赞过」页时，它才动。
- **不复现签名算法。** 不逆向 `x-s` / `x-t`，不调私有接口，不碰验证码。
- **不持有你的登录态。** cookie、`a1`、`web_session` 一个都不落盘到服务端，本地服务全程不需要登录。
- **不替你做分类。** LLM 只给建议和置信度，最终分类权、迁移权、落库权都在人手上。

## 三条设计原则

| 原则 | 落法 | 为什么 |
| --- | --- | --- |
| 人触发 | 只在「赞过」页运行，随手点赞不等于立刻采集 | 自动化频次是风控的主要触发因素 |
| 串行 | 单批次串行处理，条目间隔 ≥ 3s，单轮上限 50 条 | 请求间隔比请求总量更敏感 |
| 凭证不出浏览器 | 取数发生在页面内，本地服务只下静态图 + 做 OCR/LLM | 服务端一旦有登录态，数据泄露面从「本机」变成「本机 + 一个持有长期凭证的服务」 |

## 数据流

```text
 浏览器（Tampermonkey）              本地服务（Python）                 文件系统
┌──────────────────────────┐   ┌─────────────────────────┐   ┌──────────────────────────┐
│ 1. 注入页面主世界          │   │ 4. 幂等入队（SQLite）    │   │ data/raw/note_{id}/      │
│ 2. 旁听页面自身接口响应    │──▶│ 5. GET 详情页 HTML      │──▶│  ├─ meta.json            │
│ 3. 挖出 note_id + token   │   │ 6. 解析 __INITIAL_STATE__│   │  ├─ raw_text.md          │
└──────────────────────────┘   │ 7. 下图 → OCR → LLM     │   │  ├─ ocr_text.md          │
         ▲                      └─────────────────────────┘   │  ├─ detail.html.gz       │
         │ 脚本自己不发任何请求                                  │  └─ images/01.jpg        │
         └──────────────────────────────────────────────────────┴──────────────────────────┘
                                                               │
                                              人工复核 ─────────┘  填分类 / 目标目录 / 是否加工
                                                               │
                                              二期汇总 ────────▶ Obsidian vault
```

人工复核是流水线上的必经闸门，不是可选步骤：没填分类和目标目录的素材，永远不会进入知识库。

## 取数为什么这样切

三段数据用三种取法，各自选最省事、最不易失效的那条：

| 段 | 在哪 | 怎么拿 | 为什么不用别的方式 |
| --- | --- | --- | --- |
| 赞过列表 | 浏览器 | 注入页面主世界，旁听页面**自己发出的**接口响应，从响应里挖 `note_id` 与 `xsec_token` | 列表需要登录态；旁听不发请求、不造签名、不依赖 DOM 类名 |
| 笔记正文 | 后端 | `GET /explore/{id}?xsec_token=…` → 正则取 `window.__INITIAL_STATE__` | 实测匿名可取，字段比 DOM 全，改版只影响解析器 |
| 图片 / 封面 | 后端 | 直链普通 GET | 无需 Referer、无需凭证 |

两条来自实测的硬事实（不是推断）：

1. **详情页 HTML 里有 `__INITIAL_STATE__`**，`note.noteDetailMap[id].note` 含 `desc` / `imageList` / `type` / `tagList` / `interactInfo`。带 token 时匿名 GET 即可，不需要 cookie。
2. **赞过页卡片的 `<a>` href 里没有 `xsec_token`**（有人实测 41 条全是裸链接），token 只在页面接口响应里，或点开笔记后的地址栏。

第 2 条是设计上的关键分岔：如果按「从卡片链接取 URL」的思路做，拿到的全是裸链接，一条都打不开。

浏览器侧**不解析正文**，只做「捡 ID 和 token」这一件事，所以前端改版最多影响一个正则，不会让整条流水线停摆。


## 一条素材长什么样

`data/raw/note_{id}/meta.json`（节选）：

```json
{
  "schema_version": 3,
  "note_id": "65f0...",
  "source_url": "https://www.xiaohongshu.com/explore/...?xsec_token=...",
  "note_type": "image",
  "source_status": "ok",
  "media": [{"file": "images/01.jpg", "role": "image", "ocr_order": 1, "source_url": "https://..."}],
  "system_suggest_category": "AI Agent 面试",
  "system_suggest_confidence": "medium",
  "human_final_category": "",
  "review_status": "pending",
  "migrate_targets": [],
  "need_further_process": true
}
```

两个正交状态字段，不用单一枚举：

| `source_status` | 含义 | `review_status` | 含义 |
| --- | --- | --- | --- |
| `pending` | 已入队未开始 | `pending` | 人还没看 |
| `ok` | 正文 + 媒体全取到 | `confirmed` | 人已确认分类（才进知识库） |
| `partial` | 正文成功但媒体不全（仍可用） | `skipped` | 判定无沉淀价值，永久排除 |
| `invalid` | 笔记失效 / Token 过期（保留占位与原链接） | | |

`migrate_targets` 是数组，一条素材可以同时沉淀到多个知识库目录。

## 目录结构（规划）

```text
xhs-likes-pipeline/
├─ prd.md                     # 设计文档（含数据契约、验收标准、待决事项）
├─ docs/index.html            # 项目主页（GitHub Pages）
├─ userscript/                # Tampermonkey 脚本（M2）
└─ service/                   # 本地服务（M1）
   ├─ api/                    #   HTTP 接口 + 幂等入队 + 本机配对鉴权
   ├─ worker/                 #   单消费者串行处理
   ├─ detail/                 #   详情页 HTML 拉取 + __INITIAL_STATE__ 解析
   ├─ downloader/             #   媒体直链下载
   ├─ ocr/                    #   PaddleOCR
   ├─ classifier/             #   LLM 分类建议
   └─ store/                  #   目录约定 + meta 原子写
```

## 参考实现

这套设计不是凭空想的，取数路径是从几个公开项目里读出来的，详见 [prd.md §13](./prd.md)。

| 项目 | 借了什么 |
| --- | --- |
| [DajiaoFish/Social-favboard](https://github.com/DajiaoFish/Social-favboard) | 注入主世界旁听 `fetch`/`XHR`；`note_id + xsec_token` 通用挖掘；垃圾标题过滤；本机端口探测 + 配对 token；积压重发 |
| [bonchiang96/xiaohongshu-importer](https://github.com/bonchiang96/xiaohongshu-importer) | `__INITIAL_STATE__` → `noteDetailMap[id].note` 的解析路径；图片直链可匿名下载 |
| [JoeanAmier/XHS-Downloader](https://github.com/JoeanAmier/XHS-Downloader) | 详情页 HTML 解析路线的交叉验证；请求间隔与重试策略 |
| [chubbyguan/chubbyskills](https://github.com/chubbyguan/chubbyskills) | 二期：多平台内容入知识库的组织方式 |

另有一些项目（`Spider_XHS`、`RedCrack` 等）走的是复现 `x-s` 签名的路线。本项目**不采用**——它需要跟着前端 JS 一起改，维护成本远高于收益，也越过了本项目的合规红线。

## 隐私

仓库里只有代码。以下内容由 `.gitignore` + `pre-commit` 钩子双层拦截，绝不提交：

```text
data/            # 全部采集素材（正文、图片、OCR、meta、评论）
*.log  logs/     # 日志
.env  .env.*     # 环境与密钥
cookie / a1 / web_session 相关文件
```

`data/` 下的 `meta.json` 含人工分类与迁移记录，`comments.md` 含他人 UGC —— 这两类最容易在截图、贴代码、提 issue 时误带出去，提交前请自查。

## 风险申明

平台前端与接口会不定期变更，脚本的页面选择器属于预期维护项。本项目依靠你自己的浏览器会话工作，不逆向私有接口，尽可能降低账号风险，但**无法完全规避平台风控**。使用即表示你理解并自行承担该风险；请勿用于批量采集、商业抓取或任何违反平台条款的用途。

## 路线图

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| M0 | spike：图片直链是否只需 `Referer`；弹层 DOM 可取正文/图/首屏评论 | 待做 |
| M1 | 骨架：目录契约、幂等 ingest、SQLite 持久队列（fixture 驱动） | 待做 |
| M2 | userscript + 弹层采集（含视频分支与评论摘要） | 待做 |
| M3 | OCR + LLM 分类建议 | 待做 |
| M4 | 人工复核辅助 + 验收 | 待做 |
| M5 | 汇总入库：不可变卡片 + 每目录索引 | 待做 |

## License

MIT
