// ==UserScript==
// @name         小红书点赞采集 · 投递端
// @namespace    https://github.com/WhyKathy/xhs-likes-pipeline
// @version      0.2.0
// @description  只在你打开「赞过」页时运行。旁听页面自己发出的请求，挖出 (note_id, xsec_token)，批量投给本地服务。自己不发送任何请求、不主动滚动（自动下滑需手动开启）、不上传数据。
// @author       WhyKathy
// @match        https://www.xiaohongshu.com/*
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_xmlhttpRequest
// @grant        GM_registerMenuCommand
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-start
// @noframes
// @downloadURL  https://raw.githubusercontent.com/WhyKathy/xhs-likes-pipeline/main/userscript/xhs-likes.user.js
// @updateURL    https://raw.githubusercontent.com/WhyKathy/xhs-likes-pipeline/main/userscript/xhs-likes.user.js
// ==/UserScript==

/* ============================================================================
 * 设计约束（改代码前先读这段）
 *
 * 1. 本脚本不发任何请求到小红书。它挂 window.fetch / XMLHttpRequest 的钩子，
 *    只读页面自己已经拿到的响应。这不是"偷懒"，是因为业务接口要求
 *    x-s / x-t / x-s-common 三个签名头（前端 JS 现算，输入含 a1 cookie 与
 *    设备指纹）。自己发请求就等于要复现那套签名，属于逆向，既脆弱又高风险。
 *
 * 2. 钩子必须活在页面主世界（MAIN world）。油猴沙箱里改 window.fetch，
 *    改的是沙箱自己那份 window，页面的 fetch 不受影响。所以下面用
 *    script 标签注入一段独立代码，它通过 postMessage 把结果送回来。
 *
 * 3. 卡片 <a> 的 href 没有 xsec_token（实测如此），token 只在接口响应里。
 *    所以主世界做「通用挖掘」：递归遍历响应对象，任何一层同时有
 *    note_id/id 与 xsec_token 就记下来。不猜接口路径——路径改得勤，
 *    而这个结构特征稳定。
 *
 * 4. 投递用 GM_xmlhttpRequest 而不是 fetch：页面是 https，本地服务是
 *    http://127.0.0.1，页面里的 fetch 会被混合内容策略拦掉；扩展发起的
 *    请求不受此限制。
 * ========================================================================== */

(function () {
  'use strict';

  if (window.__xhsPipeLoaded) return;
  window.__xhsPipeLoaded = true;

  var APP_ID = 'xhs-likes-pipeline';
  var PORTS = [27180, 27181, 27182, 27183, 27184, 27185];
  var MAX_BATCH = 200;        // 单批上限，服务端硬限 300
  var FLUSH_DELAY = 1500;     // 收到条目后等这么久再发，攒批
  var STOP_AFTER_HITS = 3;    // 连续命中已处理条目这么多次就认为"已到底"
  var MAX_PROCESSED = 8000;   // 本地 processed 上限，超出按时间淘汰

  /* ---------------------------------------------------------------- 存储 */

  var store = {
    get: function (k, d) {
      try {
        var v = GM_getValue(k, null);
        return v === null || v === undefined ? d : v;
      } catch (e) {
        return d;
      }
    },
    set: function (k, v) {
      try {
        GM_setValue(k, v);
      } catch (e) {}
    }
  };

  // processed: { note_id: 时间戳 }。只用于"这轮别再收"，权威判定在服务端。
  var processed = store.get('processed', {});
  var pending = store.get('pending', {});   // { note_id: item } 待投递（含历史积压）
  var conn = store.get('conn', null);       // { port, token }

  function saveProcessed() {
    var keys = Object.keys(processed);
    if (keys.length > MAX_PROCESSED) {
      // 按时间淘汰最老的，防止 GM 存储无限膨胀
      keys.sort(function (a, b) { return (processed[a] || 0) - (processed[b] || 0); });
      for (var i = 0; i < keys.length - MAX_PROCESSED; i++) delete processed[keys[i]];
    }
    store.set('processed', processed);
  }
  function savePending() { store.set('pending', pending); }

  /* ---------------------------------------------------------------- 状态 */

  var state = {
    running: false,
    halted: false,        // 连续命中已处理 → 只是提示"这块采过了"，不阻止收新条目
    consecutiveHits: 0,
    added: 0,             // 本次会话新收
    sent: 0,              // 本次会话成功投递
    lastError: '',
    flushing: false,
    retry: 0,
    // 自动下滑。默认关：脚本替人滚屏幕和不滚屏幕，风控画像完全不同，
    // 必须由用户对某一次具体采集明确开启，不能默认替所有人做这个决定。
    scrolling: false,
    scrolls: 0,
    scrollTimer: 0,
    idleRounds: 0
  };

  /* ---------------------------------------------------------------- 工具 */

  function pageTab() {
    try { return new URLSearchParams(location.search).get('tab') || ''; } catch (e) { return ''; }
  }

  function isLikesPage() {
    // 赞过 / 收藏页。首页、搜索页、发现页一律不认——那里的响应是推荐流，
    // 收进来就变成"刷到过就算收藏"，这是最坏的一种数据污染。
    //
    // 「笔记」页（tab=note）同样必须排除：那是你自己发的帖子，收进"赞过"
    // 会把两批完全不同来源的数据混在一起，而且事后无法区分谁是谁。
    if (!/^\/user\/profile\//.test(location.pathname)) return false;
    var tab = pageTab();
    // 实测：赞过页是 tab=liked（不是 likes）。写成 likes 不报错，会安静地
    // 停在「笔记」标签上——采到的就是你自己发的帖子。两个都认，但要排除 note。
    if (tab === 'liked' || tab === 'likes' || tab === 'fav' || tab === 'collect') return true;
    // 没带 tab 参数时留一条后路：由响应 URL 判定（isLikedApi），
    // 而不是直接放行——放行等于默许抓错列表。
    return tab === '';
  }

  /* 赞过/收藏接口的路径特征。只在页面没带 tab 参数时用作兜底判据。
     不拿它当主判据：接口路径改得比页面 URL 勤。 */
  function isLikedApi(u) {
    return /\/(liked|fav|collect|likes)\b/i.test(String(u || ''));
  }

  function hasToken(u) { return /xsec_token=/i.test(String(u || '')); }

  function buildUrl(id, token) {
    return 'https://www.xiaohongshu.com/explore/' + id +
      '?xsec_token=' + encodeURIComponent(token) + '&xsec_source=pc_user';
  }

  /* 垃圾条目过滤：赞过列表里混着"笔记已删除/私密"的占位卡，
     它们的标题就是一段举报页脚。收进来会污染分类与 OCR。 */
  var JUNK_TITLE = /^(icon|图标|头像|avatar|封面|cover|logo|placeholder|img|image|图片|视频|video|直播中|live)$/i;
  var JUNK_HINT = /违法和不良信息举报|专项举报|算法推荐|网络文化经营许可证|京网文|[\w.+-]+@(?:xiaohongshu)\.com|400-\d{3,4}-\d{3,4}/i;

  function isJunkTitle(t) {
    var s = String(t || '').trim();
    if (!s) return false;           // 空标题不算垃圾（正文仍可能有用）
    if (s.length < 2) return true;
    if (/^[｜|].+[｜|]$/.test(s)) return true;   // 「｜ 许可证 ｜」这种包裹结构
    return JUNK_TITLE.test(s) || JUNK_HINT.test(s);
  }

  /* ---------------------------------------------------------------- 条目 */

  function consider(id, token, via, hint) {
    if (!id || !/^[0-9a-f]{16,32}$/i.test(String(id))) return false;
    id = String(id).toLowerCase();

    // 已处理 → 累计命中，到阈值就提示"这块采过了"
    if (processed[id]) {
      state.consecutiveHits++;
      if (state.consecutiveHits >= STOP_AFTER_HITS && !state.halted) {
        state.halted = true;
        render();
      }
      return false;
    }
    state.consecutiveHits = 0;

    // 注意：halted 只用于 UI 提示，不在这里 return。
    // 本脚本不主动滚动，用户往下滑时被动旁听到的响应就是他自己愿意看的，
    // 收下来只花一次内存写入；真正的重复由服务端幂等挡掉（返回 skipped）。
    // 若在这里硬停，列表中间一条漏采（比如某次缺 token）就会把它下面全部堵死。
    if (hint && isJunkTitle(hint.title)) return false;

    var prev = pending[id];
    if (prev) {
      // 同一个 id 可能先被抓到（无 token），后被补上（有 token）。
      // 后来的好数据要能覆盖前面的，否则先到的劣质链接会把好的挡掉。
      if (token && !hasToken(prev.source_url)) {
        prev.source_url = buildUrl(id, token);
        prev.capture_via = via;
        savePending();
        return true;
      }
      return false;
    }

    if (!token) return false;  // 没有 token 的条目留着没意义：后端一定会 rejected

    pending[id] = {
      note_id: id,
      source_url: buildUrl(id, token),
      capture_via: via,
      hint: hint || {}
    };
    state.added++;
    savePending();
    scheduleFlush();
    render();
    return true;
  }

  /* ---------------------------------------------------------------- 配对 */

  function pair(cb) {
    if (conn && conn.port && conn.token) return cb(conn);
    var i = 0;
    (function next() {
      if (i >= PORTS.length) return cb(null);
      var port = PORTS[i++];
      GM_xmlhttpRequest({
        method: 'GET',
        url: 'http://127.0.0.1:' + port + '/ping',
        timeout: 900,
        onload: function (r) {
          try {
            var j = JSON.parse(r.responseText);
            if (j && j.app === APP_ID && j.token) {
              conn = { port: port, token: j.token };
              store.set('conn', conn);
              render();
              return cb(conn);
            }
          } catch (e) {}
          next();
        },
        onerror: next,
        ontimeout: next
      });
    })();
  }

  /* ---------------------------------------------------------------- 投递 */

  var flushTimer = null;
  function scheduleFlush(delay) {
    if (flushTimer) return;
    flushTimer = setTimeout(function () {
      flushTimer = null;
      flush();
    }, delay === undefined ? FLUSH_DELAY : delay);
  }

  function takeBatch() {
    var ids = Object.keys(pending);
    if (!ids.length) return null;
    var slice = ids.slice(0, MAX_BATCH);
    var items = slice.map(function (k) { return pending[k]; });
    return { batch_id: uuid(), ids: slice, items: items };
  }

  function uuid() {
    // 不用 crypto.randomUUID 是兼容老内核；这个 id 只需要会话内唯一
    var s = 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
      var r = (Math.random() * 16) | 0;
      var v = c === 'x' ? r : (r & 0x3) | 0x8;
      return v.toString(16);
    });
    return 'bat-' + s;
  }

  function flush() {
    if (state.flushing) return;
    var batch = takeBatch();
    if (!batch) { render(); return; }

    state.flushing = true;
    pair(function (c) {
      if (!c) {
        state.flushing = false;
        state.lastError = '本地服务未启动';
        render();
        return;
      }
      postIngest(c, batch);
    });
  }

  function postIngest(c, batch) {
    GM_xmlhttpRequest({
      method: 'POST',
      url: 'http://127.0.0.1:' + c.port + '/v1/ingest',
      headers: { 'Content-Type': 'application/json', 'X-Pipe-Token': c.token },
      data: JSON.stringify({
        batch_id: batch.batch_id,
        captured_at: new Date().toISOString(),
        items: batch.items
      }),
      timeout: 20000,
      onload: function (r) {
        state.flushing = false;
        if (r.status === 401) {
          // token 失效（服务重装/换数据目录）→ 丢掉配对信息，下次重新探测
          conn = null;
          store.set('conn', null);
          state.lastError = 'token 失效，正在重新配对';
          savePending();
          retryLater(2000);
          render();
          return;
        }
        if (r.status !== 202 && r.status !== 200) {
          state.lastError = 'HTTP ' + r.status;
          retryLater(0);
          render();
          return;
        }
        var body;
        try { body = JSON.parse(r.responseText); } catch (e) { body = null; }
        if (!body || !body.results) {
          state.lastError = '响应格式异常';
          retryLater(0);
          render();
          return;
        }
        state.retry = 0;
        state.lastError = '';
        var now = Date.now();
        var keep = 0;
        body.results.forEach(function (res) {
          var id = res.note_id;
          if (!id) return;
          if (res.status === 'created' || res.status === 'skipped' || res.status === 'queued') {
            // 服务端已受理（含"已存在"和"已在队列"）→ 可以本地记下，避免重复投
            processed[id] = now;
            delete pending[id];
            state.sent++;
          } else {
            // rejected：通常是链接没 token。留在 pending 等下次补齐，不能写 processed，
            // 否则这篇就永远不会再被采了。
            keep++;
            pending[id].last_status = res.status;
            pending[id].last_reason = res.reason || '';
          }
        });
        saveProcessed();
        savePending();
        render();

        if (Object.keys(pending).length) {
          // 还有剩余（被拒的、或超过单批上限的）→ 继续，但要给 rejected 留冷却
          scheduleFlush(keep ? 8000 : 300);
        }
      },
      onerror: function () {
        state.flushing = false;
        state.lastError = '连接失败';
        retryLater(0);
        render();
      },
      ontimeout: function () {
        state.flushing = false;
        state.lastError = '请求超时';
        retryLater(0);
        render();
      }
    });
  }

  function retryLater(base) {
    // 指数退避：1s、2s、4s、8s，之后停在 15s。不无限拉长——
    // 用户还开着页面，服务刚起来就应该尽快续上。
    var n = Math.min(state.retry++, 4);
    var delay = (base || 1000) * Math.pow(2, n);
    if (delay > 15000) delay = 15000;
    scheduleFlush(delay);
  }

  /* ---------------------------------------------------------------- 主世界注入 */

  function injectMainWorld() {
    // 注意：这个函数会被 toString() 后注入页面，不能引用外部任何变量。
    var src = function () {
      if (window.__xhsPipeHook) return;
      window.__xhsPipeHook = true;

      var API_WATCH = /\/api\/sns\/web|edith\.xiaohongshu\.com|\/api\/sns\/v\d/i;
      var COMMENT_WATCH = /comment/i;
      var NOTE_ID = /^[0-9a-f]{16,32}$/i;
      var MAX_NODES = 20000;   // 单次响应节点上限，防止大列表把页面卡住

      function post(msg) {
        try {
          msg.__xhsPipe = 1;
          window.postMessage(msg, '*');
        } catch (e) {}
      }

      /* 通用挖掘：任何一层同时有 xsec_token 与 note_id/id 就记一对。
         不做接口白名单，因为小红书改路径太频繁，而这个结构特征稳定。 */
      function harvest(root) {
        var pairs = [];
        var seen = 0;
        var stack = [{ n: root, d: 0 }];

        while (stack.length) {
          var cur = stack.pop();
          var node = cur.n, depth = cur.d;
          if (!node || typeof node !== 'object' || depth > 10) continue;
          if (++seen > MAX_NODES) break;

          if (Array.isArray(node)) {
            // 逆序压栈，保证弹出来是正序：列表顺序就是时间顺序，
            // 乱了的话"连续命中已处理"的提示会误报。
            for (var i = node.length - 1; i >= 0; i--) stack.push({ n: node[i], d: depth + 1 });
            continue;
          }

          var tok = node.xsec_token;
          if (typeof tok === 'string' && tok.length > 6) {
            var id = node.note_id || node.noteId || node.id;
            if (typeof id === 'string' && NOTE_ID.test(id)) {
              var hint = {};
              // 顺手带点上下文给后端做日志，不作权威数据
              var t = node.display_title || node.displayTitle || node.title;
              if (typeof t === 'string') hint.title = t.slice(0, 200);
              var u = node.user;
              if (u && typeof u === 'object' && typeof u.nickname === 'string') hint.author = u.nickname;
              pairs.push([id, tok, hint]);
            }
          }

          for (var k in node) {
            var v = node[k];
            if (v && typeof v === 'object') stack.push({ n: v, d: depth + 1 });
          }
        }
        return pairs;
      }

      function relay(url, data) {
        if (!data) return;
        try {
          var pairs = harvest(data);
          if (pairs.length) post({ type: 'pairs', pairs: pairs, url: String(url).slice(0, 200) });
        } catch (e) {}
        try {
          if (COMMENT_WATCH.test(String(url || ''))) relayComments(url, data);
        } catch (e) {}
      }

      /* ---- 评论 ----
         评论不在详情页 HTML 里，是独立分页接口。所以这里不做任何主动请求，
         只在你**自己**滑到评论区、页面自己发了请求时顺手抄一份。
         代价是：不保证有。这是刻意的取舍——
         主动去要要模拟滚动+翻页，风控暴露与收益不成比例。 */

      function noteIdFromUrl(u) {
        var m = String(u || '').match(/[?&]note_id=([0-9a-f]{16,32})/i);
        return m ? m[1].toLowerCase() : '';
      }

      function commentArrayOf(data) {
        var paths = [
          data && data.comments,
          data && data.data && data.data.comments,
          data && data.data && data.data.comments_list
        ];
        for (var i = 0; i < paths.length; i++) {
          if (Array.isArray(paths[i]) && paths[i].length) return paths[i];
        }
        return null;
      }

      function relayComments(url, data) {
        var noteId = noteIdFromUrl(url);
        var arr = commentArrayOf(data);
        if (!noteId || !arr) return;

        var out = [];
        for (var i = 0; i < arr.length && out.length < 30; i++) {
          var c = arr[i];
          if (!c || typeof c !== 'object') continue;
          var text = c.content || c.text || c.note || '';
          if (typeof text !== 'string' || !text.trim()) continue;

          var ui = c.user_info || c.userInfo || c.user || {};
          var tags = Array.isArray(c.show_tags) ? c.show_tags : [];
          out.push({
            text: text.trim(),
            author: String(ui.nickname || ui.nickName || '').slice(0, 40),
            like_count: Number(c.like_count || c.likeCount || 0) || 0,
            is_author: !!(c.is_author || tags.indexOf('is_author') >= 0),
            is_pinned: !!(c.is_top || c.top || tags.indexOf('top') >= 0)
          });
        }
        if (out.length) post({ type: 'comments', note_id: noteId, comments: out });
      }

      function shouldWatch(u) { return API_WATCH.test(String(u || '')); }

      // ---- fetch
      var origFetch = window.fetch;
      if (typeof origFetch === 'function') {
        window.fetch = function () {
          var args = arguments;
          var p = origFetch.apply(this, args);
          try {
            var u = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url);
            if (shouldWatch(u)) {
              p.then(function (res) {
                try {
                  // clone() 是必须的：原 response 的 body 只能读一次，读了页面自己就拿不到了
                  res.clone().json().then(function (j) { relay(u, j); }).catch(function () {});
                } catch (e) {}
              }).catch(function () {});
            }
          } catch (e) {}
          return p;
        };
      }

      // ---- XMLHttpRequest
      var XO = XMLHttpRequest.prototype.open;
      var XS = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open = function (m, url) {
        this.__xhsUrl = url;
        return XO.apply(this, arguments);
      };
      XMLHttpRequest.prototype.send = function () {
        var self = this;
        try {
          self.addEventListener('load', function () {
            try {
              if (shouldWatch(self.__xhsUrl) && self.responseText) {
                relay(self.__xhsUrl, JSON.parse(self.responseText));
              }
            } catch (e) {}
          });
        } catch (e) {}
        return XS.apply(this, arguments);
      };

      // ---- 地址栏：点开笔记时前端会把带 token 的地址推进 history
      function sendNav() {
        try {
          var h = String(location.href || '');
          if (h.indexOf('xsec_token=') >= 0) post({ type: 'nav', href: h.slice(0, 1500) });
        } catch (e) {}
      }
      ['pushState', 'replaceState'].forEach(function (k) {
        var orig = history[k];
        if (typeof orig === 'function') {
          history[k] = function () {
            var r = orig.apply(this, arguments);
            sendNav();
            return r;
          };
        }
      });
      window.addEventListener('popstate', sendNav);
      window.addEventListener('hashchange', sendNav);
      sendNav();
    };

    try {
      var s = document.createElement('script');
      s.textContent = '(' + src.toString() + ')();';
      (document.head || document.documentElement).appendChild(s);
      s.remove();
    } catch (e) {
      console.warn('[xhs-likes] 主世界注入失败', e);
    }
  }

  /* ---------------------------------------------------------------- 接收 */

  window.addEventListener('message', function (ev) {
    if (ev.source !== window) return;
    var d = ev.data;
    if (!d || d.__xhsPipe !== 1) return;

    if (d.type === 'pairs') {
      if (!isLikesPage()) return;
      if (!state.running) return;
      // 页面 URL 没带 tab 时（老版本布局），只有"响应确实来自赞过/收藏接口"才收。
      // 少了这一条，误入自己主页「笔记」页时会把个人帖子当成点赞收进去。
      if (!pageTab() && !isLikedApi(d.url)) return;
      (d.pairs || []).forEach(function (p) { consider(p[0], p[1], 'xhr', p[2]); });
      return;
    }

    if (d.type === 'comments') {
      // 评论不受"必须在赞过页"限制：它只在你主动点开笔记、滑到评论区时才出现，
      // 是用户行为触发，不存在"刷到什么就收什么"的污染问题。
      queueComments(d.note_id, d.comments);
      return;
    }

    if (d.type === 'nav') {
      // 地址栏里出现 xsec_token 说明用户点开了某篇笔记，视图已切换。
      // 这里不把这篇文章当成"赞过的"（它可能来自首页推荐），只解除提示状态。
      state.halted = false;
      state.consecutiveHits = 0;
      render();
    }
  });

  /* ---------------------------------------------------------------- 评论 */

  // note_id -> { items: [], timer }
  var commentBuf = {};

  /* 过滤口径（PRD §6.6）：只留作者本人、置顶、以及"点赞≥20 且长度≥15"的。
     不这么筛，comments.md 里就全是"求链接""111""码住"。 */
  function keepComment(c) {
    var t = String(c.text || '').trim();
    if (!t) return false;
    if (c.is_author || c.is_pinned) return true;
    return (c.like_count || 0) >= 20 && t.length >= 15;
  }

  function queueComments(noteId, list) {
    if (!noteId || !Array.isArray(list)) return;
    var slot = commentBuf[noteId] || (commentBuf[noteId] = { items: [], timer: null });

    list.forEach(function (c) {
      if (!keepComment(c)) return;
      var t = String(c.text).trim().slice(0, 300);
      for (var i = 0; i < slot.items.length; i++) {
        // 同一条评论可能在不同分页里重复出现，按前 60 字判重
        if (slot.items[i].text.slice(0, 60) === t.slice(0, 60)) return;
      }
      slot.items.push({
        text: t,
        author: c.author || '',
        like_count: c.like_count || 0,
        is_author: !!c.is_author,
        is_pinned: !!c.is_pinned
      });
    });

    // 作者/置顶优先，其次按赞数。只留 10 条——评论是补充材料，不是主体
    slot.items.sort(function (a, b) {
      var pa = (a.is_author ? 2 : 0) + (a.is_pinned ? 1 : 0);
      var pb = (b.is_author ? 2 : 0) + (b.is_pinned ? 1 : 0);
      if (pa !== pb) return pb - pa;
      return b.like_count - a.like_count;
    });
    slot.items = slot.items.slice(0, 10);

    if (slot.timer) clearTimeout(slot.timer);
    slot.timer = setTimeout(function () { sendComments(noteId); }, 600);
  }

  function sendComments(noteId) {
    var slot = commentBuf[noteId];
    if (!slot || !slot.items.length) return;

    pair(function (c) {
      if (!c) return;
      GM_xmlhttpRequest({
        method: 'POST',
        url: 'http://127.0.0.1:' + c.port + '/v1/comments',
        headers: { 'Content-Type': 'application/json', 'X-Pipe-Token': c.token },
        data: JSON.stringify({ note_id: noteId, comments: slot.items }),
        timeout: 15000,
        onload: function (r) {
          if (r.status === 200) {
            slot.items = [];   // 送达即清，下次滑动重新累积
          }
        },
        onerror: function () {},
        ontimeout: function () {}
      });
    });
  }

  /* ---------------------------------------------------------------- DOM 兜底 */

  function scanCards() {
    if (!isLikesPage() || !state.running) return;
    var as = document.querySelectorAll('a[href*="/explore/"]');
    for (var i = 0; i < as.length; i++) {
      var href = as[i].getAttribute('href') || '';
      var m = href.match(/\/explore\/([0-9a-f]{16,32})/i);
      if (!m) continue;
      var tok = '';
      var tm = href.match(/[?&]xsec_token=([^&#]+)/i);
      if (tm) {
        try { tok = decodeURIComponent(tm[1]); } catch (e) { tok = tm[1]; }
      }
      if (!tok) continue;   // 卡片 href 通常没有 token，只能靠旁听补
      var box = as[i].closest('section, div');
      var title = '';
      if (box) {
        var t = box.querySelector('.title, .note-title, [class*="title"]');
        if (t) title = (t.textContent || '').trim().slice(0, 200);
      }
      consider(m[1], tok, 'dom', { title: title });
    }
  }

  /* ---------------------------------------------------------------- 徽章 */

  var badge = null;
  function ensureBadge() {
    if (badge && document.body && document.body.contains(badge)) return badge;
    if (!document.body) return null;
    badge = document.createElement('div');
    badge.id = 'xhs-pipe-badge';
    badge.style.cssText = [
      'position:fixed', 'right:16px', 'bottom:16px', 'z-index:2147483000',
      'font:12px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif',
      'padding:8px 12px', 'border-radius:8px', 'background:rgba(28,26,24,.9)',
      'color:#f5f2ec', 'box-shadow:0 4px 16px rgba(0,0,0,.18)',
      'cursor:pointer', 'user-select:none', 'max-width:280px',
      'transition:opacity .2s', 'opacity:.92'
    ].join(';');
    badge.title = '点击收起/展开';
    badge.addEventListener('click', function () {
      badge.dataset.open = badge.dataset.open === '1' ? '0' : '1';
      render();
    });
    document.body.appendChild(badge);
    return badge;
  }

  function render() {
    if (!ensureBadge()) return;
    var nPending = Object.keys(pending).length;
    var short = badge.dataset.open === '1';

    var head, sub;
    if (!state.running) {
      head = '未在赞过页';
      sub = '打开主页「赞过」标签后自动开始';
    } else if (state.halted) {
      head = '这块之前采过';
      sub = '继续下滑遇到新的会自动收 · 待发 ' + nPending;
    } else {
      head = '采集中';
      sub = '新收 ' + state.added + ' · 待发 ' + nPending + ' · 已入库 ' + state.sent;
    }

    var extra = '';
    if (short) {
      extra = '<div style="margin-top:4px;color:#c9c2b6">' +
        (state.lastError ? '⚠ ' + state.lastError + '<br>' : '') +
        '已处理 ' + Object.keys(processed).length + ' 条<br>' +
        '自动下滑 ' + (state.scrolling ? '进行中 · 第 ' + state.scrolls + ' 屏' : '未开启') + '<br>' +
        '服务 ' + (conn ? '127.0.0.1:' + conn.port : '未连接') +
        '</div>';
    }

    badge.innerHTML =
      '<div style="font-weight:600">' + head + '</div>' +
      '<div style="margin-top:2px;color:#c9c2b6">' + sub + '</div>' + extra;
  }

  /* ---------------------------------------------------------------- 生命周期 */

  function start() {
    if (!isLikesPage()) {
      state.running = false;
      render();
      return;
    }
    if (state.running) return;
    state.running = true;
    state.halted = false;
    state.consecutiveHits = 0;
    render();
    // 进页面先尝试清一次历史积压：上次没连上服务的那批不能一直卡着
    if (Object.keys(pending).length) scheduleFlush(1200);
    scanCards();
  }

  function stop() {
    state.running = false;
    stopScroll('');
    render();
  }

  function onRouteChange() {
    // SPA 切路由不会触发 load，只能轮询比对
    if (location.href === onRouteChange._last) return;
    onRouteChange._last = location.href;
    if (isLikesPage()) start(); else stop();
  }

  /* ---------------------------------------------------------------- 自动下滑 */

  /* 替人滚屏幕是有代价的：正常用户的滚动有停顿、有回看、有鼠标移动，
     匀速定时滚动是最容易被画像的行为。所以这里刻意"不像机器"：
       1. 间隔随机 1.5–3.0s，不是固定 tick
       2. 每屏滚动距离随机，不做整屏跳
       3. 切到后台就降到 3s 一轮（浏览器本来也会节流）
       4. 连续 3 轮高度不增长且已贴底 → 认定到底，自己停，不会无限滚
       5. 你往上滚 = 你想接手 → 立刻停，不跟你抢
     风险仍然存在：这是本项目里最接近"自动浏览"的动作，所以默认关闭，
     由用户对具体一次采集明确开启（菜单命令），不是自动发生的。 */

  var SCROLL_IDLE_LIMIT = 3;
  var SCROLL_MAX_ROUNDS = 600;   // 兜底上限，约等于 2000+ 条，防死循环

  function scrollTick() {
    if (!state.scrolling) return;
    if (!isLikesPage()) { stopScroll('已离开赞过页'); return; }
    var doc = document.documentElement;
    if (document.hidden) { state.scrollTimer = setTimeout(scrollTick, 3000); return; }

    var before = doc.scrollHeight;
    var step = Math.round((window.innerHeight || 800) * (0.6 + Math.random() * 0.5));
    window.scrollBy(0, step);
    state.scrolls++;
    render();

    state.scrollTimer = setTimeout(function () {
      if (!state.scrolling) return;
      // 高度增长说明下面还有内容；不增长且贴底才算到底
      if (doc.scrollHeight > before) state.idleRounds = 0;
      else if (window.scrollY + window.innerHeight >= doc.scrollHeight - 8) state.idleRounds++;
      if (state.idleRounds >= SCROLL_IDLE_LIMIT) { stopScroll('已到底'); return; }
      if (state.scrolls >= SCROLL_MAX_ROUNDS) { stopScroll('已达滑动上限'); return; }
      scrollTick();
    }, 1500 + Math.random() * 1500);
  }

  function startScroll() {
    if (state.scrolling) return;
    if (!isLikesPage()) {
      state.lastError = '请先切到主页的「赞过」标签';
      render();
      return;
    }
    if (!state.running) start();
    state.scrolling = true;
    state.scrolls = 0;
    state.idleRounds = 0;
    state.lastError = '';
    window.addEventListener('wheel', onUserScroll, { passive: true });
    window.addEventListener('touchmove', onUserScroll, { passive: true });
    render();
    scrollTick();
  }

  function onUserScroll(ev) {
    if (!state.scrolling) return;
    // 往下滚是在帮忙，不打断；往上滚才是"我要接手"
    if (ev.type === 'wheel' && (ev.deltaY || 0) >= 0) return;
    stopScroll('你往上滚了，已停');
  }

  function stopScroll(why) {
    var was = state.scrolling;
    state.scrolling = false;
    if (state.scrollTimer) { clearTimeout(state.scrollTimer); state.scrollTimer = 0; }
    window.removeEventListener('wheel', onUserScroll);
    window.removeEventListener('touchmove', onUserScroll);
    if (why && was) state.lastError = '已停：' + why;
    if (was) render();
  }

  /* ---------------------------------------------------------------- 启动 */

  injectMainWorld();

  var mo = null;
  function watchDom() {
    if (mo || !document.body) return;
    mo = new MutationObserver(function () {
      if (!state.running) return;
      // 用户自己滚动加载出新卡片时才扫，脚本不主动触发滚动
      scanCards();
    });
    mo.observe(document.body, { childList: true, subtree: true });
  }

  function boot() {
    watchDom();
    start();
    setInterval(onRouteChange, 1500);
    // 页面关了会丢定时器，但 pending 已落 GM 存储，下次打开继续发
    window.addEventListener('beforeunload', function () { savePending(); });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  GM_registerMenuCommand('▶ 自动下滑采集（从当前位置往下）', function () { startScroll(); });
  GM_registerMenuCommand('■ 停止自动下滑', function () { stopScroll('手动停止'); });
  GM_registerMenuCommand('立即投递待发队列', function () { flush(); });
  GM_registerMenuCommand('重新连接本地服务', function () {
    conn = null;
    store.set('conn', null);
    pair(function (c) { render(); if (c) flush(); });
  });
  GM_registerMenuCommand('查看积压（console）', function () {
    console.log('[xhs-likes] pending', pending);
    console.log('[xhs-likes] processed 数', Object.keys(processed).length);
    console.log('[xhs-likes] conn', conn);
  });
  GM_registerMenuCommand('清空本地 processed（不删服务端数据）', function () {
    if (!confirm('清空本地"已处理"记录？\n\n这只会让脚本重新投递一遍已采过的链接，服务端会返回 skipped，不会重复落盘。')) return;
    processed = {};
    saveProcessed();
    state.halted = false;
    render();
  });
})();
