"""API 层测试（FastAPI TestClient）。"""

from __future__ import annotations

import sys

from fastapi.testclient import TestClient

from app.main import EXAMPLES, app

client = TestClient(app)

BASE_MEMBERS = [
    {"id": "a111", "peer_url": "https://etcd-1:2380", "online": True, "is_learner": False},
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": True, "is_learner": False},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": True, "is_learner": False},
]


def post(payload):
    resp = client.post("/v1/precheck", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 基础路由
# ---------------------------------------------------------------------------


def test_root_redirects_to_docs():
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == "/docs"


def test_healthz():
    assert client.get("/healthz").json() == {"status": "ok"}


def test_docs_page_served():
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "swagger" in resp.text.lower()


def test_openapi_examples_present():
    spec = client.get("/openapi.json").json()
    examples = spec["paths"]["/v1/precheck"]["post"]["requestBody"]["content"][
        "application/json"
    ]["examples"]
    assert set(examples) == set(EXAMPLES)


def test_every_docs_example_runs():
    """每个 /docs 内置示例都必须能直接 Try it out（不应 422）。"""
    for name, example in EXAMPLES.items():
        resp = client.post("/v1/precheck", json=example["value"])
        assert resp.status_code == 200, f"{name}: {resp.text}"
        body = resp.json()
        assert body["status"] in ("ready", "waiting", "blocked")
        assert body["continuation_tokens"], name

    resume = client.post(
        "/v1/precheck", json=EXAMPLES["resume-after-removal"]["value"]
    ).json()
    assert resume["removed_members"][0]["old_member_id"] == "a111"
    assert resume["steps"][0]["action"] == "member_add_learner"


# ---------------------------------------------------------------------------
# 正常流程
# ---------------------------------------------------------------------------


def test_single_replace_flow():
    body = post(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                }
            ],
        }
    )
    assert body["status"] == "ready"
    assert body["quorum"] == {
        "voters": 3,
        "online_voters": 3,
        "required_online": 2,
        "ok": True,
    }
    actions = [s["action"] for s in body["steps"]]
    assert actions == ["member_add_learner", "member_promote", "member_remove"]
    # 第一步可执行；晋升需等追平；移除排在晋升之后。
    assert body["steps"][0]["executable_now"] is True
    assert body["steps"][1]["executable_now"] is False
    assert body["steps"][1]["blockers"]
    assert body["steps"][2]["executable_now"] is False
    assert body["executable_commands"] == [
        "etcdctl member add etcd-1-new --peer-urls=https://etcd-1-new:2380 --learner"
    ]
    # 晋升命令使用占位符，提示取 member add 的输出。
    assert "<NEW_MEMBER_ID>" in body["steps"][1]["command"]


def test_reuse_peer_url_frees_first():
    body = post(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1:2380",
                }
            ],
        }
    )
    actions = [s["action"] for s in body["steps"]]
    assert actions == ["member_remove", "member_add_learner", "member_promote"]
    assert body["steps"][0]["command"] == "etcdctl member remove a111"
    # 地址腾出前，加入步骤不算眼下可执行。
    assert body["executable_commands"] == ["etcdctl member remove a111"]
    assert body["steps"][1]["executable_now"] is False
    assert any("腾出地址" in b for b in body["steps"][1]["blockers"])


def test_replan_member_down_only_promote_is_safe_now():
    """换机中途有成员掉线：先晋升补票；此刻直接移除旧机会跌破多数派，不可执行。"""
    members = [dict(m) for m in BASE_MEMBERS] + [
        {
            "id": "d999",
            "peer_url": "https://etcd-1-new:2380",
            "online": True,
            "is_learner": True,
            "caught_up": True,
        }
    ]
    members[2]["online"] = False  # c333 掉线
    body = post(
        {
            "members": members,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                }
            ],
        }
    )
    assert body["status"] == "ready"
    assert [s["action"] for s in body["steps"]] == ["member_promote", "member_remove"]
    assert body["executable_commands"] == ["etcdctl member promote d999"]
    remove_step = body["steps"][1]
    assert remove_step["executable_now"] is False
    assert any("跌破多数派" in b for b in remove_step["blockers"])


def test_two_replacements_serialized():
    body = post(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                },
                {
                    "old_member_id": "b222",
                    "new_name": "etcd-2-new",
                    "new_peer_url": "https://etcd-2-new:2380",
                },
            ],
        }
    )
    assert body["status"] == "ready"
    actions = [s["action"] for s in body["steps"]]
    assert len(actions) == 6
    # 只有第一步（第一个 learner 加入）当前可执行。
    assert [s["executable_now"] for s in body["steps"]] == [True, False, False, False, False, False]
    assert len(body["executable_commands"]) == 1


# ---------------------------------------------------------------------------
# 卡点：等待追平 / 找不到安全顺序
# ---------------------------------------------------------------------------


def test_waiting_for_catchup():
    members = BASE_MEMBERS + [
        {
            "id": "d999",
            "peer_url": "https://etcd-1-new:2380",
            "online": True,
            "is_learner": True,
            "caught_up": False,
        }
    ]
    body = post(
        {
            "members": members,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                }
            ],
        }
    )
    assert body["status"] == "waiting"
    assert body["executable_commands"] == []
    assert any("尚未追平" in b for b in body["blockers"])
    assert body["steps"][0]["action"] == "member_promote"
    assert body["steps"][0]["command"] == "etcdctl member promote d999"


def test_replan_after_caught_up():
    members = BASE_MEMBERS + [
        {
            "id": "d999",
            "peer_url": "https://etcd-1-new:2380",
            "online": True,
            "is_learner": True,
            "caught_up": True,
        }
    ]
    body = post(
        {
            "members": members,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                }
            ],
        }
    )
    assert body["status"] == "ready"
    assert body["executable_commands"] == [
        "etcdctl member promote d999",
        "etcdctl member remove a111",
    ]


def test_blocked_when_quorum_lost():
    members = [
        {"id": "a111", "peer_url": "https://etcd-1:2380", "online": True, "is_learner": False},
        {"id": "b222", "peer_url": "https://etcd-2:2380", "online": False, "is_learner": False},
        {"id": "c333", "peer_url": "https://etcd-3:2380", "online": False, "is_learner": False},
    ]
    body = post(
        {
            "members": members,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                }
            ],
        }
    )
    assert body["status"] == "blocked"
    assert body["steps"] == []
    assert body["quorum"]["ok"] is False
    assert any("未达多数派" in b for b in body["blockers"])


def test_all_goals_done():
    members = [
        {"id": "b222", "peer_url": "https://etcd-2:2380", "online": True, "is_learner": False},
        {"id": "c333", "peer_url": "https://etcd-3:2380", "online": True, "is_learner": False},
        {"id": "d999", "peer_url": "https://etcd-1-new:2380", "online": True, "is_learner": False},
    ]
    body = post(
        {
            "members": members,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "etcd-1-new",
                    "new_peer_url": "https://etcd-1-new:2380",
                    "new_member_id": "d999",
                }
            ],
        }
    )
    assert body["status"] == "ready"
    assert body["steps"] == []
    assert "无需操作" in body["summary"]


# ---------------------------------------------------------------------------
# 输入校验（422）
# ---------------------------------------------------------------------------


def _expect_422(payload):
    resp = client.post("/v1/precheck", json=payload)
    assert resp.status_code == 422, resp.text
    return resp.json()


def test_422_duplicate_member_ids():
    members = BASE_MEMBERS + [dict(BASE_MEMBERS[0])]
    _expect_422(
        {
            "members": members,
            "replacements": [
                {"old_member_id": "a111", "new_name": "n1", "new_peer_url": "https://n1:2380"}
            ],
        }
    )


def test_422_more_than_two_replacements():
    _expect_422(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {"old_member_id": "a111", "new_name": "n1", "new_peer_url": "https://n1:2380"},
                {"old_member_id": "b222", "new_name": "n2", "new_peer_url": "https://n2:2380"},
                {"old_member_id": "c333", "new_name": "n3", "new_peer_url": "https://n3:2380"},
            ],
        }
    )


def test_422_unknown_old_member_and_new_not_joined():
    detail = _expect_422(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {"old_member_id": "ffff", "new_name": "n1", "new_peer_url": "https://n1:2380"}
            ],
        }
    )
    assert any("对不上现状" in str(d) for d in detail["detail"])


def test_422_same_new_url_in_two_groups():
    _expect_422(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {"old_member_id": "a111", "new_name": "n1", "new_peer_url": "https://n:2380"},
                {"old_member_id": "b222", "new_name": "n2", "new_peer_url": "https://n:2380"},
            ],
        }
    )


def test_422_empty_replacements():
    _expect_422({"members": BASE_MEMBERS, "replacements": []})


# ---------------------------------------------------------------------------
# new_member_id 消歧
# ---------------------------------------------------------------------------


def test_ambiguous_voter_holder_blocked_then_disambiguated():
    members = BASE_MEMBERS + [
        {
            "id": "d999",
            "peer_url": "https://etcd-1-new:2380",
            "online": True,
            "is_learner": False,
        }
    ]
    replacement = {
        "old_member_id": "a111",
        "new_name": "etcd-1-new",
        "new_peer_url": "https://etcd-1-new:2380",
    }
    # 不指认：按冲突处理并给出指认提示。
    body = post({"members": members, "replacements": [replacement]})
    assert body["status"] == "blocked"
    assert any("new_member_id" in b and "d999" in b for b in body["blockers"])
    # 指认后：余下只需移除旧机。
    body = post(
        {"members": members, "replacements": [dict(replacement, new_member_id="d999")]}
    )
    assert body["status"] == "ready"
    assert body["executable_commands"] == ["etcdctl member remove a111"]


def test_422_new_member_id_unknown():
    _expect_422(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "n1",
                    "new_peer_url": "https://n1:2380",
                    "new_member_id": "ffff",
                }
            ],
        }
    )


def test_422_new_member_id_url_mismatch():
    _expect_422(
        {
            "members": BASE_MEMBERS,
            "replacements": [
                {
                    "old_member_id": "a111",
                    "new_name": "n1",
                    "new_peer_url": "https://n1:2380",
                    "new_member_id": "b222",
                }
            ],
        }
    )


# ---------------------------------------------------------------------------
# 续作凭据：复用旧地址，旧机已移除、新机未加入
# ---------------------------------------------------------------------------


REUSE = {
    "old_member_id": "a111",
    "new_name": "etcd-1-new",
    "new_peer_url": "https://etcd-1:2380",  # 复用旧机地址
}
REMAINING = BASE_MEMBERS[1:]  # a111 已移除，只剩 b222 / c333


def _continuation_token(body, old_member_id="a111"):
    for t in body["continuation_tokens"]:
        if t["old_member_id"] == old_member_id:
            return t["token"]
    raise AssertionError(f"no token for {old_member_id}")


def test_continuation_token_issued_with_each_goal():
    body = post({"members": BASE_MEMBERS, "replacements": [REUSE]})
    assert body["status"] == "ready"
    assert body["executable_commands"] == ["etcdctl member remove a111"]
    tokens = body["continuation_tokens"]
    assert len(tokens) == 1
    assert tokens[0]["old_member_id"] == "a111"
    assert tokens[0]["new_peer_url"] == "https://etcd-1:2380"
    assert tokens[0]["token"]
    assert body["removed_members"] == []


def test_reuse_url_resume_with_token_after_removal():
    """按预检先移除旧机；新机未加入时用凭据 + 最新成员清单续作（不再 422）。"""
    first = post({"members": BASE_MEMBERS, "replacements": [REUSE]})
    token = _continuation_token(first)

    body = post(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=token)],
        }
    )
    assert body["status"] == "ready"
    assert [s["action"] for s in body["steps"]] == [
        "member_add_learner",
        "member_promote",
    ]
    assert body["executable_commands"] == [
        "etcdctl member add etcd-1-new --peer-urls=https://etcd-1:2380 --learner"
    ]
    # 只有先前已放行移除、且现在不在清单里的旧成员才记为完成移除。
    assert body["removed_members"] == [
        {
            "old_member_id": "a111",
            "new_name": "etcd-1-new",
            "new_peer_url": "https://etcd-1:2380",
        }
    ]
    assert any("完成移除" in w for w in body["warnings"])


def test_reuse_url_resume_token_survives_service_restart():
    """凭据自包含签名：重新加载模块（模拟服务重启）后仍能验证。"""
    import importlib

    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    fresh_module = importlib.reload(sys.modules["app.main"])
    fresh_client = TestClient(fresh_module.app)
    resp = fresh_client.post(
        "/v1/precheck",
        json={
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=token)],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ready"
    assert body["removed_members"][0]["old_member_id"] == "a111"


def test_422_without_token_when_neither_old_id_nor_url_resolves():
    """无凭据时，旧 ID 与新 peer URL 都查不到仍报 422。"""
    detail = _expect_422({"members": REMAINING, "replacements": [REUSE]})
    assert any("continuation_token" in str(d) for d in detail["detail"])


def test_422_token_only_valid_for_original_target():
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    # 换一组目标：旧 ID、新机名或 URL 任一不同都不认。
    for changed in (
        {"old_member_id": "b222", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1:2380"},
        {"old_member_id": "a111", "new_name": "etcd-9-new", "new_peer_url": "https://etcd-1:2380"},
        {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-9:2380"},
    ):
        detail = _expect_422(
            {
                "members": REMAINING,
                "replacements": [dict(changed, continuation_token=token)],
            }
        )
        assert any("只适用于原换机目标" in str(d) for d in detail["detail"])


def test_422_garbage_token():
    detail = _expect_422(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token="v1.xxx.yyy")],
        }
    )
    assert any("续作凭据无效" in str(d) for d in detail["detail"])


def test_two_replacement_groups_keep_verified_progress_separately():
    """两组换机分次执行：逐组保留已核实的移除进度。"""
    g2 = {
        "old_member_id": "b222",
        "new_name": "etcd-2-new",
        "new_peer_url": "https://etcd-2:2380",  # 也复用旧地址
    }
    first = post({"members": BASE_MEMBERS, "replacements": [REUSE, g2]})
    token1 = _continuation_token(first, "a111")
    token2 = _continuation_token(first, "b222")

    # 第一组已执行移除（a111 消失），第二组还没动。
    body = post(
        {
            "members": REMAINING,
            "replacements": [
                dict(REUSE, continuation_token=token1),
                g2,
            ],
        }
    )
    assert body["status"] == "ready"
    assert [m["old_member_id"] for m in body["removed_members"]] == ["a111"]
    # 第二组旧机仍在，移除步骤仍在该组计划中（排在第一组晋升之后，故非眼下可执行）。
    remove_b = [s for s in body["steps"] if s["command"] == "etcdctl member remove b222"]
    assert len(remove_b) == 1
    assert remove_b[0]["executable_now"] is False

    # 两组都移除后，逐组进度都保留：各自的旧成员被记为已移除。
    body = post(
        {
            "members": BASE_MEMBERS[2:],  # 只剩 c333
            "replacements": [
                dict(REUSE, continuation_token=token1),
                dict(g2, continuation_token=token2),
            ],
        }
    )
    assert [m["old_member_id"] for m in body["removed_members"]] == ["a111", "b222"]
    actions = [s["action"] for s in body["steps"]]
    assert actions.count("member_add_learner") == 2
    # 单 learner：同一时刻只能先加一组。
    assert body["steps"][0]["action"] == "member_add_learner"
    assert body["steps"][1]["executable_now"] is False


def test_backfill_new_member_id_after_new_machine_joins():
    """新机加入后凭据 + new_member_id 补填：旧进度保留，余下只移除旧机。"""
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    members_after_join = [
        *REMAINING,
        {
            "id": "d999",
            "peer_url": "https://etcd-1:2380",
            "online": True,
            "is_learner": True,
            "caught_up": True,
        },
    ]
    body = post(
        {
            "members": members_after_join,
            "replacements": [
                dict(REUSE, continuation_token=token, new_member_id="d999")
            ],
        }
    )
    assert body["status"] == "ready"
    assert body["removed_members"][0]["old_member_id"] == "a111"
    # 已核实移除的旧机不会重新出现在计划里；余下是晋升新机。
    assert [s["action"] for s in body["steps"]] == ["member_promote"]
    assert body["executable_commands"] == ["etcdctl member promote d999"]

    # 晋升完成后：凭据 + new_member_id 确认完成，无需操作。
    body = post(
        {
            "members": [
                *REMAINING,
                {
                    "id": "d999",
                    "peer_url": "https://etcd-1:2380",
                    "online": True,
                    "is_learner": False,
                },
            ],
            "replacements": [
                dict(REUSE, continuation_token=token, new_member_id="d999")
            ],
        }
    )
    assert body["status"] == "ready"
    assert body["steps"] == []
    assert body["removed_members"][0]["old_member_id"] == "a111"


def test_without_token_old_id_still_absent_is_not_reported_as_removed():
    """旧 ID 不在清单、但无凭据（且地址已查得到新机）时，不算完成移除。"""
    # 非复用地址场景，旧成员消失但新机已加入（new_member_id 指认）：legacy 路径仍可续作。
    goal = {
        "old_member_id": "a111",
        "new_name": "etcd-1-new",
        "new_peer_url": "https://etcd-1-new:2380",
        "new_member_id": "d999",
    }
    members = [
        *REMAINING,
        {"id": "d999", "peer_url": "https://etcd-1-new:2380", "online": True, "is_learner": False},
    ]
    body = post({"members": members, "replacements": [goal]})
    assert body["status"] == "ready"
    assert body["steps"] == []
    # 未提供凭据：无法证明移除被放行，不冒认“已完成移除”。
    assert body["removed_members"] == []


def test_token_without_authorized_removal_does_not_unlock_422():
    """凭据未确认移除已放行（例如签发于 blocked 回包）时，不能当作完成移除。"""
    from app.continuation import issue_token

    weak = issue_token(
        "a111", "etcd-1-new", "https://etcd-1:2380", removal_authorized=False
    )
    detail = _expect_422(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=weak)],
        }
    )
    assert any("对不上现状" in str(d) for d in detail["detail"])


def test_resume_waits_for_catchup():
    """续作后新机已加入但未追平：status=waiting，晋升有卡点。"""
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    members = [
        *REMAINING,
        {
            "id": "d999",
            "peer_url": "https://etcd-1:2380",
            "online": True,
            "is_learner": True,
            "caught_up": False,
        },
    ]
    body = post(
        {
            "members": members,
            "replacements": [dict(REUSE, continuation_token=token, new_member_id="d999")],
        }
    )
    assert body["status"] == "waiting"
    assert body["executable_commands"] == []
    assert any("尚未追平" in b for b in body["blockers"])
    assert body["removed_members"][0]["old_member_id"] == "a111"


def test_resume_blocked_when_quorum_lost():
    """续作时多数派已受损：返回 blocked 与卡点，不给出可执行命令。"""
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    members = [
        {"id": "b222", "peer_url": "https://etcd-2:2380", "online": True, "is_learner": False},
        {"id": "c333", "peer_url": "https://etcd-3:2380", "online": False, "is_learner": False},
    ]
    body = post(
        {
            "members": members,
            "replacements": [dict(REUSE, continuation_token=token)],
        }
    )
    assert body["status"] == "blocked"
    assert body["steps"] == []
    assert body["executable_commands"] == []
    assert any("未达多数派" in b for b in body["blockers"])
    assert body["removed_members"][0]["old_member_id"] == "a111"


def test_resume_blocked_when_reused_url_held_by_unrelated_voter():
    """续作时复用地址被无关投票成员占用：blocked 并说明地址冲突。"""
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    members = [
        {"id": "b222", "peer_url": "https://etcd-2:2380", "online": True, "is_learner": False},
        {"id": "c333", "peer_url": "https://etcd-3:2380", "online": True, "is_learner": False},
        {"id": "e555", "peer_url": "https://etcd-1:2380", "online": True, "is_learner": False},
    ]
    body = post(
        {
            "members": members,
            "replacements": [dict(REUSE, continuation_token=token)],
        }
    )
    assert body["status"] == "blocked"
    assert any("e555" in b and "占用" in b for b in body["blockers"])


def test_two_groups_resume_and_backfill_independently():
    """两组都移除后：第一组新机加入并补填 new_member_id，第二组仍可续作。"""
    g2 = {
        "old_member_id": "b222",
        "new_name": "etcd-2-new",
        "new_peer_url": "https://etcd-2:2380",
    }
    first = post({"members": BASE_MEMBERS, "replacements": [REUSE, g2]})
    token1 = _continuation_token(first, "a111")
    token2 = _continuation_token(first, "b222")

    members = [
        {"id": "c333", "peer_url": "https://etcd-3:2380", "online": True, "is_learner": False},
        {
            "id": "d999",
            "peer_url": "https://etcd-1:2380",
            "online": True,
            "is_learner": True,
            "caught_up": True,
        },
    ]
    body = post(
        {
            "members": members,
            "replacements": [
                dict(REUSE, continuation_token=token1, new_member_id="d999"),
                dict(g2, continuation_token=token2),
            ],
        }
    )
    # 第一组已核实移除 + 新机已加入（待晋升）；第二组旧机已核实移除、新机待加入。
    assert [m["old_member_id"] for m in body["removed_members"]] == ["a111", "b222"]
    assert body["steps"][0]["command"] == "etcdctl member promote d999"
    assert any(
        s["command"]
        == "etcdctl member add etcd-2-new --peer-urls=https://etcd-2:2380 --learner"
        and s["executable_now"] is False
        for s in body["steps"]
    )
    # 回包继续签发新凭据，可链式续作。
    assert {t["old_member_id"] for t in body["continuation_tokens"]} == {"a111", "b222"}


def test_chained_token_from_resume_response_still_works():
    """续作回包里的新 token 可继续用于后续步骤（链式续作）。"""
    token = _continuation_token(post({"members": BASE_MEMBERS, "replacements": [REUSE]}))
    resumed = post(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=token)],
        }
    )
    new_token = _continuation_token(resumed)
    body = post(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=new_token)],
        }
    )
    assert body["status"] == "ready"
    assert body["removed_members"][0]["old_member_id"] == "a111"


def test_token_of_other_group_is_rejected_for_this_group():
    """两组各自的凭据不能串用。"""
    g2 = {
        "old_member_id": "b222",
        "new_name": "etcd-2-new",
        "new_peer_url": "https://etcd-2:2380",
    }
    first = post({"members": BASE_MEMBERS, "replacements": [REUSE, g2]})
    token2 = _continuation_token(first, "b222")
    detail = _expect_422(
        {
            "members": REMAINING,
            "replacements": [dict(REUSE, continuation_token=token2)],
        }
    )
    assert any("只适用于原换机目标" in str(d) for d in detail["detail"])
