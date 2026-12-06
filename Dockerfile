# 舆情雷达 SaaS · 部署镜像（微信云托管 / CloudBase 云托管 / Sealos / 任意容器平台）
FROM python:3.11-slim

WORKDIR /app
# 注意：**不在构建期设 PYTHONDONTWRITEBYTECODE**。它会让 pip 与 compileall 跳过 .pyc 生成，
# 于是每次冷启动都要在 0.5 核上把 fastapi/pydantic/sqlalchemy 全部从源码重新编译一遍。
# 字节码在构建期烤进镜像，冷启动只做反序列化。运行期再关掉写入（临时盘，写了也没意义）。
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY backend/requirements.txt backend/requirements.txt
# 构建期依赖走国内镜像：官方 CloudBase 文档明确「访问国外网络不稳定，建议选用国内站作为镜像源」，
# 并直接给出腾讯云 pypi 镜像写法。构建超时约 10 分钟且超时表现为「日志空白」，拉不动 pypi 就会踩这个坑。
RUN pip config set global.index-url https://mirrors.cloud.tencent.com/pypi/simple \
    && pip config set global.trusted-host mirrors.cloud.tencent.com \
    && pip install --no-cache-dir -r backend/requirements.txt

COPY backend/ backend/
COPY webapp/ webapp/

# 业务代码也预编译（依赖的 .pyc 由 pip 生成）。冷启动省掉一次全量源码编译。
RUN python -m compileall -q backend

# 冷启动自建空库：开发库已由 .dockerignore 排除，评委一键登录后幂等播种。
# 非 root 运行，数据目录归属该用户（容器磁盘是临时盘，重启即丢，属预期）。
RUN useradd -m -u 10001 radar \
    && mkdir -p backend/data \
    && chown -R radar:radar /app
USER radar

# 生产默认：ENV=production 时 config 强制要求强 JWT_SECRET（弱/空则 import 期直接拒绝启动）。
# 平台必须注入 JWT_SECRET，例如：python -c "import secrets;print(secrets.token_urlsafe(48))"
# LLM_API_KEY / ZHIHU_ACCESS_SECRET 留空即走离线演示 + 随包真实语料，评委无需任何密钥。
ENV PORT=8000 \
    ENV=production \
    PYTHONDONTWRITEBYTECODE=1 \
    FORWARDED_ALLOW_IPS=*
EXPOSE 8000

# --proxy-headers + FORWARDED_ALLOW_IPS：平台边缘反代从非 loopback 内网 IP 连入，
# 不开这两项时所有评委共用一个 IP 限流桶（新建沙盒 10 次/分），多人同时点击会 429。
# 容器只经平台边缘可达，故默认信任全部转发方；自建多层代理时把它收敛成边缘 CIDR。
CMD ["sh", "-c", "uvicorn backend.saas.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-*}\""]

# 健康检查放宽到 15s：重端点（battlecard）在 0.25 核上单请求要 6-9 秒且受 GIL 串行化，
# 5s 超时会在评委并发访问时被拖爆，触发容器重启循环。
HEALTHCHECK --interval=30s --timeout=15s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/api/health',timeout=12).status==200 else 1)"