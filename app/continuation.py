"""续作凭据（无状态、可跨服务重启验证）。

换机过程中有一个天然的空窗：复用旧机 peer URL 时，必须先移除旧成员腾出地址，
但新机尚未加入。此时再用“剩余成员 + 原目标”查询，旧成员 ID 和新 peer URL 都不在
成员列表里，仅凭快照无法证明这是“按预检结果执行后的中间状态”，还是值机员填错了
旧成员 ID。预检回包因此附带一份续作凭据，把“这组目标此前已通过预检、且移除操作
已被放行”的事实签下来。

凭据是自包含的 HMAC 签名串，服务端不保存任何状态，因此服务重启后仍可验证。签名
密钥来自 ``PRECHECK_CONTINUATION_SECRET``；未配置时使用固定的默认值，保证单机
演示与容器重启后凭据继续可用。生产环境应显式配置该变量并妥善保管。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Optional

SECRET_ENV = "PRECHECK_CONTINUATION_SECRET"
# 固定默认值：服务重启（甚至重新部署）后同一份凭据仍可验证。
_DEFAULT_SECRET = "etcd-replace-precheck-continuation-v1-default"
_TOKEN_VERSION = 1
_TOKEN_PREFIX = "v1"
_SCOPE = "etcd-replacement"


@dataclass(frozen=True)
class ContinuationClaims:
    """凭据里与换机目标绑定的事实。"""

    old_member_id: str
    new_name: str
    new_peer_url: str
    # 该目标的移除操作此前是否已被预检放行（可在计划中执行）。
    removal_authorized: bool


def _secret() -> bytes:
    return os.environ.get(SECRET_ENV, _DEFAULT_SECRET).encode("utf-8")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload: bytes) -> str:
    digest = hmac.new(_secret(), payload, hashlib.sha256).digest()
    return _b64e(digest)


def issue_token(
    old_member_id: str,
    new_name: str,
    new_peer_url: str,
    *,
    removal_authorized: bool,
) -> str:
    """签发一份只适用于该换机目标的续作凭据。"""
    payload = {
        "v": _TOKEN_VERSION,
        "scope": _SCOPE,
        "old": old_member_id,
        "name": new_name,
        "url": new_peer_url,
        "ra": bool(removal_authorized),
    }
    encoded = _b64e(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return f"{_TOKEN_PREFIX}.{encoded}.{_sign(encoded.encode('ascii'))}"


def verify_token(token: str) -> Optional[ContinuationClaims]:
    """验证签名与范围；无效返回 None（不区分篡改 / 格式错误，避免泄露细节）。"""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
        return None
    encoded, signature = parts[1], parts[2]
    if not hmac.compare_digest(_sign(encoded.encode("ascii")), signature):
        return None
    try:
        payload = json.loads(_b64d(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("v") != _TOKEN_VERSION or payload.get("scope") != _SCOPE:
        return None
    old, name, url = payload.get("old"), payload.get("name"), payload.get("url")
    ra = payload.get("ra")
    if not all(isinstance(v, str) and v for v in (old, name, url)):
        return None
    if not isinstance(ra, bool):
        return None
    return ContinuationClaims(
        old_member_id=old,
        new_name=name,
        new_peer_url=url,
        removal_authorized=ra,
    )


def matches_target(
    claims: ContinuationClaims,
    old_member_id: str,
    new_name: str,
    new_peer_url: str,
) -> bool:
    """凭据只适用于原换机目标：旧成员 ID、新机名、新 peer URL 全部一致。"""
    return (
        claims.old_member_id == old_member_id
        and claims.new_name == new_name
        and claims.new_peer_url == new_peer_url
    )
