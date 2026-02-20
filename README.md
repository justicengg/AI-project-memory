# T-20260220-002 MVP: 跨平台记忆同步系统（适配层）

当前交付：3 个 API + 文件存储 + 幂等去重 + 可解释检索排序。

## 启动

```bash
cd /Users/sikaijiang/Desktop/AI-project
python3 app.py
```

可选环境变量：

- `MEMORY_DATA_ROOT`：记忆文件根目录（默认 `./data/memory_store`）
- `MEMORY_DB_PATH`：SQLite 索引路径（默认 `./data/memory_store/index.db`）
- `AGENT_ROLE_ALLOWLIST`：角色白名单（逗号分隔，默认 `im,coding`）
- `HOST`：默认 `0.0.0.0`
- `PORT`：默认 `8080`

## 1) 写入 API

`POST /memories`

必填：`user_id`, `agent_role`, `type(content|note|spec)`, `content`, `idempotency_key`

选填：`project_id`(默认 `global`), `visibility`(默认 `both`), `scope`, `source`, `tags`

返回：`memory_id`, `canonical_path`, `ts`, `deduped`

文件路径规则：

`/users/{user_id}/agents/{agent_role}/projects/{project_id}/mem/{yyyy-mm}/{tsCompact}-{uuid}.{type}.md`

说明：

- 文件名 UUID 使用 v7-like 时间有序格式
- Front-matter 存 metadata，正文存 `content`
- `idempotency_key` 在 `(user_id, agent_role, project_id)` 维度去重

示例：

```bash
curl -X POST 'http://127.0.0.1:8080/memories' \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id":"u1",
    "agent_role":"im",
    "project_id":"p-alpha",
    "type":"note",
    "content":"Decision: use polling first",
    "visibility":"both",
    "scope":"decision",
    "source":"slack",
    "tags":["decision","sync"],
    "idempotency_key":"im-20260220-001"
  }'
```

## 2) 检索 API

`GET /memories:searchByProject?project_id=...&query=...&visibility=...&limit=...&time_range=...`

返回包含：

- `hits[]`
- `why_hit[]`
- `applied_filters`
- `searched_paths[]`
- `engine_trace_id`

why_hit.reasons 支持：`semantic | keyword | recency`

评分：`semantic*0.7 + keyword*0.2 + recency*0.1`

`time_range` 目前支持：`7d`, `30d`, `12h` 这类格式。

## 3) 拉取 API（Polling）

`GET /memories?updated_since=...&project_id=...&agent_role=...&limit=...`

返回：

- `memories[]`
- `next_cursor`（毫秒时间戳）
- `engine_trace_id`

说明：

- MVP 无 webhook，仅 polling
- 用 `next_cursor` 作为下一轮 `updated_since`

## 验收映射

- IM 写 decision，coding 用同 `project_id` 搜索可命中（含 `why_hit`）
- coding 写 note/spec，IM 可搜索命中
- 同 project 多次写入，结果按 `score + recency` 可解释排序
