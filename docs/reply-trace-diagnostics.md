# 回复链路诊断

## 查看最近回复

打开「运行记录 → 最近回复耗时」。展开时读取本机日志，用下拉框切换消息，点「刷新耗时」重新读取。只有下方「诊断工具」的「发送测试」会主动发送测试消息。

时间轴从引擎取出微信事件开始。调用模型前的时间已经包含会话权限检查、等候补充、会话锁、请求准备和实际发生的记忆召回等工作，不能把这些阶段再加一次。首次提交回复记录第一条成功提交的回复，排除本功能的慢查询提示。总耗时到引擎结束处理为止。时间轴不覆盖进入引擎前的微信桥接排队或对端送达。

### 点名和联网

- 群内明确点名默认等 0.25 秒。同一人补充消息只更新上下文边界，其他成员插话不会把点名切回普通群聊等待。升级后首次同步配置或启动时，点名和加速等待都为 1 秒的旧配置会一次性迁移至 0.25 秒。其他自定义组合以及迁移后改回的 1 秒均保留。正在进行的同群回复仍须按序完成。
- 一批工具全部为引擎登记的内置只读联网工具时，最多同时执行 3 个。相同工具和相同参数在批内共用一次查询，按模型指定的顺序和调用编号返回结果。混合工具批次顺序执行。查询次数按实际工具执行计，服务商内部重试包含在该次执行中。并发重叠的时段只计一次。
- 群内明确唤醒且没有其他发送操作时，单批查询超过 2 秒可发送一次固定文字提示。每条消息最多一次，提示失败不重试，后续回答继续生成。联网回复沿用文字回复规则。
- 长期记忆只测量原有检索调用。保留召回策略、过滤范围和结果注入方式。没有检索计时的消息无法据此判断是否存在历史记忆。记录不完整时显示未知耗时。

本功能按每条实际引擎事件的随机标识关联日志，不依据时间接近、聊天名称或相邻行推断。管理器的 `get_response_traces` 保留原接口和 `time/title/duration_seconds/duration_text/stages` 字段，补充 `trace_id/status/complete`。运行记录中的手动发送测试仍使用原有测试链路。

## 阶段与可信边界

- 收到消息：事件总线收到本机微信适配器事件时记录；复用 `event.trace.span_id` 的随机 UUID，不使用微信账号或消息 ID。
- 回复判断：智能回复模块执行实际决策时记录，包含明确点名快路径、不回复、失败；没有经过该模块时不补造阶段。
- 模型请求：在主回复 runner 的实际 provider 调用边界记录，包括重试/回退的不同尝试和参数修复请求。流式只累计等待 provider 的时间，不把下游处理或发送耗时计入模型时间。其他插件自行发起的模型调用不由相邻日志猜测。
- 提交微信接口：在实际 OneBot 发送 action 的 await 边界记录，包括分段、文件和转发。成功仅证明接口接受，不证明对方收到或已读。`after_message_sent` 在发送异常被上层捕获后也可能触发，因此不能作为成功证据。
- 回复处理：包装原 scheduler 的完整执行，保留授权、异常、取消及临时文件清理行为；直接返回且无发送记录显示跳过。

同一事件的多个调用带独立 operation 序号。同会话同时处理的消息也使用不同 trace。耗时来自单调时钟，日期来自 UTC 墙钟；系统时间回拨不改变耗时。缺失接收、结束或中间记录时，总耗时为未知；缺失某阶段起点时，该阶段耗时也为未知。旧日志仅能说明进入准备发送，不能关联其他行，也不能把“AI 回复完成”当成投递成功。

## 数据和资源

计时代码位于 `src/wechatrebot_manager/reply_trace_runtime.py`，原样包含在核心补丁中，测试验证两者一致。引擎使用独立的核心日志处理器，避免适配器清理根日志处理器后丢失计时。记录只包含随机标识、固定阶段及结果、序号、群聊或私聊、是否直接 @ 机器人及时间。管理器只显示允许的字段，不返回正文、查询词、异常文字、模型地址、密钥、账号、联系人或群标识。

writer 复用引擎日志及轮转，不新增数据库、后台任务或独立日志文件。每事件最多 512 条结构化记录；读端最多读取末尾 1 MiB / 3,000 行并最多返回 50 条链路。截断保守标记不完整。引擎运行日志位置复用 `customer_logs.log_sources`。

## 早期版本的构建与验证记录

本改动修改 `astrbot-4.26.6-wechat.patch` 和 `astrbot-4.26.6-outbound-policy.patch`，并追加智能回复决策补丁。固定 `vendor/` 和它的哈希清单没有变化。

这两个核心补丁属于 `update_local_incremental.BASE_INPUTS`；旧基线必须拒绝组件更新，不能只投递依赖新 writer 的插件。后续实际部署需要包含新 writer 的完整运行时基线。本次仅修改代码和离线测试，不构建、不安装、不发布、不启动机器人。

## 验证

定向测试覆盖交错群聊/私聊、同类会话并发、实际 provider 和发送 await、发送失败、取消、空上下文、流式消费者暂停、跨日/时钟回拨、缺阶段、旧日志、固定字段输出及 writer 条数上限。补丁应用测试按正式顺序应用微信、发送权限、后台权限和授权补丁，确认语法与辅助模块交付；已有空提及、工具回复、权限和 provider 测试继续运行。

这些检查不等同于真实微信发送验收或客户完整升级验收。

2026-11-18 执行结果：`PYTHONPATH=src python -m pytest -q tests/test_reply_trace_runtime.py tests/test_response_trace.py tests/test_angel_empty_mention.py tests/test_provider_runtime_patch.py tests/test_license_runtime_patches.py tests/test_tool_reply_lifecycle.py tests/test_background_plugin_permissions.py` 为 97 passed；追加不回复决策用例后，前三个文件定向重跑为 38 passed。`python scripts/source_inputs.py` 通过，`git diff --check` 无差异格式错误。

独立审查后补齐 provider 流的确定性关闭：外层关闭返回前等待底层可用的 `aclose()`；保留已有请求异常或取消，以固定 `cleanup_status` 标记二次清理失败，不输出异常文字。无 `aclose()` 的异步迭代器保持兼容。管理器每次读取动态选择实际日志路径，支持管理器先启动、引擎稍后首次创建日志。新增关闭顺序、关闭失败/取消、无关闭方法及日志延迟创建回归；两个 trace 测试文件为 31 passed。

流式最终响应（`is_chunk=False`）在交给 runner 前完成模型阶段并关闭 provider，避免上层取到最终响应后直接返回，使正常请求被延后记录为取消。fallback 和 step 的消费边界也使用确定性关闭，覆盖候选切换、最终返回和分块中止。测试提取实际补丁后的三个 runner 方法并使用运行时相同版本的 tenacity，验证正常完成、错误响应/异常回退、等待中取消和分块后停止，确保模型结束记录先于整个回复处理结束；新增 tenacity 仅为测试依赖。

上述流式边界修正后执行 `PYTHONPATH=src python -m pytest -q tests/test_reply_trace_runtime.py tests/test_response_trace.py tests/test_provider_runtime_patch.py tests/test_license_runtime_patches.py tests/test_tool_reply_lifecycle.py tests/test_background_plugin_permissions.py`，结果 97 passed；`git diff --check` 通过。
