"""Protect page operations with a fresh bridge identity and a login-specific token."""
import asyncio

from astrbot.api.web import error_response, json_response, request

from .account import current


def register(context, module, handler):
    async def execute(data):
        try:
            who = await current(context)
            if data.get("action") != "overview" and data.get("token") != who.token:
                raise PermissionError("登录状态已变更，请重新打开此页。")
            result = await handler(who, data)
            await current(context, who)
            return json_response({**result, "token": who.token}, headers={"Cache-Control": "no-store"})
        except PermissionError:
            return error_response("请检查微信登录、目标好友或群聊及该会话的功能权限。", status_code=403)
        except (KeyError, ValueError, TypeError) as exc:
            message = str(exc)
            if not isinstance(exc, ValueError) or not message or not "\u4e00" <= message[0] <= "\u9fff":
                message = "请检查填写内容后重试。"
            return error_response(message[:140], status_code=400)
        except asyncio.TimeoutError:
            return error_response("服务响应超时，稍后请重新读取。", status_code=504)
        except Exception:
            return error_response("暂时无法处理。请检查登录状态、模型或网络连接。", status_code=503)

    async def overview():
        return await execute({"action": "overview"})

    async def change():
        data = await request.json(default=None)
        if not isinstance(data, dict) or not data.get("action"):
            return error_response("缺少操作。", status_code=400)
        return await execute(data)

    context.register_web_api(f"/{module}/overview", overview, ["GET"], "读取当前微信的数据")
    context.register_web_api(f"/{module}/manage", change, ["POST"], "管理当前微信的数据")
