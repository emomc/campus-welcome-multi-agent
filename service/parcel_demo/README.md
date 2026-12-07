# 合成包裹流程

这是本地 SQLite 演示。`DEMO-A` 和 `DEMO-B` 为合成学生身份，运单必须以 `DEMO-` 开头。报价固定为演示路线 3 千克、17 元、预计 24 小时。示例入口使用临时数据库，退出时清理。

```powershell
python -B service/parcel_demo/parcel_demo.py
python -B -m unittest discover -s service/parcel_demo -v
```

| 方法 | 调用方与结果 |
| --- | --- |
| `quote(owner, request_id)` | 演示学生获取报价和 `quote_id`。同一身份和请求 ID 重试返回保存的快照。 |
| `confirm(owner, waybill, quote_id=…)` | 演示学生确认已寄。创建待核验寄件，可省略报价引用。 |
| `track(waybill, event)` | 演示操作员注入合成轨迹。`pending` 等待核验，`picked_up`、`in_transit` 或 `carrier_delivered` 可核验承运商已接收，在同一事务内创建一条待分配调度。 |
| `assign(shipment_id, pickup_point, pickup_window, building, request_id=…)` | 演示后勤设置领件点、窗口和楼栋。`request_id` 可选。 |
| `receive(shipment_id)` | 演示后勤确认收件，将已分配调度更新为可领取。 |
| `pickup(owner, shipment_id)` / `status(owner, shipment_id)` | 当前演示学生确认领取或查询自己的状态。其他演示身份查询不到该记录。 |

SQLite 对报价 `(owner, request_id)`、寄件 `(carrier, waybill)`、调度 `shipment_id` 设置唯一约束。并发确认由事务串行处理。同一学生重试保留首条寄件记录和报价关联，其他学生触发 `OwnershipConflict`。后续或乱序承运商事件保留既有调度状态。`carrier_delivered` 表示承运商轨迹，校园 `receive` 单独记录入库。

每次分配使用同一寄件内唯一的 `request_id`，重试时沿用该值。标识长度为 1–64 个字符，可用英文字母、数字、下划线和连字符。相同请求重试返回当前调度状态并保留后来设置的地点。同一标识携带不同分配内容会抛出 `ValueError`。省略标识时按现有规则直接分配。

在超星中，现有 EMC MCP 继续提供查询。将显式确认、经授权的当前学生身份、结构化核验结果分别接入登记和调度步骤。将 `track`、`assign`、`receive` 对应的动作限制在经校验的服务或后勤角色。若启用表单同步，按 `shipment_id` 更新同一条调度记录并保留后勤填写的状态，超时重试使用原键。对 `OwnershipConflict` 统一提示人工核对。这个演示的固定身份仅用于测试所有权判断，连接正式数据时需要超星会话身份、授权核验和校方领件配置。顺丰电话号码后四位属于临时查询输入，寄件和调度表只保存核验结果。
