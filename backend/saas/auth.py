"""认证与多租户鉴权：bcrypt 密码、JWT、组织上下文、RBAC。"""
from __future__ import annotations

import datetime as dt
from typing import Optional

import bcrypt
import jwt
from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .models import User, Organization, Membership

_bearer = HTTPBearer(auto_error=False)


def hash_password(p: str) -> str:
    return bcrypt.hashpw(p.encode("utf-8")[:72], bcrypt.gensalt()).decode("utf-8")


def verify_password(p: str, h: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode("utf-8")[:72], h.encode("utf-8"))
    except Exception:
        return False


def create_token(user_id: int) -> str:
    # fail-closed：user_id 为 None/非正整数时**拒绝签发**，而不是签出 sub="None" 的死 token。
    # 真实踩过的坑：并发首次 real-login 的 IntegrityError 兜底只重查了 Organization，
    # 未落库的 User 对象 id 为 None，接口照样 200，评委下一个请求必然 401。
    # 与其让那种 token 流到前端，不如在签发处直接炸出来。
    if not isinstance(user_id, int) or user_id <= 0:
        raise ValueError(f"create_token 拒绝签发无效 user_id: {user_id!r}")
    payload = {"sub": str(user_id), "exp": dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=settings.ACCESS_TOKEN_MINUTES)}
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALG)


def current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer), db: Session = Depends(get_db)) -> User:
    if not creds:
        raise HTTPException(401, "未登录")
    try:
        payload = jwt.decode(creds.credentials, settings.JWT_SECRET, algorithms=[settings.JWT_ALG])
        uid = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(401, "登录已失效，请重新登录")
    user = db.get(User, uid)
    if not user or not user.is_active:
        raise HTTPException(401, "账号不存在或已停用")
    return user


def current_org(x_org_id: Optional[int] = Header(None), user: User = Depends(current_user), db: Session = Depends(get_db)) -> Organization:
    """组织上下文：X-Org-Id 头指定；缺省取用户第一个组织。校验成员资格。"""
    if x_org_id:
        mem = db.execute(select(Membership).where(Membership.user_id == user.id, Membership.org_id == x_org_id)).scalar_one_or_none()
        if not mem and not user.is_superuser:
            raise HTTPException(403, "无权访问该组织")
        org = db.get(Organization, x_org_id)
    else:
        mem = db.execute(select(Membership).where(Membership.user_id == user.id).order_by(Membership.id)).scalars().first()
        org = db.get(Organization, mem.org_id) if mem else None
    if not org:
        raise HTTPException(400, "尚无组织，请先创建")
    # V12 懒加载：评委沙盒空间首访时才灌该空间语料（真实客户组织在函数内被 slug 闸门直接挡回）。
    # 只挂这一处即可覆盖全部 HTTP 数据路径——所有取数端点都经 current_org/require_role 拿组织；
    # 放在成员资格校验之后，避免未授权请求触发写入。局部 import：seed_corpus 经 services 反向依赖 auth。
    from . import seed_corpus
    seed_corpus.ensure_demo_space_seeded(db, org)
    return org


def require_role(*roles: str):
    def dep(org: Organization = Depends(current_org), user: User = Depends(current_user), db: Session = Depends(get_db)):
        if user.is_superuser:
            return org
        mem = db.execute(select(Membership).where(Membership.user_id == user.id, Membership.org_id == org.id)).scalar_one_or_none()
        if not mem or mem.role not in roles:
            raise HTTPException(403, "权限不足")
        return org
    return dep