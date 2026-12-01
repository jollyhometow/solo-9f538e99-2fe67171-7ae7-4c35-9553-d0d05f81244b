"""续作凭据单元测试（签名、绑定目标、无状态可跨进程验证）。"""

from __future__ import annotations

import importlib

import pytest

from app import continuation
from app.continuation import (
    SECRET_ENV,
    issue_token,
    matches_target,
    verify_token,
)


TARGET = ("a111", "etcd-1-new", "https://etcd-1:2380")


def test_token_roundtrip_keeps_claims():
    token = issue_token(*TARGET, removal_authorized=True)
    claims = verify_token(token)
    assert claims is not None
    assert claims.old_member_id == "a111"
    assert claims.new_name == "etcd-1-new"
    assert claims.new_peer_url == "https://etcd-1:2380"
    assert claims.removal_authorized is True


def test_token_bound_to_original_target():
    token = issue_token(*TARGET, removal_authorized=True)
    claims = verify_token(token)
    assert matches_target(claims, *TARGET)
    assert not matches_target(claims, "b222", "etcd-1-new", "https://etcd-1:2380")
    assert not matches_target(claims, "a111", "etcd-2-new", "https://etcd-1:2380")
    assert not matches_target(claims, "a111", "etcd-1-new", "https://etcd-2:2380")


def test_tampered_token_is_rejected():
    token = issue_token(*TARGET, removal_authorized=False)
    prefix, payload, signature = token.split(".")
    tampered = f"{prefix}.{payload}.{signature[:-2]}AA"
    assert verify_token(tampered) is None
    assert verify_token("garbage") is None
    assert verify_token(f"{prefix}.{payload}") is None


def test_token_from_other_secret_is_rejected(monkeypatch):
    token = issue_token(*TARGET, removal_authorized=True)
    monkeypatch.setenv(SECRET_ENV, "a-different-secret")
    assert verify_token(token) is None


def test_verification_does_not_depend_on_process_state(monkeypatch):
    """重新导入模块后（模拟服务重启）仍能验证：凭据只有签名，没有内存注册表。"""
    monkeypatch.delenv(SECRET_ENV, raising=False)
    token = issue_token(*TARGET, removal_authorized=True)
    retry = importlib.reload(continuation)
    claims = retry.verify_token(token)
    assert claims is not None and claims.removal_authorized is True
