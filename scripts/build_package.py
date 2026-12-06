"""生成干净提交包 ZIP：仅 SaaS 产品代码 + 交付文档，排除密钥/venv/DB/缓存/早期原型。
运行：python scripts/build_package.py
"""
import sys
import zipfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "舆情雷达_提交包.zip"
TOP = "舆情雷达"

# 显式白名单（相对项目根）
INCLUDE = [
    "backend/__init__.py", "backend/llm.py", "backend/zhihu_api.py",
    "backend/requirements.txt", "backend/.env.example",
    "backend/saas/seed_corpus.json",
    # V13 真实采集语料（官方接口，真实知乎链接）——「真实语料体验」入口的随包数据
    "backend/saas/real_corpus.json",
    "backend/saas/real_hot.json",      # 随包真实热榜；漏打包 → 线上热榜静默回退虚构
    "webapp/index.html", "webapp/styles.css", "webapp/app.js", "webapp/pages.js",
    "webapp/intel.js", "webapp/intel.css", "webapp/copilot.js", "webapp/copilot.css",
    "tests/__init__.py", "tests/conftest.py", "tests/test_saas.py",
    "tests/test_quality.py", "tests/test_v13_real_data.py", "tests/test_v13_filters.py",
    "tests/test_v13_real_corpus.py", "tests/test_v13_evidence.py",
    "tests/test_v14_deploy.py", "tests/test_v14_provenance.py", "tests/test_v15_judge_account.py",
    "tests/test_v16_real_primary.py",
    "tests/test_v17_channel_integrity.py",
    "tests/test_v18_deploy_scaling.py",
    "tests/test_v19_provenance_honesty.py",
    "tests/test_v20_judge_plan_budget.py",
    "tests/test_v21_ui_completeness.py",
    "tests/test_v22_llm_gate_coverage.py",
    "tests/test_v23_ui_async_guards.py",
    "tests/test_v24_submission_integrity.py",
    "docs/开发日志.md", "docs/评测基准.md", "docs/评测基准_真实LLM.md", "docs/评测原始日志.jsonl",
    "docs/真实数据质量策略.md",
    # V14/V15 公网上线：精确执行清单（含 5 个实测坑）+ 上线手册 + 公网验收原始结果
    "docs/公网上线手册.md", "docs/CloudBase上线执行清单.md",
    # V13 原始接口留证 + 零额度复算脚本：评委可自己复算文档里的每个质量数字
    "docs/证据/知乎接口真实样本.json", "docs/证据/知乎查询面饱和度实测.json",
    "docs/证据/公网验收实测.json", "docs/证据/公网网关流量证据.json",
    "docs/证据/定时扩缩容保活实测.json",
    # V16 随包真实语料快照留证：文档里每个对外数字都能零额度现算比对
    "docs/证据/真实语料快照.json",
    "README.md", "产品说明计划书.md", "路演脚本.md", "提交说明.md",
    # V19 溯源诚实性：三层数据口径 + 本轮坐实的 5 条虚假陈述及修法（写给不看代码的人）
    "数据真实性说明.md",
    "Dockerfile", ".dockerignore", "run.ps1", "run.sh", ".gitignore",
    # 公开仓已带 MIT LICENSE，提交包却漏了 —— 评委拿到 zip 看不到授权条款。
    "LICENSE",
    ".github/workflows/ci.yml", "scripts/build_package.py", "scripts/eval_benchmark.py",
    "scripts/sync_zhihu_corpus.py", "scripts/check_param_regex.js", "scripts/measure_v12.py",
    "scripts/harvest_real_corpus.py", "scripts/recheck_evidence.py",
    # 文档点名引用、必须随包：热榜装配管线（提交说明 §208 列的可复算五件套之一）
    # 与 74 条硬耦合审计留证（README / 数据真实性说明 / 提交说明 三处引用）。
    # 漏了它们＝文档引用了交付物里没有的东西，评委按图索骥会扑空。
    "scripts/assemble_real_hot.py",
    "docs/审计_演示转真实语料耦合清单.md",
    # 部署四件套：干净暂存目录构建 / 一键发布并核验 / 规格与定时扩缩容 / 公网评委视角验收
    "scripts/build_deploy_staging.py", "scripts/deploy_cloudrun.py",
    "scripts/set_cloudrun_spec.py", "scripts/verify_public.py",
    "scripts/set_cloudrun_env.py",
    "scripts/tcb_cli.py",
    "scripts/cloudrun_status.py",
    "scripts/fetch_gateway_evidence.py",
    # 真实语料流水线（评委自带凭证即可复跑）：合并 → LLM 分析重建 → 真实评论回填 → 渲染诚实性核验
    "scripts/merge_real_corpus.py", "scripts/rebuild_real_corpus.py",
    "scripts/enrich_real_comments.py", "scripts/check_comment_render.py",
    "scripts/_verify_run.py",
    "scripts/check_corpus_snapshot.py",
    # V24：这四个漏了会让评委**对提交包跑 pytest 直接报错**，不是少个文件那么轻。
    # test_v21 的 _code() 第一行就 read_text("scripts/_serve_staging.py")，无存在性兜底；
    # test_v22_authenticity_rubric 是 13 项真实性口径闸门，漏掉等于把最关键的闸门静默丢掉；
    # 另两个是代码/文档点名「可零额度复算」的脚本，包内找不到就是空口承诺。
    # prepare_public_repo.py 的 ADD 早已为公开仓补过这几个，提交包白名单当时没同步。
    "scripts/_serve_staging.py",
    "scripts/rejudge_authenticity.py", "scripts/validate_real_corpus.py",
    # 公开仓发布脚本本身也要随包：README 与上线手册都点名它，包内找不到就无法复现发布流程。
    "scripts/prepare_public_repo.py",
    "tests/test_v22_authenticity_rubric.py",
    # V25 换源验收闸门（20 项）：真实/演示不混、无伪造作者兜底、虚构质检仍只对虚构档案生效。
    # 漏掉它等于把「换源做对了没有」的唯一自动化证据留在工作区。
    "tests/test_v24_real_demo.py",
    # V25：桌面端 + 移动端逐个按钮实测后钉下的完整性契约（结果不许凭空消失 / 失败不困人 /
    # 触屏能读到来源声明 / 没有假可点的死按钮）。
    "tests/test_v25_ui_completeness.py",
    "tests/test_v25n_fact_grounding.py",
    "tests/test_v25n_caliber.py",
]
GLOBS = ["backend/saas/*.py"]
import re


def _secret_markers():
    """从 backend/.env 读取真实密钥值用于扫描（不硬编码密钥）；另加通用 key 正则。"""
    vals = []
    env = ROOT / "backend" / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip()
                if any(s in k.upper() for s in ("KEY", "SECRET", "TOKEN", "PASSWORD")) and len(v) >= 8:
                    vals.append(v)
    return vals


def main():
    files = [ROOT / p for p in INCLUDE]
    for g in GLOBS:
        files.extend(sorted(ROOT.glob(g)))
    files = [f for f in files if f.is_file() and "__pycache__" not in str(f) and f.name != ".env"]

    if OUT.exists():
        OUT.unlink()
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            rel = f.relative_to(ROOT).as_posix()
            arc = f"{TOP}/{rel}"
            z.write(f, arc)
            # Windows 打包带不了 unix 执行位：git 里 run.sh 是 100755，zip 里却落成 0666，
            # Linux/macOS 评委从**提交包**解压后 ./run.sh 会 Permission denied。
            # 光设 external_attr 不够——create_system 仍是 0(FAT) 时解压端直接忽略权限位，必须一并置 3(Unix)。
            if rel.endswith(".sh"):
                zi = z.getinfo(arc)
                zi.external_attr = (0o100755 & 0xFFFF) << 16
                zi.create_system = 3

    # 校验：ZIP 内不得含密钥
    markers = _secret_markers()
    key_re = re.compile(r"sk-[A-Za-z0-9]{20,}")
    leaked = []
    with zipfile.ZipFile(OUT) as z:
        names = z.namelist()
        for n in names:
            if n.endswith((".py", ".js", ".md", ".env", ".txt", ".html", ".css", ".json", ".jsonl", ".yml")):
                data = z.read(n).decode("utf-8", "ignore")
                if any(m in data for m in markers) or key_re.search(data):
                    leaked.append(n)
        has_env = any(n.endswith("/.env") for n in names)
        # 执行位闸门：.sh 必须在**包内**保持可执行。只核 git 侧 100755 会漏掉这条——
        # git 绿灯掩盖 zip 红灯，而 zip 才是多数评委的入口。
        noexec = [n for n in names if n.endswith(".sh")
                  and ((z.getinfo(n).external_attr >> 16) & 0o111) == 0]

    size_kb = OUT.stat().st_size / 1024
    print(f"提交包: {OUT}")
    print(f"文件数: {len(names)}  大小: {size_kb:.1f} KB")
    print(f"含 .env(密钥): {has_env}  密钥泄露: {leaked or '无'}")
    print(f".sh 缺执行位: {noexec or '无'}")
    print("文件清单:")
    for n in names:
        print("  " + n)
    if leaked or has_env or noexec:
        print("✗ 安全检查未通过"); sys.exit(1)

    # 提交表单/说明里写死的「N 文件 / X MiB / B 字节」必须与刚打出来的包一致。
    # 真实翻车：语料重建后重打包，表单仍写「74 文件 / 4.44 MiB」，
    # 评委下载到的包与表单声明当场对不上，而表单抬头还写着「每格都已核对过」。
    #
    # 2026-12-06 修三处，此前这道闸门是**空转**的：
    # ① 正则 (\d+)\s*文件 匹配不了表单实际写法「110 **个**文件」——汉字夹在中间，
    #    \s* 吃不掉「个」。实测表单命中 0、说明只命中暂存那条并被跳过 → 断言总数 0，
    #    却照样打印「✓ 可提交」。加 个? 后表单命中 1。
    # ② 旧跳过条件 `n_doc == len(names) or abs(mib_doc - mib) < 3`：两个数**都**写错时
    #    （正是注释里 74 文件 / 4.44 MiB 那个原始翻车场景）两个子条件皆假 → 整条被静默跳过。
    #    改为按**上下文**跳过：只有写明 deploy_staging / 暂存 的行才是部署暂存口径。
    # ③ 精确字节数从来没被断言过。MiB 只保留两位小数，0.05 MiB ≈ 52KB 的漂移抓不到。
    #    只认同时含「提交包」与「字节」的行，避免误抓语料字节数（8,567,790 等）。
    size = OUT.stat().st_size
    mib = size / 1048576
    stale = []
    per_file = {}
    for rel in ("提交表单填写稿.md", "提交说明.md"):
        p = ROOT / rel
        if not p.exists():
            continue
        n_assert = 0
        for line in p.read_text(encoding="utf-8").splitlines():
            staging = ("deploy_staging" in line) or ("暂存" in line)
            for m in re.finditer(r"(\d+)\s*个?\s*文件\s*/\s*([\d.]+)\s*MiB", line):
                if staging:
                    continue
                n_doc, mib_doc = int(m.group(1)), float(m.group(2))
                n_assert += 1
                if n_doc != len(names) or abs(mib_doc - mib) > 0.05:
                    stale.append(f"{rel}: 写的是 {n_doc} 文件 / {mib_doc} MiB")
            if "提交包" in line and "字节" in line:
                for m in re.finditer(r"([\d,]{4,})\s*字节", line):
                    b_doc = int(m.group(1).replace(",", ""))
                    n_assert += 1
                    if b_doc != size:
                        stale.append(f"{rel}: 写的是 {b_doc:,} 字节")
        per_file[rel] = n_assert

    # V25n：本轮真正每轮都漂的量——前端资源号，此前这道闸门对它**零覆盖**。
    # 实测过的翻车：文档写 ?v=58、包里的 index.html 已是 ?v=59，闸门照样打 ✓。
    # 包内的 webapp/index.html 是唯一事实源，文档必须与它一致。
    #
    # 【判据为什么用「最大值」而不是按关键词跳过历史行】
    # 上一版闸门栽在「按关键词跳过」上：两个数都写错时整条被静默跳过。
    # 历史行提到的都是更旧的号，所以「全文出现过的最大资源号 == 实际资源号」
    # 既不依赖任何关键词，又能同时抓住「忘了升」和「写超前了」两个方向。
    idx_p = ROOT / "webapp" / "index.html"
    vs = set(re.findall(r"\?v=(\d+)", idx_p.read_text(encoding="utf-8")))
    if len(vs) != 1:
        print(f"✗ webapp/index.html 资源号不唯一：{sorted(vs)}（必须整站同一个号）")
        sys.exit(1)
    v_actual = int(next(iter(vs)))
    v_assert = {}
    for rel in ("提交表单填写稿.md", "提交说明.md"):
        p = ROOT / rel
        if not p.exists():
            continue
        nums = [int(x) for x in re.findall(r"\?v=(\d+)", p.read_text(encoding="utf-8"))]
        v_assert[rel] = len(nums)
        if not nums:
            stale.append(f"{rel}: 全文没写前端资源号（应写明当前 ?v={v_actual}）")
        elif max(nums) != v_actual:
            stale.append(f"{rel}: 最大资源号 ?v={max(nums)}，实际包内是 ?v={v_actual}")

    if stale:
        print(f"✗ 文档里的提交包口径与实际不符（实际 {len(names)} 文件 / {mib:.2f} MiB / {size:,} 字节）：")
        for s in stale:
            print("   -", s)
        print("   处置：更新文档数字后重跑本脚本。")
        sys.exit(1)
    # 反空转地板：表单在就必须真断言到，否则这道闸门等于没有。
    # 表单未随包（untracked），评委解压后不存在，此时不做地板但**如实说明未校验**，
    # 不能沉默地打一个无条件的 ✓。
    if (ROOT / "提交表单填写稿.md").exists():
        if per_file.get("提交表单填写稿.md", 0) < 2:
            print("✗ 口径闸门空转：提交表单填写稿.md 存在，却没断言到「文件数/MiB」与「字节数」")
            print(f"   实际断言数 {per_file.get('提交表单填写稿.md', 0)}（应 ≥2）。检查正则是否又与文档写法脱节。")
            sys.exit(1)
        # 提交说明.md 随包，评委看得到，此前它的断言数长期是 0——等于这份文档从没被校验过。
        if per_file.get("提交说明.md", 0) + v_assert.get("提交说明.md", 0) < 1:
            print("✗ 口径闸门空转：提交说明.md 随包却一条口径都没断言到")
            sys.exit(1)
        print(f"✓ 提交包干净，可提交（口径已断言 {sum(per_file.values())} 处：{per_file}；"
              f"资源号 ?v={v_actual} 断言 {sum(v_assert.values())} 处：{v_assert}）")
    else:
        print(f"✓ 提交包干净，可提交（表单未随包，口径断言 {sum(per_file.values())} 处，未校验表单；"
              f"资源号 ?v={v_actual} 断言 {sum(v_assert.values())} 处）")


if __name__ == "__main__":
    main()