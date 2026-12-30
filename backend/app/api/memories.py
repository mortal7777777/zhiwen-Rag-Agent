"""旧长期记忆接口（C4 已下线，返回 410）。

学习闭环 V2 起个人认知内容迁移到文件认知库（``/api/cognition/*`` +
``/api/learning/*``）；旧 ``memories`` 表本轮冻结只读、不删除，迁移与 JSON
导出走 ``backend/scripts/dev/migrate_memories_to_cognition.py``。
保留该 router 只为给旧客户端一个明确的 410 指引（全部仍受 API Token 保护）。
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter(tags=["memories"])

_MESSAGE = (
    "旧长期记忆接口已下线：请使用 /api/cognition/* 与 /api/learning/*；"
    "旧数据迁移/导出请运行 backend/scripts/dev/migrate_memories_to_cognition.py"
)


@router.api_route(
    "/memories/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
def memories_gone(rest: str = "") -> JSONResponse:
    return JSONResponse(status_code=410, content={"detail": _MESSAGE})


@router.api_route("/memories", methods=["GET", "POST"])
def memories_root_gone() -> JSONResponse:
    return JSONResponse(status_code=410, content={"detail": _MESSAGE})
