/* 舆情雷达 SaaS · 内核：API 客户端 / 认证 / 路由 / 布局 / 共享工具。页面注册到 window.Pages。 */
window.Pages = {};
const App = {
  state: { token: localStorage.getItem("radar_token"), user: null, orgs: [], orgId: localStorage.getItem("radar_org"), page: "dashboard" },

  async api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (this.state.token) headers["Authorization"] = "Bearer " + this.state.token;
    if (this.state.orgId) headers["X-Org-Id"] = this.state.orgId;
    const res = await fetch("/api/v1" + path, { ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
    if (res.status === 401) { this.logout(); throw new Error("登录已失效"); }
    if (!res.ok) { let d = "请求失败"; try { const j = await res.json(); d = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch {} throw new Error(d); }
    return res.status === 204 ? null : res.json();
  },
  get(p) { return this.api(p); },
  post(p, body) { return this.api(p, { method: "POST", body }); },
  del(p) { return this.api(p, { method: "DELETE" }); },

  el(t, c, x) { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; },
  toast(m, k) { const t = document.getElementById("toast"); t.textContent = m; t.className = "toast " + (k || ""); t.classList.remove("hidden"); clearTimeout(t._t); t._t = setTimeout(() => t.classList.add("hidden"), 3000); },
  // 弹窗代次：每次开/关都 +1。异步详情（回拉全文、情报证据）在写回前比对代次，
  // 防止「用户已关弹窗却被响应重新弹开」「旧提及覆盖新抽屉」「切空间后写进别的租户」。
  // closeModal 必须清空 body：只 toggle hidden 的话 firstChild 身份守卫会误判「弹窗还是原来那个」。
  modal(node) { const b = document.getElementById("modalBody"); b.innerHTML = ""; b.append(node); this.state._modalGen = (this.state._modalGen || 0) + 1; document.getElementById("modal").classList.remove("hidden"); },
  closeModal() { document.getElementById("modal").classList.add("hidden"); document.getElementById("modalBody").innerHTML = ""; this.state._modalGen = (this.state._modalGen || 0) + 1; },
  navigate(page) { location.hash = page; },

  ctx() { return { api: this.api.bind(this), get: this.get.bind(this), post: this.post.bind(this), del: this.del.bind(this), state: this.state, el: this.el, toast: this.toast.bind(this), modal: this.modal.bind(this), closeModal: this.closeModal.bind(this), navigate: this.navigate.bind(this), refresh: () => this.renderPage() }; },

  // ---- 认证 ----
  renderAuth(tab) {
    // tab 高亮由渲染函数自己负责：从前只有 boot 的 onclick 管高亮，
    // logout() 直接调 renderAuth("login") 就会出现「表单是登录、高亮停在注册」。
    document.querySelectorAll(".atab").forEach(x => x.classList.toggle("active", x.dataset.t === tab));
    const form = document.getElementById("authForm"); form.innerHTML = "";
    const E = this.el;
    // 评委免注册一键入口。**两个入口现在都是真实知乎语料**（每条带真实原帖链接）：
    // 真实语料入口 = 单组织 8 品牌监控的纯快照；全功能演示入口 = 9 个产业空间 + 预置告警/简报/红蓝对抗。
    // 差别只在**产品能力的完整度**，不再是「真实 vs 虚构」。
    const demoWrap = E("div", "judge-entry");
    // 两个一键入口共用一个 in-flight 闸门：真实装载要插 2679 条（首次数秒），
    // 评委很容易顺手点下面那颗。两条 afterAuth 链交错写 token/orgId 会出现
    // 「A 的 Bearer + B 的 X-Org-Id」→ 403 首屏报错，且最终归属由谁后完成决定。
    let entering = false;
    // 闸门必须连 tab 一起锁：只锁两颗评委按钮时，装载途中切 tab 会重建整块表单、
    // 生成一份新的 entering=false 闭包，旧 in-flight 仍会跑完 afterAuth → 两条链交错写 token/orgId。
    const gate = (on) => {
      entering = on; realBtn.disabled = on; demoBtn.disabled = on;
      document.querySelectorAll(".atab").forEach(x => { x.disabled = on; x.style.pointerEvents = on ? "none" : ""; });
    };
    // 条数不写死在按钮上：语料重建后会漂，一律用接口返回的 corpus_total 现报。
    const DEMO_LABEL = "⚡ 全功能演示 · 9 大产业空间（真实知乎语料 + 预置告警 / 简报 / 红蓝对抗）";
    const demoBtn = E("button", "btn sec block", DEMO_LABEL);
    const demoErr = E("div", "auth-err");
    demoBtn.onclick = async () => {
      if (entering) return;
      gate(true); demoBtn.textContent = "正在创建 9 大产业空间…";
      try {
        // 同一浏览器复用同一沙盒 → 重复点击幂等；不同评委仍是互相隔离的独立沙盒
        let sb = localStorage.getItem("radar_sandbox");
        if (!sb || !/^[a-f0-9]{8,32}$/.test(sb)) {
          sb = Array.from(crypto.getRandomValues(new Uint8Array(8))).map(b => b.toString(16).padStart(2, "0")).join("");
          localStorage.setItem("radar_sandbox", sb);
        }
        const r = await this.post("/auth/demo-login?sandbox=" + sb);
        this.state.orgId = String(r.org_id); localStorage.setItem("radar_org", r.org_id);
        this.state.spaces = r.spaces || [];
        await this.afterAuth(r); this.navigate("dashboard");
        // corpus_total 是混合口径（已灌空间 DB 实数 + 未灌空间随包语料计数），恒为真实总量；
        // lazy=true 时只有首屏空间落了库，必须如实说明「其余按需装载」，不能让评委以为 9 空间都已入库
        const lazyNote = r.lazy ? " · 其余空间首次访问即时装载" : "";
        this.toast(`已装载 ${r.orgs.length} 个产业空间 · ${r.corpus_total} 条真实知乎讨论${lazyNote}`, "ok");
      }
      catch (e) { demoErr.textContent = e.message; gate(false); demoBtn.textContent = DEMO_LABEL; }
    };
    // 真实采集入口（C 位）：与离线演示智库严格分库，每条都有真实知乎链接与真实赞同
    const REAL_LABEL = "🌐 评委一键体验 · 真实语料（知乎官方接口采集 · 条条真实原帖链接）";
    const realBtn = E("button", "btn block judge-btn", REAL_LABEL);
    const realErr = E("div", "auth-err");
    realBtn.onclick = async () => {
      if (entering) return;
      gate(true); realBtn.textContent = "正在装载真实采集语料…";
      try {
        let sb = localStorage.getItem("radar_real_sandbox_v2");
        if (!sb || !/^[a-f0-9]{8,32}$/.test(sb)) {
          sb = Array.from(crypto.getRandomValues(new Uint8Array(8))).map(b => b.toString(16).padStart(2, "0")).join("");
          localStorage.setItem("radar_real_sandbox_v2", sb);
        }
        const r = await this.post("/auth/real-login?sandbox=" + sb);
        this.state.orgId = String(r.org_id); localStorage.setItem("radar_org", r.org_id);
        await this.afterAuth(r); this.navigate("mentions");
        // 一律用 **DB 派生** 的 db_stats：stats 来自随包 JSON，与库内实数在语料重建后可能不等，
        // 拿 JSON 的分子除 DB 的分母会显示「真实链接 2679/3000」这种假暗示缺链接。
        const s = r.db_stats || r.stats || {};
        this.toast(`已装载 ${r.corpus_total} 条真实采集内容 · ${s.deep || 0} 条 ≥1000 字 · 真实链接 ${s.real_url || 0}/${r.corpus_total}`, "ok");
      }
      catch (e) { realErr.textContent = e.message; gate(false); realBtn.textContent = REAL_LABEL; }
    };
    // 顺序即优先级：真实语料快照在 C 位，全功能演示次级。
    // 首屏不再摆一整块密集小字免责声明——那读起来像合规页，不像商业产品。
    // 但诚实性不删：常驻一行说清最要紧的两件事（内容真实 / 标签是模型判定），
    // 三处字段级边界收进展开。它们在各自页面本来就有徽标与「未返回」标注，
    // 首屏再全文重复一遍是冗余，不是诚实。
    const boundary = E("div", "judge-note");
    boundary.append(E("div", "judge-note-lead",
      "内容为知乎官方开放接口采集的真实历史快照，每条带真实原帖链接；情感 / 风险 / 真实性徽标为大模型判定，非知乎官方标记。"));
    const bMore = E("button", "judge-note-toggle", "两个入口的差别与三处数据边界 ▾");
    bMore.type = "button";
    const bDetail = E("div", "judge-note-detail hidden",
      "两个入口的内容都是知乎官方开放接口采集的真实历史快照，每条带真实原帖链接；" +
      "品牌长文另带接口返回的真实赞同，热榜观点的赞同数接口未返回（见下方边界②）。" +
      "「真实语料」= 单组织 8 个品牌监控的纯快照，不含预置告警/简报；" +
      "「全功能演示」= 同一份真实语料拆成 9 个产业空间，另带预置告警、决策简报与红蓝对抗，便于一次看全产品能力。" +
      "如实说明三处边界：热榜是 30 条真实官方榜单，接口未返回热度与极化度，界面标「未返回」；" +
      "热榜观点是接口提供的回答摘要（非全文），未返回作者与赞同数；" +
      "预置简报正文是模板草稿、不是大模型输出，情感/风险/真实性徽标均为大模型判定，非知乎官方标记。");
    bMore.onclick = () => {
      const closed = bDetail.classList.toggle("hidden");
      bMore.textContent = closed ? "两个入口的差别与三处数据边界 ▾" : "收起数据边界 ▴";
    };
    boundary.append(bMore, bDetail);
    demoWrap.append(realBtn, realErr, demoBtn, demoErr, boundary,
                    E("div", "judge-div", "— 或用账号登录 / 注册 —"));
    form.append(demoWrap);
    if (tab === "login") {
      const email = E("input", "inp"); email.type = "email"; email.placeholder = "邮箱";
      const pw = E("input", "inp"); pw.type = "password"; pw.placeholder = "密码";
      const err = E("div", "auth-err");
      const btn = E("button", "btn block", "登录");
      // afterAuth 是 async（内部 await loadMe）。不 await 的话它一旦 reject 就逃出 try/catch，
      // err 永远空白，用户看到「点了没反应」。busy 锁防连点发多条 login。
      btn.onclick = async () => {
        if (btn.disabled) return;
        btn.disabled = true; const t0 = btn.textContent; btn.textContent = "登录中…"; err.textContent = "";
        try { const r = await this.post("/auth/login", { email: email.value, password: pw.value }); await this.afterAuth(r); }
        catch (e) { err.textContent = e.message; btn.disabled = false; btn.textContent = t0; }
      };
      form.append(E("label", "fl", "邮箱"), email, E("label", "fl", "密码"), pw, btn, err);
      // isComposing：中文输入法选词的回车不是提交，否则会打出半截密码就发请求。
      const enter = e => { if (e.key === "Enter" && !e.isComposing) btn.click(); };
      pw.addEventListener("keydown", enter); email.addEventListener("keydown", enter);
    } else {
      const name = E("input", "inp"); name.placeholder = "你的名字";
      const org = E("input", "inp"); org.placeholder = "团队/品牌名称";
      const email = E("input", "inp"); email.type = "email"; email.placeholder = "邮箱";
      const pw = E("input", "inp"); pw.type = "password"; pw.placeholder = "密码（至少6位）";
      const err = E("div", "auth-err");
      const btn = E("button", "btn block", "注册并开始");
      btn.onclick = async () => {
        if (btn.disabled) return;
        btn.disabled = true; const t0 = btn.textContent; btn.textContent = "注册中…"; err.textContent = "";
        try { const r = await this.post("/auth/register", { email: email.value, password: pw.value, name: name.value, org_name: org.value || "我的团队" }); await this.afterAuth({ ...r, orgs: [{ id: r.org_id }] }); }
        catch (e) { err.textContent = e.message; btn.disabled = false; btn.textContent = t0; }
      };
      form.append(E("label", "fl", "名字"), name, E("label", "fl", "团队/品牌"), org, E("label", "fl", "邮箱"), email, E("label", "fl", "密码"), pw, btn, err);
      // 注册表单从前一个 Enter 监听都没有，移动端软键盘「前往」按下去毫无反应。
      const enter = e => { if (e.key === "Enter" && !e.isComposing) btn.click(); };
      [name, org, email, pw].forEach(i => i.addEventListener("keydown", enter));
    }
    if (this.state.zhihuOAuth) {
      const div = E("div"); div.style.cssText = "margin-top:16px;text-align:center";
      div.append(E("div", "sub", "— 或 —"));
      const zb = E("button", "btn sec block", "🔵 知乎账号一键登录"); zb.style.marginTop = "8px"; zb.onclick = () => location.href = "/api/v1/auth/zhihu/login";
      div.append(zb); form.append(div);
    }
  },
  async afterAuth(r) {
    this.state.token = r.token; localStorage.setItem("radar_token", r.token);
    await this.loadMe();
    if (!this.state.orgId && this.state.orgs[0]) this.setOrg(this.state.orgs[0].id);
    this.showApp();
  },
  async loadMe() {
    const me = await this.get("/auth/me");
    this.state.user = me; this.state.orgs = me.orgs;
    if (!this.state.orgId || !me.orgs.find(o => o.id == this.state.orgId)) this.state.orgId = me.orgs[0] ? String(me.orgs[0].id) : null;
    if (this.state.orgId) localStorage.setItem("radar_org", this.state.orgId);
  },
  setOrg(id) { this.state.orgId = String(id); localStorage.setItem("radar_org", id); this.renderPage(); this.refreshBadges(); if (window.Copilot) window.Copilot.mount(this.ctx()); },
  logout() { this.state.token = null; this.state.user = null; this.state.orgId = null; localStorage.removeItem("radar_token"); localStorage.removeItem("radar_org"); if (location.hash) history.replaceState({}, "", location.pathname); if (window.Copilot) window.Copilot.close(); const cr = document.querySelector(".cp-root"); if (cr) cr.style.display = "none"; document.getElementById("appView").classList.add("hidden"); document.getElementById("authView").classList.remove("hidden"); this.renderAuth("login"); },

  // ---- 布局 / 路由 ----
  showApp() {
    document.getElementById("authView").classList.add("hidden");
    document.getElementById("appView").classList.remove("hidden");
    const sw = document.getElementById("orgSwitch"); sw.innerHTML = "";
    const sel = this.el("select");
    this.state.orgs.forEach(o => { const op = this.el("option", null, o.name.includes("（演示）") ? o.name : o.name + " · " + o.plan); op.value = o.id; if (o.id == this.state.orgId) op.selected = true; sel.append(op); });
    sel.onchange = () => this.setOrg(sel.value); sw.append(sel);
    // 侧栏窄，邮箱被 CSS 省略号截断；title 让悬浮时能看到完整邮箱（不撑破侧栏）
    const ub = document.getElementById("userBox");
    ub.textContent = this.state.user.name + " (" + this.state.user.email + ")";
    ub.title = this.state.user.name + " · " + this.state.user.email;
    document.querySelectorAll(".nav-item").forEach(n => n.onclick = () => this.navigate(n.dataset.page));
    if (window.Copilot) window.Copilot.mount(this.ctx());   // 情报副驾驶常驻抽屉（幂等）
    const cr = document.querySelector(".cp-root"); if (cr) cr.style.display = "";
    this.route(); this.refreshBadges();
  },
  async refreshBadges() {
    const oid = this.state.orgId;   // 慢响应回来时若已切租户，丢弃旧租户的角标
    try { const d = await this.get("/dashboard"); if (this.state.orgId !== oid) return; const b = document.getElementById("alertBadge"); if (d.open_alerts > 0) { b.textContent = d.open_alerts; b.classList.remove("hidden"); } else b.classList.add("hidden"); } catch {}
  },
  route() {
    const page = (location.hash || "#dashboard").slice(1);
    this.state.page = page;
    document.querySelectorAll(".nav-item").forEach(n => n.classList.toggle("active", n.dataset.page === page));
    this.renderPage();
  },
  async renderPage() {
    const host = document.getElementById("page");
    const gen = this.state._gen = (this.state._gen || 0) + 1;   // 页面代次：切页后旧轮询/旧响应自行终止
    const p = Pages[this.state.page];
    if (!p) { host.innerHTML = "<div class='empty'>页面不存在</div>"; return; }
    host.innerHTML = ""; host.append(this.el("div", "spinner"), this.el("div", "sub", "正在载入页面…"));
    try { await p.render(host, this.ctx()); }
    catch (e) {
      if (this.state._gen !== gen) return;   // 旧页面的失败不覆盖新页面
      host.innerHTML = "";
      const box = this.el("div", "err-box");
      box.append(this.el("div", "err-box-t", "⚠ 加载失败"));
      box.append(this.el("div", "err-box-m", e.message));
      const retry = this.el("button", "btn sec sm", "重试");
      retry.onclick = () => this.renderPage();
      box.append(retry); host.append(box);
    }
  },

  async boot() {
    const hp = new URLSearchParams(location.hash.replace(/^#/, ""));
    if (hp.get("zh_token")) { this.state.token = hp.get("zh_token"); localStorage.setItem("radar_token", this.state.token); history.replaceState({}, "", "/"); }
    try { const z = await this.api("/auth/zhihu/enabled"); this.state.zhihuOAuth = z.enabled; } catch {}
    try { const h = await fetch("/api/health").then(r => r.json()); this.state.health = { llm: !!h.llm, zhihu: !!h.zhihu }; } catch {}
    document.querySelectorAll(".atab").forEach(t => t.onclick = () => this.renderAuth(t.dataset.t));
    document.getElementById("logoutBtn").onclick = () => this.logout();
    document.getElementById("modal").onclick = (e) => { if (e.target.id === "modal") this.closeModal(); };
    // 弹窗必须有三条退出路径：✕ / Esc / 点遮罩。从前只有遮罩，且没有任何可见提示，
    // 异步详情失败停在 spinner 时用户被困住（openQuestion 的 catch 只 toast 不关窗）。
    const mx = document.getElementById("modalX"); if (mx) mx.onclick = () => this.closeModal();
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      if (!document.getElementById("modal").classList.contains("hidden")) this.closeModal();
    });
    window.addEventListener("hashchange", () => { if (this.state.token) this.route(); });
    if (this.state.token) {
      try { await this.loadMe(); this.showApp(); return; } catch { this.logout(); }
    }
    document.getElementById("authView").classList.remove("hidden");
    this.renderAuth("login");
  },
};
window.App = App;