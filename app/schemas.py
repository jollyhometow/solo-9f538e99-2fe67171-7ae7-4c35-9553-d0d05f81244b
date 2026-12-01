"""API 请求 / 响应模型（Pydantic v2）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class Member(BaseModel):
    """集群当前成员现状。"""

    id: str = Field(min_length=1, description="成员 ID（etcd 十六进制 ID 原样填写）")
    peer_url: str = Field(min_length=1, description="成员 peer URL，如 https://etcd-1:2380")
    online: bool = Field(default=True, description="当前是否在线")
    is_learner: bool = Field(default=False, description="是否为 learner")
    caught_up: Optional[bool] = Field(
        default=None,
        description="learner 是否已追平（raft index 与 leader 一致）；仅 learner 需要填写",
    )


class Replacement(BaseModel):
    """一组换机目标：旧成员 → 已连通的新机。"""

    old_member_id: str = Field(min_length=1, description="要替换下线的旧成员 ID")
    new_name: str = Field(min_length=1, description="新机成员名（已连通、待加入）")
    new_peer_url: str = Field(min_length=1, description="新机 peer URL；复用旧地址时填旧成员的 URL")
    new_member_id: Optional[str] = Field(
        default=None,
        description=(
            "新机已加入集群时的成员 ID（可选）。旧成员仍在、且新 peer URL 已被一个"
            "投票成员占用时，用于显式指认该成员就是新机，消除歧义；新机加入后可补填"
        ),
    )
    continuation_token: Optional[str] = Field(
        default=None,
        description=(
            "续作凭据（可选）：上一次预检回包 continuation_tokens 中、属于本目标的 token。"
            "复用旧机 peer URL 时，旧成员已按预检移除、新机尚未加入的中间状态，"
            "必须凭它与最新成员清单重排。凭据只对原换机目标（旧成员 ID、新机名、"
            "新 peer URL 都一致）有效"
        ),
    )


class PrecheckRequest(BaseModel):
    members: list[Member] = Field(min_length=1, description="当前全部成员现状")
    replacements: list[Replacement] = Field(
        min_length=1,
        max_length=2,
        description="换机目标，最多两组（受单 learner 限制，两组会串行加入）",
    )


class QuorumInfo(BaseModel):
    voters: int = Field(description="投票成员总数")
    online_voters: int = Field(description="在线投票成员数")
    required_online: int = Field(description="多数派要求的最少在线投票成员数")
    ok: bool = Field(description="当前是否满足多数派")


class Step(BaseModel):
    order: int
    action: Literal["member_remove", "member_add_learner", "member_promote"]
    description: str = Field(description="这一步做什么、为什么安全")
    command: str = Field(description="对应的 etcdctl 命令")
    executable_now: bool = Field(description="按提交的现状，此刻是否可执行")
    blockers: list[str] = Field(default_factory=list, description="该步骤的卡点说明")


class ContinuationToken(BaseModel):
    """一组换机目标的续作凭据；服务重启后仍可验证。"""

    old_member_id: str = Field(description="凭据绑定的旧成员 ID")
    new_name: str = Field(description="凭据绑定的新机名")
    new_peer_url: str = Field(description="凭据绑定的新机 peer URL")
    token: str = Field(
        description="重排时放入该组替换目标的 continuation_token；只适用于原换机目标"
    )


class RemovedMember(BaseModel):
    """经续作凭据确认、已完成移除的旧成员。"""

    old_member_id: str
    new_name: str
    new_peer_url: str


class PrecheckResponse(BaseModel):
    status: Literal["ready", "waiting", "blocked"] = Field(
        description="ready=有当前可执行步骤；waiting=有计划但需等追平；blocked=找不到安全顺序"
    )
    summary: str
    quorum: QuorumInfo
    steps: list[Step]
    executable_commands: list[str] = Field(description="眼下可执行的 etcdctl 命令")
    blockers: list[str] = Field(description="卡点说明（等待追平 / 无法安全推进的原因）")
    warnings: list[str] = Field(description="需要留意但不阻塞的情况")
    continuation_tokens: list[ContinuationToken] = Field(
        default_factory=list,
        description=(
            "各组目标的续作凭据。执行了部分操作（尤其复用旧地址、旧机已移除而新机"
            "未加入）后，带上对应 token 与最新成员清单重新提交即可续作；"
            "凭据只对原换机目标有效，服务重启后仍可验证"
        ),
    )
    removed_members: list[RemovedMember] = Field(
        default_factory=list,
        description="经凭据确认、先前已放行移除且现在不在成员清单里的旧成员（已完成移除）",
    )
