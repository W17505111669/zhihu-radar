"""V18 部署侧契约：定时扩缩容必须走**真的会生效**的那个接口，且写完必须读回核验。

2026-12-06 实测教训：`UpdateCloudRunServerConfig` 的 `ServerBaseConfig` 里塞
`OperationMode` / `TimerScale` 会返回 RequestId，但读回仍是 `alwaysScale` / `[]`——**静默丢弃**。
官方 `UpdateCloudRunServer` 文档已把 `ServerConfig` 标为「已废弃」，真正的入口是
`SubmitServerConfigChangeDiff` 的 `Items`（DiffConfigItem 数组）。
「接口返回成功」不等于「配置生效」，所以读回核验是硬闸门，不是可选步骤。

**所有源码断言都先剥掉文档字符串与整行注释再匹配。** 上一版没剥，
`t.index("SubmitServerConfigChangeDiff")` 命中的是模块 docstring 里的同名词，
于是「读回必须在提交之后」这条顺序断言被注释自证通过，把核验块整段挪到提交之前也照样全绿。

只读源码与纯函数：不打公网、不调云 API、不读 .env、不起进程。
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "scripts/set_cloudrun_spec.py"
DEPLOY = ROOT / "scripts/deploy_cloudrun.py"
CLI = ROOT / "scripts/tcb_cli.py"
DOCKER = ROOT / "Dockerfile"


def _code(p: Path) -> str:
    """剥掉模块/函数/类的文档字符串与整行注释，只留真正会执行的代码。"""
    src = p.read_text(encoding="utf-8")
    drop = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            b = getattr(node, "body", [])
            if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant) \
                    and isinstance(b[0].value.value, str):
                drop.update(range(b[0].lineno, b[0].end_lineno + 1))
    return "\n".join(ln for i, ln in enumerate(src.splitlines(), 1)
                     if i not in drop and not ln.lstrip().startswith("#"))


# ── 1. 两个接口各管一段，不能混用 ─────────────────────────────────────────────
def test_timer_and_mode_go_through_diff_api():
    t = _code(SPEC)
    i = t.index('"SubmitServerConfigChangeDiff", "-e"')
    assert '"Items"' in t[i:i + 300], "diff 接口的入参名是 Items（DiffConfigItem 数组）"
    assert '{"Key": "OperationMode", "Value": a.operation_mode}' in t
    assert '{"Key": "TimerScale", "TimerScale": timer}' in t
    seg = t[t.index("base = {k: cfg[k]"):t.index('"ServerBaseConfig": base')]
    assert 'base["TimerScale"]' not in seg and 'base["OperationMode"]' not in seg, \
        "塞进 ServerBaseConfig 会被静默丢弃，禁止回潮"


def test_readback_gate_is_after_the_submit():
    """顺序必须在**代码**里成立，不能靠 docstring 里的同名词自证。

    锚点也不能落在 helper 定义上：`"SubmitServerConfigChangeDiff", "-e"` 全文只出现 1 次，
    在 `def submit_diff()` 里，而它定义在 main() **之前** —— 拿它当提交点，
    `submit < gate` 就退化成「函数定义顺序」自证，把读回块整段挪到提交之前也不会红。
    真正的提交点是 main() 里的 `submit_diff(...)` 调用。
    """
    t = _code(SPEC)
    m = t.index("def main(")
    submit = t.index("submit_diff(", m)
    gate = t.index("读回不一致", m)
    assert submit < gate, "读回核验必须在提交之后"
    between = t[submit:gate]
    assert "read_cfg(" in between, "核验必须重新读线上配置，不能拿本地期望自证"
    assert "raise SystemExit" in t[gate:gate + 200]


def test_read_failure_is_loud_not_empty_dict():
    """读回失败返回 {} 会让「版本号没变」的检查反而通过——必须响亮失败。"""
    s = _code(SPEC)
    i = s.index("def read_cfg(")
    body = s[i:s.index("\ndef ", i + 1)]
    assert "raise SystemExit" in body and "if not cfg" in body
    d = _code(DEPLOY)
    j = d.index("def detail(")
    dbody = d[j:d.index("\ndef ", j + 1)]
    assert "raise SystemExit" in dbody, "发布后读不到配置必须失败，不能当成空配置"
    c = _code(CLI)
    k = c.index("def json_out(")
    assert "raise CliError" in c[k:], "解析不出 JSON 必须抛，不得返回 raw 兜底"


def test_operation_mode_is_preserved_on_read_modify_write():
    t = _code(SPEC)
    keep = t[t.index("KEEP = ["):t.index("]", t.index("KEEP = ["))]
    assert '"OperationMode"' in keep and '"TimerScale"' in keep


# ── 2. 官方约束与平台锁的前置处理 ─────────────────────────────────────────────
def test_timer_constraints_use_effective_mode():
    """判据必须是生效后的模式；「新旧任一为 custom」会放行切离 custom 同时提交定时。"""
    t = _code(SPEC)
    assert 'effective_mode = a.operation_mode or cfg.get("OperationMode")' in t
    assert 'if effective_mode != "custom"' in t
    assert 'a.operation_mode != "custom" and cfg.get' not in t, "旧的或条件写法禁止回潮"
    assert "定时扩容的实例数需**大于**" in t and "不得超过 MaxNum" in t
    assert "MaxNum>1" in t, "SQLite 临时盘禁止多实例这条硬约束不能被顺手放开"


def test_spec_call_is_skipped_when_nothing_changed():
    """无谓调用规格接口会滚新版本，把紧随的 diff 提交锁在 ResourceInUse 上。"""
    t = _code(SPEC)
    assert "spec_changed = {k for k in SPEC_KEYS if base.get(k) != cfg.get(k)}" in t
    i = t.index('"UpdateCloudRunServerConfig"')
    assert "if spec_changed:" in t[max(0, i - 300):i]


def test_diff_submit_retries_on_resource_in_use():
    t = _code(SPEC)
    i = t.index("def submit_diff(")
    body = t[i:t.index("\ndef ", i + 1)]
    assert 'err.get("code") != "ResourceInUse"' in body
    assert "time.sleep(gap)" in body and "for i in range(tries)" in body
    assert "raise SystemExit" in body, "重试必须有界，等不到就响亮失败"


def test_overlapping_timer_windows_rejected_locally():
    """平台实测：多条定时的时段重叠会被拒，**跨日期也算重叠**。本地先拦，给可操作的处置。"""
    t = _code(SPEC)
    assert "def _secs(" in t
    assert "spans = sorted(" in t and "if s2 < e1:" in t
    assert "跨日期也算重叠" in t and "合并成一条" in t


def test_spec_write_must_not_touch_env_params():
    t = _code(SPEC)
    assert 'back.get("EnvParams") != cfg.get("EnvParams")' in t


# ── 3. 冷启动：字节码在构建期烤进镜像 ─────────────────────────────────────────
def test_bytecode_is_compiled_at_build_not_disabled():
    raw = DOCKER.read_text(encoding="utf-8")
    t = "\n".join(ln for ln in raw.splitlines() if not ln.lstrip().startswith("#"))
    assert t.find("PYTHONDONTWRITEBYTECODE") > t.index("pip install"), "构建期不得关闭字节码生成"
    assert "python -m compileall -q backend" in t
    assert t.index("compileall") > t.index("COPY backend/ backend/")


# ── 4. 发布：不覆盖环境变量、按真实值脱敏、发布后逐项核验 ─────────────────────
def test_deploy_never_overwrites_env_params():
    """官方 --help：--env-params 传了就是全量覆盖，omit to keep。不传才是最安全的透传。"""
    t = _code(DEPLOY)
    assert '"--env-params"' not in t, "不得传 --env-params，它会全量覆盖线上环境变量"
    assert "env_after != env_before" in t, "发布后必须逐值比对 EnvParams"
    assert "not new_ver or new_ver == old_ver" in t, "读回为空也要判失败"


def test_deploy_redacts_by_real_value_not_keyword():
    t = _code(DEPLOY)
    assert "def redact(" in t and "text.replace(s," in t
    assert 'if "JWT_SECRET" not in ln' not in t, "按关键词过滤挡不住 cmd 报错里的密钥片段"
    assert t.count("redact(") >= 4, "构建输出、发布输出、失败分支都要脱敏"


def test_cli_helper_never_goes_through_cmd_exe():
    """tcb 是 npm .cmd shim；shell=True 会让 cmd.exe 二次解析 JSON，展开 %VAR%、在 & 处截断。"""
    c = _code(CLI)
    assert "shell=False" in c and "shell=True" not in c
    assert "node" in c and "@cloudbase/cli/bin/tcb" in c
    for p in (SPEC, DEPLOY):
        t = _code(p)
        assert "shell=True" not in t, p.name
        assert "import tcb_cli" in t