# 金属架归还后的可用容积与空架调拨

fixtures/site.json 登记场地和设备约定，fixtures/shift.ndjson 保存本地合成班次。所有设备、实物和数值用于演练。

## 设备约定

tare 和 plates 分别表示空架和可拆配件重量 kg，depth 用 m。层数相同可能有不同内架，早站只能取外层或获得已实际解嵌的架。receipt 关联实际接收的架，reuse 是田头再次领取。

## 模块

| 文件 | 职责 |
| --- | --- |
| `feed.py` | 现场模拟读口：回环 HTTP 回放班次事件（读码器、称量、深度探头、交接单），`/outbox` 记录发往设备的指令信封 |
| `recycle.py` | 纯判定引擎 `TruckSession`：不联网、不落盘，按事件重建每摞证据范围、每架责任与整车装载 |
| `service.py` | 联网回收复投服务（默认 9070）：多车次会话、事件录入、状态查询、指令生成 |
| `poller.py` | 连接 `feed.py` 与 `service.py` 的轮询客户端：游标续读、重连补报、指令回发 |

换下一车用新 truck 建档；换架规格在建档时随 `site` 提交即可，会话之间完全隔离。

## 判定口径

每个架有三个可同时成立的标志，对应现场三种查询：

* **adjustable 可调**：实际归还、空架已证实、当前可取且未再领用；
* **pending 待核**：证据链有缺口（底板未拆、内部身份仅靠推断、空架未证实、单据被更正走、重量残差未解释、到站取不出等）；
* **returned 实际归还**：更正后的交接单仍指向该架，且实物证据与单据一致。

关键规则：

1. **套叠几何**：深度读数 ÷ 单架 depth 必须为整数层，且不超过规格 `max_stack`；混规格不能共摞，直接判冲突。
2. **内部身份**：深度探头一次只能看到最外一架。只有射频读码人数、深度层数、嵌套顺序、已知底板、整秤重量和台账彼此吻合，才认定内部架已收；缺射频或缺顺序一律 `inferred/unseen`，不得判收。
3. **重连补报**：`rfid_late` 携带历史轮次号，证据挂回原轮次车位，**不能凭当前车位判给另一车**。
4. **空架证据**：可拆底板未拆（`plate unresolved`）即否定空架；整秤重量与台账相同不足以证明内部架空架，必须有单架扫码称量或完整证据链。
5. **未知底板余量**：整秤重量存在正向残差且无法由已知底板解释时，摞标记 `provisional`，不得先标全空，装载按保守口径处理。
6. **到站可取性**：内层架被外层堵住；结合 `stack_order` 与 `unstow` 计算每架最早可取站点，早于该站的交付计划产生冲突，嵌套中被堵的架不能先给早一站。
7. **限重**：按完整装载合计核对 `max_kg`，给出余量；`provisional` 摞存在时整车载重标注为暂定。
8. **责任转移**：市场的归还责任以实际接收（更正后的交接单）和复投（reuse）为准。混摞中某架待查不影响独立空架（如 fixture 的 R3）交到田里。
9. **更正处理**：单据更正后，旧架若已再次领用必须回查实际领用（`audit_issuance`）；未用架可把复投资格让给别的田（`release_qualification`，`transferable=true`）。
10. **预留不等于确认**：`reserve` 只是意向，架可调时 `confirmable` 才为真。

## 服务路由

```
POST /trucks                       建档：{"truck", "site"?}（省略 site 用 fixtures/site.json）
POST /trucks/<id>/events           录入事件批次，按 cursor 去重，冲突返回 422
GET  /trucks/<id>/report           完整判定报告
GET  /trucks/<id>/racks?state=…    查货架：adjustable | pending | returned
GET  /trucks/<id>/stacks           各摞证据范围与暂定标记
GET  /trucks/<id>/load             限重、余量、暂定载重
GET  /trucks/<id>/drops            按卸架顺序的到站可行性
GET  /trucks/<id>/corrections      更正动作：回查领用或资格让渡
GET  /trucks/<id>/reservations     田头预留及可否确认
GET  /trucks/<id>/commands         待发设备指令（reread/status）
GET  /trucks                       已建档车次
```

## 班次回放与联网运行

Python 3.11 或更新版本即可运行，依赖为标准库。

```bash
python3 -m unittest -v          # 全部规则与 HTTP 端到端测试

python3 feed.py serve --port 9065                     # 现场读口
python3 service.py --port 9070                        # 回收复投服务
python3 poller.py T-1 --watch 2                       # 持续值守续读
# 或单次跑到读口无新事件：
python3 poller.py T-1
```

poller 把游标和已发指令指纹持久化在 `--state` 文件（默认 poll-state.json），进程重启不漏读、不重复判收、不重复发指令。每行事件都有 cursor、event 和原始位置项 values；GET /observations 的 after 为最后读到的游标。POST /outbox 用 HTTP 202 确认信封已记录，本地发件记录不代表现场设备已完成动作。

## 事件词汇（values 顺序）

| event | values |
| --- | --- |
| expected | 架号, 规格, 台账站点 |
| rfid / rfid_late | 读码器, 轮次, [架号…]（late 为重连补报的历史轮次） |
| offline / online | 读码器, 轮次 |
| depth | 车位, 轮次, outer_only, 深度 m |
| weigh | 车位, 轮次, 整摞 kg |
| scan | 车位, 轮次, 架号, 单架 kg |
| plate | 车位, 架号, unresolved/removed/none |
| stack_order | 车位, [外→内架号顺序] |
| unstow | 车位, 架号, 解嵌时机（如 after_early） |
| receive | 站点, 架号, 交接单号 |
| correction | 交接单号, 新架号 |
| reserve / reuse | 田块, 架号 |
