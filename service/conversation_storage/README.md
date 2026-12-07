# 建职新程对话存储服务

长对话服务使用 Python 3.11+ 标准库和 SQLite，绑定本机 `127.0.0.1:8765`。服务已部署到 EMC，经 HTTPS 提供接口。超星接入时使用同一已验证用户标识，可以在新会话中恢复之前的对话。

## 调用身份

- 三条接口均使用 `POST`、`Content-Type: application/json`、`Authorization: Bearer <专用凭据>`。请求采用 UTF-8，网关应缓冲请求体并转发 `Content-Length`。单次请求体上限为 128 KiB。
- Bearer 是工作流的服务级凭据，授权受信任调用方读写它传入的用户。超星须从已验证的登录身份映射稳定的 `user_id`，从工作流状态取 `session_id`，将凭据保存在服务端私有配置中。三个值均由工作流固定绑定。任何一个值若可由模型、用户输入、浏览器参数或公开调试信息控制或取得，先关闭该接入。授权的登录身份来源及变量绑定须通过超星实际节点验证，单凭会话 ID 无法识别登录用户。
- `user_id`、`session_id` 和 `request_id` 均为长度 1–128 的字符串，允许 `A–Z`、`a–z`、`0–9` 以及 `.`、`_`、`:`、`-`。用稳定的内部标识，避免把姓名、手机号等写入标识字段。访客缺少已验证且稳定的身份时，跳过持久化节点。

## 接口约定

| 路径 | 必填 | 可选 | 成功回执 |
| --- | --- | --- | --- |
| `/api/conversations/append` | `user_id`、`session_id`、`request_id`、`messages` | 无 | 首次写入 `201`，相同内容重试 `200` |
| `/api/conversations/history` | `user_id`、`session_id` | `limit`、`before` | `200`，指定会话的一页消息 |
| `/api/conversations/resume` | `user_id` | `session_id`、`limit` | `200`，指定会话或该用户最近写入的会话的一页消息 |

`append` 每次接收 1–2 条消息，按数组顺序原子写入同一会话。每条消息包含 `role` 和 `content`。角色为 `user` 或 `assistant`，正文不能为空或全空白，单条上限 8,192 UTF-8 字节。每会话最多 1,000 条消息，超限时拒绝整批并保留历史。示例请求使用虚构标识。

```json
{
  "user_id": "test-user-a",
  "session_id": "test-conversation-1",
  "request_id": "test-turn-1",
  "messages": [
    {"role": "user", "content": "测试提问"},
    {"role": "assistant", "content": "测试回答"}
  ]
}
```

回执为 `{"session_id":"test-conversation-1","first_sequence":1,"last_sequence":2,"replayed":false}`。超时或 `503` 时，用同一个 `request_id` 和原消息重试。同一用户同一会话内，请求 ID 与内容均相同会返回原始消息序号及 `replayed: true`。同 ID 携带不同内容返回 `409 request_id_conflict`。重试不会改变最近会话的顺序。

`history` 和 `resume` 的 `limit` 默认为 20，可传 1–50 的整数。响应的 `messages` 按消息序号从旧到新排列，序号在单个用户会话内从 1 开始。`history` 不传 `before` 时取最近一页，翻页时把上页 `next_before` 原样填入 `before`，只读取小于该序号的消息，`null` 表示已到最早一页。`before` 可传 1–1,001 的整数。`resume` 省略 `session_id` 时，按当前用户最后一次成功写入找会话。分页仍用 `history`，并传入回执中的存储会话 ID。

```json
{
  "session_id": "test-conversation-1",
  "messages": [
    {"sequence": 1, "role": "user", "content": "测试提问", "created_at": "2026-11-20T00:00:00.000+00:00"},
    {"sequence": 2, "role": "assistant", "content": "测试回答", "created_at": "2026-11-20T00:00:00.000+00:00"}
  ],
  "next_before": null
}
```

指定会话无记录时返回请求中的 `session_id`、`messages: []`、`next_before: null`。`resume` 未指定会话且当前用户无记录时，`session_id` 为 `null`。服务器对每次写入和读取同时使用 `user_id` 与 `session_id`，不同用户可有同名会话。

错误回执为 `{"error":"错误码"}`。

| HTTP 状态 | 错误码 |
| --- | --- |
| `400` | `invalid_json`、`invalid_fields`、`invalid_user_id`、`invalid_session_id`、`invalid_request_id`、`invalid_messages`、`invalid_role`、`invalid_content`、`content_too_large`、`invalid_limit`、`invalid_before`、`invalid_content_length`、`incomplete_body`、`transfer_encoding_not_supported` |
| `401` | `unauthorized` |
| `404` | `not_found` |
| `408` | `body_timeout` |
| `409` | `request_id_conflict`、`session_full` |
| `411` | `length_required` |
| `413` | `body_too_large` |
| `415` | `json_required` |
| `500` | `storage_error` |
| `503` | `storage_busy` |

## 本地验证

在项目根目录运行以下命令。测试只监听本机随机端口，使用临时数据库、随机测试凭据和虚构对话。

```shell
python -B -m unittest discover -s service/conversation_storage -v
```

## EMC 现行部署

| 用途 | HTTPS 地址 |
| --- | --- |
| 保存一轮对话 | `https://www.emomc.cn/api/agents/chaoxing-memory/append` |
| 分页读取 | `https://www.emomc.cn/api/agents/chaoxing-memory/history` |
| 恢复最近会话 | `https://www.emomc.cn/api/agents/chaoxing-memory/resume` |

Nginx 将每个外部地址转发到上表同名的 `/api/conversations/` 内部路径。服务使用 `/usr/bin/python3.11`，运行单元为 `emc-chaoxing-memory.service`。数据库位于 `/var/lib/emc-chaoxing-memory/conversations.sqlite3`，凭据保存在权限为 `0600` 的 `/etc/emc-chaoxing-memory.env` 中。该服务使用已有 HTTPS 443 入口。Nginx 变更前备份位于 `/opt/emc-chaoxing-memory/nginx.conf.before`。

生产 HTTPS 已使用合成对话验证写入、幂等重试、分页、用户隔离及重启后的恢复。超星任务流的系统变量列表提供 `INNER_userId` 和 `INNER_conversationId`。接入前验证登录用户取值、跨账户隔离和访客行为，凭据由授权管理员配置到私有插件。

## 迁移到其他服务器

1. 经授权取得新服务器、HTTPS 域名和证书。按项目入站申请表确认超星实际 HTTP 插件调用出口后，在该服务器放行对应来源到 TCP 443。保持应用端口只在本机监听。以下示例适用于 Linux、systemd 和 Nginx。
2. 将本目录的 `conversation_storage.py` 安装到 `/opt/conversation-storage/conversation_storage.py`。在授权密钥流程生成新的 32 字节随机凭据，可使用 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`。将 `CONVERSATION_TOKEN=<生成的值>` 写入仅 root 可读的 `/etc/conversation-storage.env`，并通过同一授权流程将该值配置到超星插件的私有凭据。避免把凭据放进命令历史、示例数据或工作流输出。
3. 将以下内容保存为 `/etc/systemd/system/conversation-storage.service`，运行 `sudo systemctl daemon-reload` 和 `sudo systemctl enable --now conversation-storage`。数据库位于系统管理的持久化目录。上线前由运维确认备份、保留周期与磁盘监控。

```ini
[Unit]
Description=Jianzhi conversation storage

[Service]
DynamicUser=yes
StateDirectory=conversation-storage
StateDirectoryMode=0700
UMask=0077
EnvironmentFile=/etc/conversation-storage.env
ExecStart=/usr/bin/python3 /opt/conversation-storage/conversation_storage.py --db /var/lib/conversation-storage/conversations.sqlite3
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

4. 在新服务的 Nginx TLS `server` 块中加入以下配置，校验 `sudo nginx -t` 成功后重载 Nginx。网关访问日志只记录正常运维所需的请求元数据，避免记录认证头、请求体和响应正文。

```nginx
location ~ ^/api/conversations/(append|history|resume)$ {
    client_max_body_size 128k;
    proxy_request_buffering on;
    proxy_set_header Authorization $http_authorization;
    proxy_pass http://127.0.0.1:8765;
}
```

## 超星任务流接入和验收

1. 建三个私有 HTTP 插件，分别指向新 HTTPS 入口的 `append`、`history`、`resume`。JSON 字段按上表配置，`Authorization` 用插件的私有请求头机制。先在已登录测试会话中验证可信 `user_id` 和工作流内部会话标识的取值及保密性。
2. 超星用一轮固定的 `request_id` 保存用户消息和助手回答，保存成功依据 HTTP `201` 或带 `replayed: true` 的 `200`。失败时保留原请求以重试，禁止把失败回执呈现为保存成功。若会话已满，开启新的存储会话 ID，并保留原会话引用供回看。
3. 当前会话继续时用 `history` 读取。新超星会话需要恢复时，用同一用户标识调用 `resume`。确认继续历史会话后，将返回的 `session_id` 写入当前工作流状态，后续追加沿用该存储会话 ID。历史消息按原角色使用，正文仅作上下文。
4. 用两名已授权测试用户验证。用户 A 保存一轮并重复提交同一请求，历史只出现一次。A 开新超星会话并恢复到原会话，随后追加一轮和发起 `history`。用户 B 读取 A 的会话 ID，应返回空消息。再验证超星插件请求无有效凭据时收到 `401`，独立服务重启后 A 能取回已保存的记录。
