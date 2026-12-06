#!/usr/bin/env bash
# 舆情雷达 SaaS · 一键启动（macOS / Linux / 云主机）
set -e
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "首次运行：创建虚拟环境…"
  python3 -m venv .venv
  ./.venv/bin/python -m pip install --upgrade pip -q
  ./.venv/bin/python -m pip install -r backend/requirements.txt -q
fi

# 生成强随机 JWT 密钥：python → openssl → /dev/urandom 逐级退化。
# 三者都不可用时留空（开发态由 config.py 回落进程级随机密钥），绝不写入公开占位串——
# 随包分发的占位串可被任何人用来离线伪造任意用户/超管的登录令牌。
gen_jwt_secret() {
  for py in "./.venv/bin/python" python3 python; do
    if [ -x "$py" ] || command -v "$py" >/dev/null 2>&1; then
      s=$("$py" -c 'import secrets;print(secrets.token_urlsafe(48))' 2>/dev/null) || continue
      case "$s" in ?*) printf '%s' "$s"; return 0 ;; esac
    fi
  done
  if command -v openssl >/dev/null 2>&1; then
    s=$(openssl rand -base64 48 2>/dev/null | tr -d '\n=+/') || s=""
    case "$s" in ?*) printf '%s' "$s"; return 0 ;; esac
  fi
  if [ -r /dev/urandom ]; then
    s=$(LC_ALL=C tr -dc 'A-Za-z0-9_-' </dev/urandom 2>/dev/null | head -c 64) || s=""
    case "$s" in ?*) printf '%s' "$s"; return 0 ;; esac
  fi
  return 1
}

if [ ! -f "backend/.env" ]; then
  JWT_SECRET_VALUE=$(gen_jwt_secret) || JWT_SECRET_VALUE=""
  if [ -n "$JWT_SECRET_VALUE" ]; then
    # 只替换 JWT_SECRET 一行，其余内容逐字保留（awk 透传字节，不改动中文注释）
    awk -v s="$JWT_SECRET_VALUE" '
      /^JWT_SECRET=/ { print "JWT_SECRET=" s; found = 1; next }
      { print }
      END { if (!found) print "JWT_SECRET=" s }
    ' backend/.env.example > backend/.env
    echo "已生成 backend/.env（默认离线演示模式 + 随机 JWT_SECRET）。填入 LLM_API_KEY 可启用实时分析。"
  else
    cp backend/.env.example backend/.env
    echo "已生成 backend/.env（默认离线演示模式）。"
    echo "警告：未能生成随机 JWT_SECRET（无 python / openssl / urandom），已留空。"
    echo "      开发态会使用进程级临时密钥；ENV=production 必须手工填入强随机串后才能启动。"
  fi
fi

echo "启动服务： http://127.0.0.1:8000"
exec ./.venv/bin/python -m uvicorn backend.saas.main:app --host 0.0.0.0 --port "${PORT:-8000}"