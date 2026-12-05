# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 校准材料双人签认

校准登记缺少独立复核环节，因此校准材料不能「登记即确认」。计量员（登记人）录入设备校准材料后，必须由**另一位**合格检修复核员独立签认，归集批次才能关联并使用这份校准依据。

- 职责分离：登记人不能代签；只有复核员目录内「合格」的检修复核员可签认或改办；未授权角色（访客等）只读；复核资格只覆盖分配给该复核员的设备（传感器编号）或桥段（安装桥段），见 `app/services/review_auth.py`。
- 签认回执写明复核员**实际看过的系数**（`实签系数`）、系数版本、授权范围依据与幂等键；回执不可变。重发同一双人签认只返回同一份回执（`重发=true`），不新增记录。
- 更正草案与签认并发：登记人提交新系数草案会产生新版本并把记录置为「待复核」；复核员若仍按旧版本签认会被 HTTP 409 拒绝，原签认回执仍可核对。复核员实际看过新系数后再签认，形成新版本回执。
- 归集批次生成（`POST /api/review/agg-batches`）强制校验签认门槛，按计量签认凭据中的**实签系数**计算 `采读数 × 实签系数`，并在批次上留存校准编号、回执编号与系数版本。只登记未复核、或存在待复核更正的记录会被 HTTP 409 拒绝，拒用原因中给出 `可补审=true` 与补审入口，不能进入送审批次。
- 已归集使用的确认记录可按原版本回执复算（`POST /api/review/agg-batches/{id}/recalculate`），复算结果与批次原始数值一致，并对照当前最新版本。

```sh
# 查询复核员资格与授权的设备/桥段
curl http://127.0.0.1:8000/api/review/scopes/RV-1001
# 计量员登记校准材料（登记人/登记人角色随材料留存）
curl -X POST http://127.0.0.1:8000/api/intake/calibration -H 'Content-Type: application/json' \
  -d '{"传感器编号":"SENS-1001","校准方法":"标准砝码法","校准系数":"1.04","登记编号":"CAL-01","登记人":"MET-0002","登记人角色":"计量员"}'
# 另一位合格复核员在授权范围内签认，回执记录其实看系数
curl -X POST http://127.0.0.1:8000/api/review/calibrations/4/signoff -H 'Content-Type: application/json' \
  -d '{"登记人":"MET-0002","复核员":"RV-1001","实看系数":"1.04"}'
# 登记人提交系数更正草案（与签认并发时按版本号冲突处理）
curl -X POST http://127.0.0.1:8000/api/review/calibrations/4/amendments -H 'Content-Type: application/json' \
  -d '{"操作人":"MET-0002","操作人角色":"计量员","草案系数":"1.06","原因":"复测调整"}'
# 不可变签认回执与版本历史
curl http://127.0.0.1:8000/api/review/calibrations/4/signoffs
# 生成归集批次：按实签系数算值并留存校准编号；未复核记录返回 409 可补审原因
curl -X POST http://127.0.0.1:8000/api/review/agg-batches -H 'Content-Type: application/json' \
  -d '{"values":{"覆盖桥段":"SEG-A01","时间窗口":"2026-12","采读数":"100","校准编号":"CAL-01"}}'
# 历史批次按原版本回执复算
curl -X POST http://127.0.0.1:8000/api/review/agg-batches/5/recalculate
```
