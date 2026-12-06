"""公网评委视角验收（对应 docs/公网上线手册.md §三 的 8 项）。

用法：.\\.venv\\Scripts\\python.exe scripts/verify_public.py --base https://<域名> [--json 证据输出路径]

设计原则：
- **只打公网 HTTP**，不 import 后端、不读 .env、不碰本地库 —— 验的就是评委真实拿到的东西。
- 每项都输出 PASS/FAIL 与**实测数字**，不做「应该没问题」的推断。
- 第 7 项（375px 零溢出）与第 8 项的「两个不同出口 IP」需要浏览器/第二张网，脚本如实标 SKIP，
  **绝不把 SKIP 记成 PASS**。
"""
import argparse
import concurrent.futures as cf
import json
import sys
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


class Client:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def req(self, path, method="GET", body=None, token=None, timeout=90, tries=3):
        """网络层异常（连不上/超时，status=-1）有界重试；**HTTP 状态码一律不重试**。

        本机出口偶发 WinError 10060，会把一次正常的 200/400 记成 FAIL（实测两次分别
        命中 /styles.css 与 /hot-radar?demo=true）。重试只针对「压根没拿到响应」，
        不掩盖任何服务端返回。本脚本的 POST 都是演示/拒绝路径，重复执行无副作用。
        """
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        last = None
        for attempt in range(max(1, tries)):
            r = urllib.request.Request(url, data=data, method=method)
            r.add_header("User-Agent", "RadarPublicVerify/1.0")
            if data:
                r.add_header("Content-Type", "application/json")
            if token:
                r.add_header("Authorization", "Bearer " + token)
            t0 = time.time()
            try:
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    raw = resp.read()
                    return resp.status, raw, round(time.time() - t0, 2)
            except urllib.error.HTTPError as e:
                return e.code, e.read(), round(time.time() - t0, 2)
            except Exception as e:
                last = (-1, (type(e).__name__ + ": " + str(e)).encode(), round(time.time() - t0, 2))
                if attempt + 1 < tries:
                    time.sleep(3)
        return last

    def j(self, path, **kw):
        s, raw, dt = self.req(path, **kw)
        try:
            return s, json.loads(raw.decode("utf-8")), dt
        except Exception:
            return s, {"_raw": raw[:200].decode("utf-8", "ignore")}, dt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--json", dest="out")
    a = ap.parse_args()
    c = Client(a.base)
    results = []

    def rec(no, name, ok, detail):
        results.append({"no": no, "name": name,
                        "status": "PASS" if ok is True else ("SKIP" if ok is None else "FAIL"),
                        "detail": detail})
        mark = "✓" if ok is True else ("—" if ok is None else "✗")
        print(f"{mark} [{no}] {name}: {detail}")

    # 1 首页直开
    s, raw, dt = c.req("/")
    html = raw.decode("utf-8", "ignore")
    ok = s == 200 and "<title>" in html and "舆情雷达" in html
    rec(1, "首页直开（非下载/非证书错/非登录墙）", ok, f"HTTP {s}, {len(raw)}B, {dt}s, 含标题={'舆情雷达' in html}")

    # 静态资源
    assets = {}
    for p in ("/styles.css", "/app.js", "/pages.js", "/intel.js", "/copilot.js", "/intel.css", "/copilot.css"):
        st, raw, d = c.req(p)
        assets[p] = st if st == 200 else f"{st} {raw[:110].decode('utf-8','ignore')}"
    rec("1b", "7 个静态资源全 200", all(v == 200 for v in assets.values()), json.dumps(assets, ensure_ascii=False))

    # 2 演示一键进入：期望条数同样**从随包语料现读**。
    # demo-login 只灌 slug 对应的单个空间（首屏恒为 dji），所以期望值是「该空间 entries 数」。
    # V24 换源后落库走真实语料，期望值必须读 real_corpus.json；读不到才回退虚构档案。
    # 写死 300 曾在语料重建后把正常升级判成 FAIL（第 3 项已吃过这个教训）。
    want_demo = None
    _first = {}
    try:
        import pathlib
        _saas = pathlib.Path(__file__).resolve().parent.parent / "backend" / "saas"
        sc = {}
        for _name in ("real_corpus.json", "seed_corpus.json"):
            try:
                sc = json.loads((_saas / _name).read_text(encoding="utf-8"))
            except Exception:
                continue
            if sc.get("spaces"):
                break
        sp = sc.get("spaces") or {}
        _first = sp.get("dji") or {}
        want_demo = len(_first.get("entries") or []) or None
        if want_demo is None:
            counts = [len(v.get("entries") if isinstance(v, dict) else v)
                      for v in sp.values() if isinstance(v, (dict, list))]
            counts = [n for n in counts if n]
            want_demo = max(set(counts), key=counts.count) if counts else None
    except Exception:
        pass
    s, d, dt = c.j("/api/v1/auth/demo-login", method="POST", body={})
    dtok = d.get("token")
    demo_total = None
    if dtok:
        s2, m, _ = c.j("/api/v1/mentions?limit=1", token=dtok)
        demo_total = m.get("total")
    rec(2, "全功能演示一键进入 → 首屏产业空间（真实语料）",
        s == 200 and bool(dtok) and (demo_total == want_demo if want_demo else (demo_total or 0) > 0),
        f"HTTP {s}, {dt}s, mentions.total={demo_total}, corpus_total={d.get('corpus_total')}"
        + ("" if s == 200 else " | err=" + str(d.get("_raw", ""))[:160]))

    # 3 真实语料入口：期望条数**从随包语料现读**，不写死。
    # （写死 864 曾在语料重建到 2679 后把一次正常升级判成 FAIL —— 断言应跟着契约走，不是跟着某次快照走。）
    want_total = None
    try:
        import pathlib
        rc = json.loads((pathlib.Path(__file__).resolve().parent.parent
                         / "backend" / "saas" / "real_corpus.json").read_text(encoding="utf-8"))
        want_total = rc.get("total")
    except Exception:
        pass
    s, d, dt = c.j("/api/v1/auth/real-login", method="POST", body={})
    rtok = d.get("token")
    real_total, real_urls, real_flag = None, 0, None
    if rtok:
        s2, m, _ = c.j("/api/v1/mentions?limit=100&sort=upvotes", token=rtok)
        real_total = m.get("total")
        items = m.get("items", [])
        real_urls = sum(1 for x in items
                        if str(x.get("url") or "").startswith(("https://www.zhihu.com/", "https://zhuanlan.zhihu.com/")))
        real_flag = m.get("demo_total")
    ok3 = (s == 200 and real_total and real_total > 0 and real_urls > 0 and real_flag == 0
           and (want_total is None or real_total == want_total))
    rec(3, "真实语料体验 → 条数与随包语料一致且带真实链接", ok3,
        f"HTTP {s}, {dt}s, total={real_total}（随包语料 {want_total}）, 首页100条中真实链接={real_urls}, demo_total={real_flag}")

    # 4 只看高质量：期望值**从随包语料现算**，不假设「一定是真子集」。
    #   真实语料入库门槛本身就是 ≥500 字且有互动，所以首屏空间可能全部 quality_pass=True，
    #   此时 q_total == demo_total 是**正确**结果，旧断言 `0 < q_total < demo_total` 会误判 FAIL。
    #   改成逐条复算：筛选后的条数必须等于语料里 quality_pass 的条数（筛选真的生效，且口径可复算）。
    q_total, want_q = None, None
    if dtok:
        s2, m, _ = c.j("/api/v1/mentions?limit=1&quality_only=true", token=dtok)
        q_total = m.get("total")
    try:
        want_q = sum(1 for e in (_first.get("entries") or []) if e.get("quality_pass"))
    except Exception:
        want_q = None
    ok4 = (q_total is not None and demo_total is not None and 0 < q_total <= demo_total
           and (not want_q or q_total == want_q))
    rec(4, "「只看高质量」筛选生效（条数与语料 quality_pass 逐条一致）", ok4,
        f"首屏空间 {demo_total} → {q_total}（语料 quality_pass={want_q}）")

    # 5 热榜广场：V24 换源后**演示组织的热榜也是真实官方榜单**。
    #   契约反转为「必须全真实、条条带真实链接、热度/极化度为 null 而非补 0」；
    #   仍保留反向守卫：一条 is_demo 都不许有（虚构话题绝不能混进标着真实的广场）。
    hot_detail, hot_ok = "未取到", False
    if dtok:
        s2, h, _ = c.j("/api/v1/hot-topics?limit=100", token=dtok)
        rows = h.get("items") or []
        n_demo = sum(1 for r in rows if r.get("is_demo") is True)
        n_url = sum(1 for r in rows if r.get("url"))
        n_null = sum(1 for r in rows if r.get("heat") is None and r.get("polarization") is None)
        notice = h.get("notice") or ""
        # 断言 notice 的**实质**，不要钉营销措辞。从前判 `"真实采集" in notice`，
        # 产品文案改成「真实热榜语料：…hot_list 官方接口…」后这条就误报 FAIL：
        # 零虚构 / 条条真实链接 / 缺失字段 null 三项实质全对，只有四个字对不上。
        # 改钉两个结构性事实：官方接口标识 hot_list（稳定标识符，不随文案改写漂移）
        # 与降级声明「未返回」。措辞可以改，这两件事不许消失。
        notice_ok = ("hot_list" in notice and "未返回" in notice)
        hot_ok = (s2 == 200 and rows and n_demo == 0 and n_url == len(rows)
                  and n_null == len(rows) and notice_ok)
        hot_detail = (f"HTTP {s2}, {len(rows)} 条, is_demo={n_demo}, 带url={n_url}, "
                      f"热度/极化度均为null={n_null}, seeded_demo={h.get('seeded_demo')}, "
                      f"notice含hot_list+未返回={notice_ok}, notice={notice[:40]}…")
    rec(5, "演示组织热榜也是真实官方榜单（零虚构、条条真实链接、缺失字段为 null）", hot_ok, hot_detail)
    # 5b 真实热榜的缺失字段降级：hot_list 不返回 heat/polarization，
    #    必须是 null 而不是补 0（前端据此印「热度未提供 / 极化度未知」）。
    if rtok:
        s_b, h_b, _ = c.j("/api/v1/hot-topics?limit=100", token=rtok)
        rows_b = [x for x in (h_b.get("items") or []) if x.get("is_demo") is False]
        # 本检查排在 5c 的 refresh 之前，库可能还没拉过；自己先拉一次，别因顺序而 SKIP。
        if h_b.get("zhihu_configured") and not rows_b:
            c.j("/api/v1/hot-topics/refresh", method="POST", body={}, token=rtok)
            s_b, h_b, _ = c.j("/api/v1/hot-topics?limit=100", token=rtok)
            rows_b = [x for x in (h_b.get("items") or []) if x.get("is_demo") is False]
        if h_b.get("zhihu_configured") and rows_b:
            n_null = sum(1 for x in rows_b if x.get("heat") is None)
            rec("5b", "真实热榜缺失字段为 null 而非补 0", s_b == 200 and n_null > 0,
                f"{len(rows_b)} 条真实热榜中 heat=null 的 {n_null} 条（接口未返回，前端印「热度未提供」）")
        else:
            rec("5b", "真实热榜「热度未提供/极化度未知」降级路径", None,
                "本部署未配 ZHIHU_ACCESS_SECRET 或暂无真实热榜，无法触发，未验证")
    else:
        rec("5b", "真实热榜「热度未提供/极化度未知」降级路径", None, "未取到真实语料会话，未验证")

    # 5c 真实组织热榜：**按部署是否配了知乎密钥分两种正确态**，绝不放宽。
    #   无密钥 → 必须空态 + 「不注入演示话题」说明（V16 起不再往真实空间灌虚构）。
    #   有密钥 → 必须能拉到**真实**榜单：条条 is_demo=False 且带真实 zhihu 链接，零虚构。
    rh_detail, rh_ok = "未取到", False
    zhihu_on = False
    if rtok:
        s2, h, _ = c.j("/api/v1/hot-topics?limit=100", token=rtok)
        rows = h.get("items") or []
        notice = h.get("notice") or ""
        zhihu_on = bool(h.get("zhihu_configured"))
        if zhihu_on:
            st_r, hr, _ = c.j("/api/v1/hot-topics/refresh", method="POST", body={}, token=rtok)
            s2, h, _ = c.j("/api/v1/hot-topics?limit=100", token=rtok)
            rows = h.get("items") or []
            n_real = sum(1 for x in rows if x.get("is_demo") is False)
            n_url = sum(1 for x in rows if "zhihu.com" in str(x.get("url") or ""))
            rh_ok = (st_r == 200 and s2 == 200 and len(rows) > 0
                     and n_real == len(rows) and n_url == len(rows)
                     and h.get("seeded_demo") is False)
            rh_detail = (f"已配知乎密钥：refresh HTTP {st_r}，拉到 {len(rows)} 条，"
                         f"真实 {n_real}/{len(rows)}，真实链接 {n_url}/{len(rows)}，零虚构")
        else:
            rh_ok = (s2 == 200 and h.get("total") == 0 and not rows
                     and h.get("seeded_demo") is False and "不注入演示话题" in notice)
            rh_detail = f"无密钥：HTTP {s2}, total={h.get('total')}, seeded_demo={h.get('seeded_demo')}, notice={notice[:36]}…"
    rec("5c", "真实组织热榜：有密钥必为真实榜单 / 无密钥必为空态（都不许虚构）", rh_ok, rh_detail)

    # 5d 三条写入口：真实空间必须拒绝任何虚构注入。
    # 只验 GET 不够 —— 空态 notice 恰好把评委指向「刷新热榜」这颗按钮。
    guard = {}
    if rtok:
        st, hd, _ = c.j("/api/v1/hot-topics/refresh", method="POST", body={}, token=rtok)
        guard["hot-refresh"] = {"http": st, "real_org": hd.get("real_org"), "count": hd.get("count"),
                                "demo": hd.get("demo")}
        st2, h2, _ = c.j("/api/v1/hot-topics?limit=100", token=rtok)
        rows2 = h2.get("items") or []
        guard["hot-after"] = h2.get("total")
        guard["hot-after-demo"] = sum(1 for x in rows2 if x.get("is_demo"))
        st, mm, _ = c.j("/api/v1/monitors", token=rtok)
        rows = mm.get("items") if isinstance(mm, dict) else mm
        mid = rows[0]["id"] if rows else None
        if mid:
            st, rd, _ = c.j(f"/api/v1/monitors/{mid}/run?demo=true", method="POST", body={}, token=rtok)
            guard["monitor-run-demo"] = st
        st, rd, _ = c.j("/api/v1/hot-radar?demo=true", method="POST", body={}, token=rtok)
        guard["hot-radar-demo"] = st
        # 两种部署共同的硬线：两条演示写入口必须 400，且热榜里**一条虚构都不许有**。
        base_ok = (guard.get("monitor-run-demo") == 400 and guard["hot-radar-demo"] == 400
                   and guard["hot-after-demo"] == 0)
        if zhihu_on:
            ok5d = base_ok and guard["hot-refresh"]["http"] == 200 and not guard["hot-refresh"]["demo"]
        else:
            ok5d = (base_ok and guard["hot-refresh"]["http"] == 200
                    and guard["hot-refresh"]["real_org"] is True
                    and guard["hot-refresh"]["count"] == 0 and guard["hot-after"] == 0)
    else:
        ok5d = False
    rec("5d", "真实空间三条写入口全部拒绝虚构注入（热榜零 is_demo）", ok5d, json.dumps(guard, ensure_ascii=False))

    # 6 AI 按钮无密钥优雅降级：真实路径必须 4xx + 点名缺哪个密钥；演示路径必须 200 有内容
    ai, demo_ai = {}, {}
    if dtok:
        for name, path, method, body in [
            ("副驾驶", "/api/v1/copilot/ask", "POST", {"question": "这个品牌最近口碑怎么样？"}),
            ("机会雷达", "/api/v1/opportunity-radar", "POST", {}),
            ("红蓝对抗", "/api/v1/pr-redteam", "POST", {"draft": "我们的产品质量领先行业。"}),
            ("作战卡", "/api/v1/intelligence/battlecard", "GET", None),
        ]:
            st, dd, secs = c.j(path, method=method, body=body, token=dtok)
            ai[name] = {"http": st, "s": secs, "detail": str(dd.get("detail", ""))[:48]} if st >= 400 else {"http": st, "s": secs}
        for name, path, body in [
            ("机会雷达-演示", "/api/v1/opportunity-radar?demo=true", {}),
            ("红蓝对抗-演示", "/api/v1/pr-redteam", {"demo": True}),
        ]:
            st, dd, secs = c.j(path, method="POST", body=body, token=dtok)
            demo_ai[name] = {"http": st, "ok": bool(dd.get("ok")), "s": secs}
        ok6 = (all(v["http"] < 500 for v in ai.values())
               and all(v["http"] == 200 and v["ok"] for v in demo_ai.values()))
    else:
        ok6 = False
    rec(6, "AI 无密钥优雅降级（无 5xx，4xx 点名缺密钥）+ 演示路径 200", ok6,
        json.dumps({"真实路径": ai, "演示路径": demo_ai}, ensure_ascii=False))

    # 8 并发一键体验（同出口 IP，只能证并发不 429；跨 IP 分桶需第二张网）
    def one(i):
        st, dd, secs = c.j("/api/v1/auth/demo-login", method="POST", body={})
        return st
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        codes = list(ex.map(one, range(2)))
    rec(8, "两个会话同时一键体验都能进", all(x == 200 for x in codes), f"HTTP {codes}")
    rec("8b", "跨出口 IP 限流分桶（需手机流量/第二网络）", None, "脚本单机无法造第二个出口 IP，未验证")

    # 7 移动端
    rec(7, "375px 零水平溢出（浏览器实测，见下）", None,
        "本脚本不覆盖。已用浏览器对**同一份 deploy_staging 字节**在 375×812 对**全部 12 个页面**逐页实测"
        "（2026-12-06 V22）：documentElement.scrollWidth - clientWidth == 0，12/12 页零横向溢出。"
        "此前只测过落地页与提及明细页，本轮扩到 redteam/dashboard/hothub/opportunity/monitors/mentions/"
        "alerts/dive/reports/billing/settings/intel 全量。公网 URL 本身未做浏览器视口实测。")

    # 9 稳定性抽检：连续 3 轮 × 8 个入口，捕捉瞬时连接失败与慢请求
    paths = ["/", "/styles.css", "/app.js", "/pages.js", "/intel.js", "/copilot.js", "/intel.css", "/copilot.css"]
    bad, slow, n = [], [], 0
    for rnd in range(3):
        for p in paths:
            st, raw, secs = c.req(p)
            n += 1
            if st != 200:
                bad.append(f"{p}={st}:{raw[:80].decode('utf-8','ignore')}")
            if secs > 3:
                slow.append(f"{p}={secs}s")
    rec(9, "稳定性抽检 24 次请求", not bad,
        f"{n} 次请求，失败 {len(bad)}，>3s 慢请求 {len(slow)}"
        + ("；失败明细 " + "; ".join(bad[:4]) if bad else "")
        + ("；慢 " + ",".join(slow[:4]) if slow else ""))

    # 10 官方要求的固定测试账号：冷启动后仍必须能用公布的口令登录
    J_EMAIL, J_PW = "judge+cafe0001@brandradar.demo", "Radar2026Judge"
    st, jd, secs = c.j("/api/v1/auth/login", method="POST", body={"email": J_EMAIL, "password": J_PW})
    jtok = jd.get("token")
    jtotal = None
    if jtok:
        _, jm, _ = c.j("/api/v1/mentions?limit=1", token=jtok)
        jtotal = jm.get("total")
    rec(10, "公布测试账号可登录且有语料",
        st == 200 and bool(jtok) and (jtotal or 0) >= (want_demo or 1),
        f"HTTP {st}, {secs}s, mentions.total={jtotal}"
        + ("" if st == 200 else " | " + str(jd.get("detail", jd.get("_raw", "")))[:80]))

    # 11 危机事件必须是「同品牌、有界时间窗、多帖」的事件，不是跨年跨品牌的大杂烩
    ev_detail, ev_ok = "未取到", False
    if rtok:
        st, ed, _ = c.j("/api/v1/intelligence/events", token=rtok)
        evs = ed.get("events") or []
        autos = [e for e in evs if str(e.get("key", "")).startswith("evt_auto_")]
        bad_brand = [e["key"] for e in autos if (e.get("brand_count") or 0) > 1]
        bad_span = [e["key"] for e in autos if (e.get("span_days") or 0) > 90]
        singles = [e["key"] for e in evs if (e.get("mention_count") or 0) < 2]
        ev_ok = (st == 200 and evs and not bad_brand and not bad_span and not singles)
        ev_detail = (f"HTTP {st}, 簇 {ed.get('total_events')} / 多帖 {ed.get('multi_mention_events')}, "
                     f"展示 {len(evs)}, 跨品牌 {len(bad_brand)}, 超90天 {len(bad_span)}, 单条上榜 {len(singles)}, "
                     f"覆盖 {ed.get('covered_ratio')}")
    rec(11, "危机事件同品牌 + ≤90 天窗 + 只收多帖事件", ev_ok, ev_detail)

    fails = [r for r in results if r["status"] == "FAIL"]
    print(f"\n合计 {len(results)} 项：PASS {sum(1 for r in results if r['status']=='PASS')} / "
          f"FAIL {len(fails)} / SKIP {sum(1 for r in results if r['status']=='SKIP')}")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"base": a.base, "results": results}, f, ensure_ascii=False, indent=2)
        print("证据已写入", a.out)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()