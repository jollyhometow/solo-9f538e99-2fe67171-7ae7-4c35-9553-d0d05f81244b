# etcd 换机预检（FastAPI）

给 Kubernetes 值班员用的 etcd 成员换机预检服务：提交**当前成员现状**和**最多两组换机目标**，
返回满足安全约束的**操作顺序**和**眼下可执行的 etcdctl 命令**；需要等 learner 追平或
找不到安全顺序时，给出明确的卡点说明。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs ，在 POST /v1/precheck 下选择内置示例直接 Try it out
```

内置示例覆盖：单机替换、复用旧机 peer URL、两组替换串行、等待追平、部分执行后重排、
成员掉线后重排、多数派受损、新机已加入后的指认，以及**续作**（复用旧地址时旧机已移除、
新机尚未加入，凭 `continuation_token` 重排 / 新机加入后补填 `new_member_id`）。

本地开发（无需 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
# 命令行演示完整换机流程（需 jq）：
./scripts/demo.sh
```

## 接口

### `POST /v1/precheck`

请求体：

| 字段 | 说明 |
| --- | --- |
| `members[]` | 当前全部成员：`id`、`peer_url`、`online`、`is_learner`、`caught_up`（learner 是否追平） |
| `replacements[]` | 最多两组：`old_member_id`、`new_name`（已连通的新机）、`new_peer_url`、可选 `new_member_id`、可选 `continuation_token`（续作凭据） |

响应要点：

| 字段 | 说明 |
| --- | --- |
| `status` | `ready` 有当前可执行步骤；`waiting` 有计划但需等追平；`blocked` 找不到安全顺序 |
| `steps[]` | 安全操作顺序，每步含 `command`（etcdctl）、`executable_now`、`blockers` |
| `executable_commands` | 眼下可执行的 etcdctl 命令 |
| `blockers` / `warnings` | 卡点说明（等追平、地址被占、多数派不足等）/ 提醒 |
| `quorum` | 投票成员总数、在线数、多数派要求、当前是否满足 |
| `continuation_tokens[]` | 每组目标的续作凭据（`old_member_id` + `new_name` + `new_peer_url` + `token`） |
| `removed_members[]` | 经凭据确认、先前已放行移除且现在不在清单里的旧成员 |

### 安全约束（判定规则）

1. **多数派**：初始状态及每一步执行后，在线投票成员数都须 `> 投票成员总数 / 2`，否则该步不允许。
2. **单 learner**：同一时刻最多一个 learner；两组替换会自动串行（前一组晋升后，后一组才加入）。
3. **追平才能晋升**：learner 未提交 `caught_up=true` 时，晋升步骤标记卡点并给出核对命令
   （`etcdctl endpoint status --cluster -w table`）。
4. **地址腾出**：新机的 `peer_url` 被占用时，先安排移除占用者再加入（复用旧机地址的常见场景）。

### 新机识别与 `new_member_id`

- 新机按 `new_peer_url` 在成员列表中识别；learner 持有者直接认作加入中的新机。
- 若持有者是**投票成员**，无状态快照无法区分“新机已直接加入”与“地址被无关成员占用”，
  一律按冲突处理（`blocked`），绝不误判“替换完成”。确认是新机时，在替换目标里提交
  `"new_member_id": "<该成员ID>"` 即可消除歧义。新机加入后可随时补填。

### 续作：复用旧地址的“旧机已移除、新机未加入”空窗

复用旧机 peer URL 时，预检会先放行 `member remove`；执行后旧 ID 和新 URL 都不在成员清单里。
此时**仅凭快照无法区分“按预检续作”与“旧成员 ID 填错”**，无凭据的请求仍返回 422。

每次预检回包的 `continuation_tokens[]` 里都有每组目标的续作凭据，重排时把它放进该组替换目标的
`continuation_token` 字段，并提交**最新成员清单**即可继续：

1. 凭据是 HMAC 签名的自包含 token，服务不保存状态，**服务重启后仍可验证**。
2. 凭据只适用于**原换机目标**——旧成员 ID、新机名、新 peer URL 三者都一致才认；
   换目标或篡改一律 422。
3. 只有**先前已放行移除**（签发凭据时该组移除步骤在计划中 / 已确认）且**现在不在清单里**的
   旧成员，才计入 `removed_members`（已完成移除）；仅旧 ID 查不到不算。
4. 两组换机分次执行时，逐组各用各的 token，已核实的移除进度分别保留。
5. 新机加入后可补填 `new_member_id`，结合凭据继续（或确认完成）。

签名密钥来自环境变量 `PRECHECK_CONTINUATION_SECRET`；未配置时用内置固定默认值，
因此重启 / 重新部署后凭据继续有效。生产环境请显式配置并保管好该值。

### 重排（无状态设计）

服务不保存任何状态。执行了部分操作、或有成员掉线后，把 `etcdctl member list` /
`endpoint status` 看到的**最新现状**重新提交，即按现状重排余下步骤（需要时带上
`continuation_token`）。典型流程见 `scripts/demo.sh` 或 `/docs` 中的 `replan-*` /
`resume-*` 示例。

## 测试

```bash
pip install -r requirements.txt pytest httpx
pytest
```

## 项目结构

```
app/
  main.py         # FastAPI 入口、输入校验、/docs 演示示例
  planner.py      # 纯逻辑：多数派判定、BFS 安全顺序搜索、卡点诊断
  service.py      # 把计划渲染成步骤 / etcdctl 命令 / 卡点说明、签发续作凭据
  continuation.py # 续作凭据的签发与校验（HMAC，自包含、无状态）
  schemas.py      # 请求 / 响应模型
tests/            # 规划器单测 + 凭据单测 + API 测试
scripts/demo.sh   # 命令行端到端演示（含续作与无凭据 422）
```

## 已知限制 / 待补项

- `etcdctl` 命令未带 `--endpoints` / 证书参数，默认值班环境已配置好 `ETCDCTL_*` 环境变量。
- “追平”由提交方通过 `caught_up` 断言，服务不主动查询集群（保持无状态）；可后续接
  Prometheus / endpoint status 做自动核对。
- 续作凭据为无状态签名 token，**没有有效期与吊销机制**：只要目标三项一致就长期可用。
  它只证明“该目标曾被放行移除”，不能证明中途没人手工改过集群；如需强审计，可后续加入
  过期时间、一次性序号或服务端吊销表。
- 凭据未配置 `PRECHECK_CONTINUATION_SECRET` 时使用内置默认密钥，任何拿到源码的人都能
  伪造；生产环境必须显式配置。
- 集群里已存在与本次替换无关的 learner 时，只给出处置建议（晋升/移除），不代为编排进计划。
- 一次最多两组替换（与单 learner 约束匹配）；更大规模批量换机需分批提交。
- 成员离线/上线变化以提交的现状为准，规划不做跨步骤的故障注入推演。
