/**
 * 油猴脚本逻辑测试（node userscript.test.mjs）
 *
 * 为什么不用真浏览器：脚本的核心是「从接口响应里挖 (note_id, xsec_token)」，
 * 这纯粹是数据结构问题，可以在 vm 里喂假响应完整验证。
 * 真实站点只在 M0' 验收时碰一次。
 *
 * 这里 mock 掉的是 DOM / GM_* / postMessage，不是被测逻辑本身。
 */

import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import assert from 'node:assert';

const SCRIPT = path.join(import.meta.dirname, '..', 'userscript', 'xhs-likes.user.js');

const NOTE_A = '65f0a1c2d3e4f5a6b7c8d9e0';
const NOTE_B = '65f0b3e8a1b2c3d4e5f60718';

let passed = 0;
const failures = [];
const queue = [];

function test(name, fn) {
  queue.push({ name, fn });
}

/** 顺序执行（含 async）。混用同步/异步时不能各自立即执行，否则失败会被吞掉。 */
async function runAll() {
  for (const t of queue) {
    try {
      await t.fn();
      passed++;
      console.log(`  ok  ${t.name}`);
    } catch (e) {
      failures.push({ name: t.name, error: e });
      console.log(`  FAIL ${t.name}\n       ${e.message}`);
    }
  }
}

/** 造一个尽量接近真实的环境，加载脚本并返回可操作的句柄。 */
function boot({ href = 'https://www.xiaohongshu.com/user/profile/abc123?tab=likes', gm = {} } = {}) {
  const posted = [];
  const injected = [];
  const timers = [];
  const xhrCalls = [];
  const listeners = { message: [], dom: [] };
  const store = new Map(Object.entries(gm));

  const sandbox = {
    console,
    JSON,
    Math,
    Date,
    Array,
    Object,
    String,
    Number,
    Boolean,
    RegExp,
    Error,
    Promise,
    URLSearchParams,
    encodeURIComponent,
    decodeURIComponent,
    parseInt,
    parseFloat,
    isNaN,

    setTimeout(fn, ms) {
      // 不真的等，记下来由测试手动触发，避免测试依赖真实时间
      const id = timers.length + 1;
      timers.push({ id, fn, ms });
      return id;
    },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},

    GM_getValue(k, d) { return store.has(k) ? store.get(k) : d; },
    GM_setValue(k, v) { store.set(k, v); },
    GM_registerMenuCommand() {},
    GM_xmlhttpRequest(opt) {
      xhrCalls.push(opt);
      // 默认当成"服务没起来"，测试可覆盖
      if (opt.onerror) opt.onerror(new Error('offline'));
    },

    document: {
      readyState: 'complete',
      head: {
        appendChild(el) { injected.push(el.textContent); }
      },
      body: { appendChild() {}, contains() { return true; } },
      documentElement: { appendChild(el) { injected.push(el.textContent); } },
      createElement() {
        return {
          set textContent(v) { this._t = v; },
          get textContent() { return this._t; },
          remove() {},
          style: {},
          dataset: {},
          addEventListener() {},
          set innerHTML(v) { this._h = v; },
          get innerHTML() { return this._h; },
          title: ''
        };
      },
      querySelectorAll() { return []; },
      addEventListener(t, fn) { (listeners.dom ||= []).push(fn); }
    },

    MutationObserver: class {
      observe() {}
      disconnect() {}
    },

    location: {
      href,
      pathname: new URL(href).pathname,
      search: new URL(href).search
    },

    history: { pushState() {}, replaceState() {} },

    XMLHttpRequest: class {
      constructor() { this._l = []; }
      open(m, u) { this.__url = u; }
      send() {}
      addEventListener(t, fn) { this._l.push(fn); }
      get responseText() { return this._body || ''; }
    },

    fetch: undefined,

    addEventListener(t, fn) {
      if (t === 'message') listeners.message.push(fn);
      else (listeners.dom ||= []).push(fn);
    },
    postMessage(m) {
      posted.push(m);
      const W = sandbox.__self || sandbox;
      listeners.message.forEach((fn) => {
        try { fn({ source: W, data: m }); } catch (e) { /* 与浏览器一致：单个 listener 抛错不影响其它 */ }
      });
    },
    confirm() { return true; },
    alert() {},
    WebSocket: class {}
  };

  // fetch 必须包一层：脚本 hook 时会捕获当前 window.fetch，
  // 之后的 feed 只能换底层实现，不能覆盖被 hook 的入口，否则测的就不是 hook 了。
  let fetchImpl = async () => ({ clone: () => ({ json: async () => ({}) }) });
  sandbox.fetch = function (u, o) { return fetchImpl(u, o); };

  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis; globalThis.__self = globalThis;', ctx);

  vm.runInContext(fs.readFileSync(SCRIPT, 'utf8'), ctx, { filename: 'xhs-likes.user.js' });

  // 注入的主世界代码
  assert.ok(injected.length >= 1, '应该注入了主世界脚本');
  vm.runInContext(injected[0], ctx, { filename: 'injected.js' });

  return {
    ctx, sandbox, posted, timers, xhrCalls, listeners, store,
    /** 手动跑掉一个定时器（按 ms 升序取第一个） */
    tick(ms = null) {
      const i = ms === null ? 0 : timers.findIndex((t) => t.ms === ms);
      if (i < 0 || !timers.length) return false;
      const [t] = timers.splice(i, 1);
      t.fn();
      return true;
    },
    /** 模拟页面发了一次接口请求并拿到响应 */
    async feed(url, data) {
      fetchImpl = async () => ({
        clone: () => ({ json: async () => data })
      });
      await ctx.window.fetch(url);
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
    },
    pairs() {
      const out = [];
      posted.filter((m) => m && m.type === 'pairs').forEach((m) => {
        m.pairs.forEach((p) => out.push([p[0], p[1]]));
      });
      return out;
    }
  };
}

/* ============================================================ 主世界：挖掘 */

console.log('\n主世界 · 通用挖掘');

test('注入后 window.fetch 被替换', () => {
  const env = boot();
  assert.equal(env.ctx.window.__xhsPipeHook, true);
  assert.notEqual(env.ctx.window.fetch.toString().includes('origFetch'), false);
});

test('从列表响应里挖出 (note_id, token)', async () => {
  const env = boot();
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/liked', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'ABTokenxxxxxxxxx' }] }
  });
  assert.deepEqual(env.pairs(), [[NOTE_A, 'ABTokenxxxxxxxxx']]);
});

test('深层嵌套也能挖到', async () => {
  const env = boot();
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/liked', {
    data: { items: [{ note_card: { note_id: NOTE_B, xsec_token: 'DEEPTokenxxxxxxxx' } }] }
  });
  assert.deepEqual(env.pairs(), [[NOTE_B, 'DEEPTokenxxxxxxxx']]);
});

test('id 字段用 noteId 也认', async () => {
  const env = boot();
  await env.feed('/api/sns/web/v1/x', { noteId: NOTE_A, xsec_token: 'CAMELTokenxxxxx' });
  assert.deepEqual(env.pairs(), [[NOTE_A, 'CAMELTokenxxxxx']]);
});

test('非 API 请求不旁听（避免把推荐流当收藏）', async () => {
  const env = boot();
  await env.feed('https://www.xiaohongshu.com/api/other/thing', {
    note_id: NOTE_A, xsec_token: 'SHOULD_NOT_APPEAR'
  });
  assert.deepEqual(env.pairs(), []);
});

test('token 太短/为空的不认', async () => {
  const env = boot();
  await env.feed('/api/sns/web/v1/x', { note_id: NOTE_A, xsec_token: 'abc' });
  await env.feed('/api/sns/web/v1/x', { note_id: NOTE_A, xsec_token: '' });
  assert.deepEqual(env.pairs(), []);
});

test('note_id 格式不合法的不认', async () => {
  const env = boot();
  await env.feed('/api/sns/web/v1/x', { note_id: '../../etc/passwd', xsec_token: 'GOODTOKENxxxxxxx' });
  await env.feed('/api/sns/web/v1/x', { note_id: 'short', xsec_token: 'GOODTOKENxxxxxxx' });
  assert.deepEqual(env.pairs(), []);
});

test('同一响应里多个条目全部挖到', async () => {
  const env = boot();
  await env.feed('/api/sns/web/v1/x', {
    data: {
      notes: [
        { note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' },
        { note_id: NOTE_B, xsec_token: 'TOKENBBBBBBBBBB' }
      ]
    }
  });
  assert.deepEqual(env.pairs(), [
    [NOTE_A, 'TOKENAAAAAAAAAA'],
    [NOTE_B, 'TOKENBBBBBBBBBB']
  ]);
});

test('响应里的 title / author 作为 hint 带出', async () => {
  const env = boot();
  await env.feed('/api/sns/web/v1/x', {
    notes: [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA', display_title: '标题', user: { nickname: '张三' } }]
  });
  const msg = env.posted.find((m) => m.type === 'pairs');
  assert.equal(msg.pairs[0][2].title, '标题');
  assert.equal(msg.pairs[0][2].author, '张三');
});

/* ============================================================ 内容侧：增量 */

console.log('\n内容侧 · 增量与投递');

const inLikes = 'https://www.xiaohongshu.com/user/profile/abc123?tab=likes';

async function collect(env, notes, url = 'https://edith.xiaohongshu.com/api/sns/web/v1/liked') {
  await env.feed(url, { data: { notes } });
}

test('赞过页收条目并构造完整 URL', async () => {
  const env = boot({ href: inLikes });
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  const pending = env.store.get('pending') || {};
  assert.ok(pending[NOTE_A], '应该进 pending');
  assert.equal(
    pending[NOTE_A].source_url,
    `https://www.xiaohongshu.com/explore/${NOTE_A}?xsec_token=TOKENAAAAAAAAAA&xsec_source=pc_user`
  );
  assert.equal(pending[NOTE_A].capture_via, 'xhr');
});

test('非赞过页不收（首页/搜索页响应不进来）', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/explore' });
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  assert.deepEqual(Object.keys(env.store.get('pending') || {}), []);
});

test('收藏页也认', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc?tab=fav' });
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  assert.equal(Object.keys(env.store.get('pending') || {}).length, 1);
});

test('已 processed 的不再进 pending（增量）', async () => {
  const env = boot({ href: inLikes, gm: { processed: { [NOTE_A]: Date.now() } } });
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  assert.deepEqual(Object.keys(env.store.get('pending') || {}), []);
});

test('垃圾标题被过滤（举报页脚）', async () => {
  const env = boot({ href: inLikes });
  await collect(env, [{
    note_id: NOTE_A,
    xsec_token: 'TOKENAAAAAAAAAA',
    display_title: '违法和不良信息举报｜京网文｜400-000-0000'
  }]);
  assert.deepEqual(Object.keys(env.store.get('pending') || {}), []);
});

test('｜…｜ 包裹结构判为占位卡', async () => {
  const env = boot({ href: inLikes });
  await collect(env, [{
    note_id: NOTE_A,
    xsec_token: 'TOKENAAAAAAAAAA',
    display_title: '｜网络文化经营许可证｜'
  }]);
  assert.deepEqual(Object.keys(env.store.get('pending') || {}), []);
});

test('正常标题不被误杀', async () => {
  const env = boot({ href: inLikes });
  await collect(env, [{
    note_id: NOTE_A,
    xsec_token: 'TOKENAAAAAAAAAA',
    display_title: 'AI Agent 面试八股整理'
  }]);
  assert.equal(Object.keys(env.store.get('pending') || {}).length, 1);
});

test('同一 id 后到的 token 能覆盖先前无 token 的条目', async () => {
  const env = boot({ href: inLikes });
  // 先手动塞一个没有 token 的（模拟先被别的来源抓到）
  env.store.set('pending', {
    [NOTE_A]: {
      note_id: NOTE_A,
      source_url: `https://www.xiaohongshu.com/explore/${NOTE_A}`,
      capture_via: 'dom',
      hint: {}
    }
  });
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'BETTERTOKENxxxxx' }]);
  const p = env.store.get('pending')[NOTE_A];
  assert.ok(p.source_url.includes('xsec_token=BETTERTOKENxxxxx'));
});

test('投递 payload 符合接口契约', async () => {
  const env = boot({ href: inLikes });
  let captured = null;
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'T' }) });
    } else if (opt.url.endsWith('/v1/ingest')) {
      captured = opt;
      opt.onload({
        status: 202,
        responseText: JSON.stringify({ batch_id: 'b', results: [{ note_id: NOTE_A, status: 'created', reason: '' }] })
      });
    }
  };

  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  env.tick(1500);   // 触发 flush

  assert.ok(captured, '应该发出 ingest 请求');
  const body = JSON.parse(captured.data);
  assert.ok(body.batch_id.startsWith('bat-'));
  assert.ok(body.captured_at);
  assert.equal(body.items.length, 1);
  assert.equal(body.items[0].note_id, NOTE_A);
  assert.ok(body.items[0].source_url.includes('xsec_token='));
  assert.equal(captured.headers['X-Pipe-Token'], 'T');
});

test('投递成功后写入 processed 并清空 pending', async () => {
  const env = boot({ href: inLikes });
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'T' }) });
    } else {
      opt.onload({
        status: 202,
        responseText: JSON.stringify({ batch_id: 'b', results: [{ note_id: NOTE_A, status: 'created', reason: '' }] })
      });
    }
  };
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  env.tick(1500);
  assert.ok(env.store.get('processed')[NOTE_A], 'created 应写 processed');
  assert.deepEqual(Object.keys(env.store.get('pending')), []);
});

test('rejected 不写 processed（留待补采）', async () => {
  const env = boot({ href: inLikes });
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'T' }) });
    } else {
      opt.onload({
        status: 202,
        responseText: JSON.stringify({ batch_id: 'b', results: [{ note_id: NOTE_A, status: 'rejected', reason: '缺 token' }] })
      });
    }
  };
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  env.tick(1500);

  // 这是关键行为：被拒的条目必须留在 pending，否则这篇永远不会再被采
  assert.ok(env.store.get('pending')[NOTE_A], 'rejected 应留在 pending');
  assert.ok(!(env.store.get('processed') || {})[NOTE_A], 'rejected 不能写 processed');
});

test('401 时清掉本地配对并重试', async () => {
  const env = boot({ href: inLikes });
  let ingestCalls = 0;
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'OLD' }) });
    } else {
      ingestCalls++;
      opt.onload({ status: 401, responseText: '{"error":"token 无效"}' });
    }
  };
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  env.tick(1500);
  assert.equal(ingestCalls, 1);
  assert.equal(env.store.get('conn'), null, 'token 失效应丢弃配对信息');
});

test('服务未启动时保留 pending 且不抛错', async () => {
  const env = boot({ href: inLikes });   // 默认 GM_xmlhttpRequest 走 onerror
  await collect(env, [{ note_id: NOTE_A, xsec_token: 'TOKENAAAAAAAAAA' }]);
  env.tick(1500);
  assert.ok(env.store.get('pending')[NOTE_A]);
});

/* ============================================================ 内容侧：评论 */

console.log('\n内容侧 · 评论过滤');

test('评论只留作者/置顶/高赞长评', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/explore/' + NOTE_A });
  let sent = null;
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'T' }) });
    } else if (opt.url.endsWith('/v1/comments')) {
      sent = JSON.parse(opt.data);
      opt.onload({ status: 200, responseText: '{"saved":2}' });
    }
  };

  await env.feed(`https://edith.xiaohongshu.com/api/sns/web/v2/comment/page?note_id=${NOTE_A}`, {
    data: {
      comments: [
        { content: '求链接', like_count: 2, user_info: { nickname: 'a' } },
        { content: '111', like_count: 99, user_info: { nickname: 'b' } },
        { content: '课代表总结：向量召回适合语义相似，关键词召回适合专有名词，混合召回要调权重。', like_count: 320, user_info: { nickname: 'c' } },
        { content: '作者自己补充一句：代码在主页。', like_count: 0, user_info: { nickname: '作者' }, show_tags: ['is_author'] }
      ]
    }
  });

  env.tick(600);
  assert.ok(sent, '应该投递了评论');
  assert.equal(sent.note_id, NOTE_A);
  // "求链接"(2赞/3字) 与 "111"(99赞/3字) 都该被长度规则挡掉
  assert.equal(sent.comments.length, 2, JSON.stringify(sent.comments));
  assert.ok(sent.comments.some((c) => c.is_author));
  assert.ok(sent.comments.some((c) => c.like_count === 320));
});

test('评论去重（分页重复出现）', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/explore/' + NOTE_A });
  let sent = null;
  env.sandbox.GM_xmlhttpRequest = (opt) => {
    if (opt.url.endsWith('/ping')) {
      opt.onload({ status: 200, responseText: JSON.stringify({ app: 'xhs-likes-pipeline', token: 'T' }) });
    } else if (opt.url.endsWith('/v1/comments')) {
      sent = JSON.parse(opt.data);
    }
  };
  const one = { content: '这是一条足够长的评论用来通过十五字门槛测试', like_count: 50, user_info: { nickname: 'x' } };
  const url = `https://edith.xiaohongshu.com/api/sns/web/v2/comment/page?note_id=${NOTE_A}`;
  await env.feed(url, { data: { comments: [one] } });
  await env.feed(url, { data: { comments: [one] } });

  // 两次 feed 会各排一个定时器，跑最后一个即可
  while (env.tick(600)) {}
  assert.ok(sent);
  assert.equal(sent.comments.length, 1);
});

/* ============================================================ 页面归属判定 */

console.log('\n内容脚本 · 只收「赞过」这一种页面');

test('主页「笔记」标签不收（那是自己发的帖子）', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc123?tab=note' });
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/user/notes', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'OWNTokenxxxxxxxx' }] }
  });
  assert.deepEqual(Object.keys(env.store.get('pending', {}) || {}), []);
});

test('无 tab 参数且响应不像点赞接口 → 不收', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc123' });
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/user/notes', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'OWNTokenxxxxxxxx' }] }
  });
  assert.deepEqual(Object.keys(env.store.get('pending', {}) || {}), []);
});

test('无 tab 参数但确实是点赞接口 → 收（老布局兜底）', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc123' });
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/liked', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'ABTokenxxxxxxxxx' }] }
  });
  assert.ok(env.store.get('pending', {})[NOTE_A], '应该进待发队列');
});

test('tab=likes 正常收（回归）', async () => {
  const env = boot();
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/liked', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'ABTokenxxxxxxxxx' }] }
  });
  assert.ok(env.store.get('pending', {})[NOTE_A]);
});

test('tab=liked 正常收（真实参数，2026-11 实测）', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc123?tab=liked' });
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/like/page', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'ABTokenxxxxxxxxx' }] }
  });
  assert.ok(env.store.get('pending', {})[NOTE_A]);
});

test('tab=likes 也认（旧参数），但 tab=note 一律不认', async () => {
  const env = boot({ href: 'https://www.xiaohongshu.com/user/profile/abc123?tab=likes' });
  await env.feed('https://edith.xiaohongshu.com/api/sns/web/v1/note/like/page', {
    data: { notes: [{ note_id: NOTE_A, xsec_token: 'ABTokenxxxxxxxxx' }] }
  });
  assert.ok(env.store.get('pending', {})[NOTE_A]);
});

/* ============================================================ 结果 */

await runAll();

console.log(`\n${passed} passed, ${failures.length} failed`);
if (failures.length) {
  console.error('\n失败详情：');
  failures.forEach((f) => console.error(`- ${f.name}\n  ${f.error.stack}`));
  process.exit(1);
}
