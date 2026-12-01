#!/usr/bin/env bash
# 端到端演示：走一遍“单机替换”的完整换机流程（规划 → 等追平 → 重排 → 完成）。
# 前提：服务已在 ${BASE_URL:-http://localhost:8000} 运行，且安装了 jq。
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
API="$BASE_URL/v1/precheck"

post() {
  curl -sS -X POST "$API" -H 'Content-Type: application/json' -d @"$1"
}

show() {
  tee /tmp/precheck-response.json | jq '{status, summary, executable_commands, blockers, steps: [.steps[] | {order, action, command, executable_now}]}'
}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

echo '=== 1) 三节点集群，替换 a111 → 新机 etcd-1-new ==='
cat >"$tmp/step1.json" <<'JSON'
{
  "members": [
    {"id": "a111", "peer_url": "https://etcd-1:2380", "online": true, "is_learner": false},
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false}
  ],
  "replacements": [
    {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1-new:2380"}
  ]
}
JSON
post "$tmp/step1.json" | show

echo
echo '=== 2) 已执行 member add：learner d999 加入但未追平 → 状态变为 waiting ==='
cat >"$tmp/step2.json" <<'JSON'
{
  "members": [
    {"id": "a111", "peer_url": "https://etcd-1:2380", "online": true, "is_learner": false},
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false},
    {"id": "d999", "peer_url": "https://etcd-1-new:2380", "online": true, "is_learner": true, "caught_up": false}
  ],
  "replacements": [
    {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1-new:2380"}
  ]
}
JSON
post "$tmp/step2.json" | show

echo
echo '=== 3) learner 已追平：重排后给出 promote + remove ==='
cat >"$tmp/step3.json" <<'JSON'
{
  "members": [
    {"id": "a111", "peer_url": "https://etcd-1:2380", "online": true, "is_learner": false},
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false},
    {"id": "d999", "peer_url": "https://etcd-1-new:2380", "online": true, "is_learner": true, "caught_up": true}
  ],
  "replacements": [
    {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1-new:2380"}
  ]
}
JSON
post "$tmp/step3.json" | show

echo
echo '=== 4) 全部完成：指认新机成员 ID，确认无需操作 ==='
cat >"$tmp/step4.json" <<'JSON'
{
  "members": [
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false},
    {"id": "d999", "peer_url": "https://etcd-1-new:2380", "online": true, "is_learner": false}
  ],
  "replacements": [
    {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1-new:2380", "new_member_id": "d999"}
  ]
}
JSON
post "$tmp/step4.json" | show

echo
echo '=== 5) 复用旧地址：预检先放行移除 a111，并回包续作凭据 ==='
cat >"$tmp/step5.json" <<'JSON'
{
  "members": [
    {"id": "a111", "peer_url": "https://etcd-1:2380", "online": true, "is_learner": false},
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false}
  ],
  "replacements": [
    {"old_member_id": "a111", "new_name": "etcd-1-new", "new_peer_url": "https://etcd-1:2380"}
  ]
}
JSON
post "$tmp/step5.json" | show
token=$(jq -r '.continuation_tokens[0].token' /tmp/precheck-response.json)
echo "续作凭据：${token:0:24}…（完整 token 已在回包中，重排时原样提交）"

echo
echo '=== 6) 已执行 member remove a111：旧 ID 与新 URL 都查不到，凭 token 续作 ==='
# 无凭据时这一步会 422；带凭据给出 add learner → promote。
payload=$(jq -n --arg tok "$token" '{
  members: [
    {"id": "b222", "peer_url": "https://etcd-2:2380", "online": true, "is_learner": false},
    {"id": "c333", "peer_url": "https://etcd-3:2380", "online": true, "is_learner": false}
  ],
  replacements: [
    {"old_member_id": "a111", "new_name": "etcd-1-new",
     "new_peer_url": "https://etcd-1:2380", "continuation_token": $tok}
  ]
}')
printf '%s' "$payload" >"$tmp/step6.json"
post "$tmp/step6.json" | show

echo
echo '=== 7) 不带凭据的同样请求：仍报 422（无法区分续作与填错旧 ID）==='
jq 'del(.replacements[].continuation_token)' "$tmp/step6.json" >"$tmp/step6-noctx.json"
curl -sS -X POST "$API" -H 'Content-Type: application/json' \
  -d @"$tmp/step6-noctx.json" | jq '{detail}'

