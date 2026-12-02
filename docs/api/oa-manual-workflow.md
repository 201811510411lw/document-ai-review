# OA 人工流程操作

机器人节点接收自动审核结果的 `/api/bicallback/result` 与人工审批、退回分开。
企微工作台人工操作通过 OA 标准流程接口，以实际审核人的 OA 身份执行。

## 身份映射

后端只使用已验证的企微登录会话 `external_id`，不接受请求体提供 OA 用户 ID，也不按姓名匹配。
使用 `OA_SOURCE_MYSQL` 只读查询：

```sql
SELECT ID, LOGINID, LASTNAME
FROM hrmresource
WHERE BINARY LOGINID = BINARY %s
LIMIT 2;
```

`%s` 是驱动绑定参数，例如 `('LSYM006063',)`；`ID` 即 OA 内部用户 ID。
大小写必须一致，且只能有一条有效正整数 ID 的结果。无匹配、重复匹配或查询失败都不会
保存本地人工决定或发送流程操作。保存决定时，将 `oa_user_id` 与原企微账号、姓名、说明、
时间一起持久化，重复点击沿用首次决定与身份，不再查询或操作 OA。

## 独立认证

人工流程认证只使用以下四个配置名。本地从 `.env` 读取，部署时从 Secret 注入同名环境变量：

```dotenv
OA_BASE_URL=https://oa.example.com
OA_APPID=<OA 发放的许可证号码>
OA_SPK=<注册返回的 spk>
OA_SECRET=<同一次注册返回的 secrit 或 secret>
```

进程环境优先于本地 `.env` 中的同名项。认证配置不从 YAML 读取，也不使用另一组配置别名。
SPK 与 Secret 必须使用同一个 OA 环境、同一个 AppID、同一次注册返回的配套值。
应用不自动调用 `regist`。管理员应先完成许可配置与一次注册并保存返回值，避免重复注册更新密钥。
这些配置与 `OA_AUTO_REVIEW_TOKEN`、`OA_AUTO_REVIEW_CALLBACK_TOKEN` 无关。

使用 SPK 对 Secret 做 RSA/PKCS1v15 加密及 Base64 编码，通过
`POST /api/ec/dev/auth/applytoken` 申请短期 Token。Token 按客户端实例加锁缓存，过期前刷新。
流程请求头为 `appid`、`token`、用同一 SPK 加密的 OA 数字 `userid`；不携带浏览器 Cookie。
无需手工配置固定 `OA_TOKEN`；后端使用 Secret 动态获取并刷新 Token。固定 `OA_USER_ID`
不参与人工操作人的身份选择，操作人仍由当前企微会话映射。
配置不完整或公钥无效时返回 `OA_WORKFLOW_AUTH_NOT_CONFIGURED`，不保存新的人工决定。

## Kubernetes 配置注入

当前服务在 `ds-api` 命名空间，通过 `envFrom` 引用 `document-ai-review-secret`：

```yaml
envFrom:
  - secretRef:
      name: document-ai-review-secret
```

该 Secret 需要包含 `OA_BASE_URL`、`OA_APPID`、`OA_SPK`、`OA_SECRET` 四项。
`document-ai-review-config` 挂载的 `app.yaml` 不承担人工流程认证配置。
本地 `.env` 不会自动同步到集群；不同环境的 AppID、SPK 和 Secret 不可混用。
Secret 通过环境变量注入时，更新 Secret 不会刷新已运行进程，需要重新创建 Pod 才能加载新值。

## 流程操作

| 工作台决定 | OA 接口 | 表单参数 |
| --- | --- | --- |
| APPROVE | POST `/api/workflow/paService/submitRequest` | `requestId`，可选 `remark` |
| REJECT | POST `/api/workflow/paService/rejectRequest` | `requestId`，驳回说明 `remark` |
| REQUEST_MORE_INFO | POST `/api/workflow/paService/rejectRequest` | `requestId`，补件说明 `remark` |

请求类型为 `application/x-www-form-urlencoded; charset=utf-8`。
不传 `mainData/detailData`，不修改流程表单；退回目标使用 OA 已配置的出口，不猜测目标节点。
只有 `code=SUCCESS` 才确认业务成功；HTTP 200 不代替业务结果。
发送前仍先 CAS 持久化 PENDING 审计；实际标准路径、响应状态和脱敏响应保存在 OA 投递审计中。
认证凭据与加密认证头不进入审核结果或日志。

标准流程接口没有提供幂等键，因此人工流程操作只发送一次，不进入机器人回调恢复循环。
失败、响应不确定或进程中断时，到 OA 核对节点和操作记录后处理，不通过机器人回调按钮重放。
历史已保存的人工决定同样不重放。自动审核的机器人回调仍使用原有持久化重试预算。

## 验证边界与官方依据

本地专项测试覆盖账号查询、RSA 认证、Token 缓存、标准接口路由、回执分类、凭据脱敏、
失败不保存和幂等。真实联调需另行配置 OA 许可信息，并使用新的 OA 申请检查实际用户、
响应 `SUCCESS` 及节点变化；本地模拟不能证明目标 OA 已接受操作。

- [Token 认证](https://e-cloudstore.com/doc.html?appId=af09c25938714c26b9736f535ca20fc9)
- [官方后端接口目录](https://e-cloudstore.com/ec/api/applist/index.html#/)
- [提交接口原始文档](https://e-cloudstore.com/ec/api/context/15258.js)
- [退回接口原始文档](https://e-cloudstore.com/ec/api/context/15260.js)
