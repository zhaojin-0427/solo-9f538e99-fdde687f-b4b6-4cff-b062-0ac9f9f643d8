"""HTTP 请求/响应模型。字段命名以英文 snake_case 为主，同时兼容常见别名。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StandIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=1, max_length=64, description="支架编号，全场唯一，如 S-A")
    name: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=512)


class SupportRef(BaseModel):
    """承托支架引用；既可以是字符串编号，也可以是对象。"""

    model_config = ConfigDict(extra="ignore")

    code: str | None = None
    stand_code: str | None = None
    name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"code": data}
        return data

    def ref_code(self) -> str | None:
        return (self.code or self.stand_code or "").strip() or None


class PieceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=1, max_length=64, description="展品件编号，全场唯一，如 P-01")
    name: str = Field(default="", max_length=128)
    floor: bool = Field(default=False, description="是否落地件；落地件承托支架列表可留空")
    # 主字段：支架编号列表
    stand_codes: list[str] = Field(default_factory=list)
    # 兼容写法：supports: ["S-A", {code: "S-B", name: "..."}]
    supports: list[SupportRef] = Field(default_factory=list)

    def all_stand_codes(self) -> list[str]:
        codes: list[str] = []
        for raw in self.stand_codes:
            code = (raw or "").strip()
            if code:
                codes.append(code)
        for ref in self.supports:
            code = ref.ref_code()
            if code:
                codes.append(code)
        # 去重并保持登记顺序
        seen: set[str] = set()
        ordered: list[str] = []
        for code in codes:
            if code not in seen:
                seen.add(code)
                ordered.append(code)
        return ordered


class ClaimIn(BaseModel):
    """领单（= 为某件开立并领取一张撤展工单）。"""

    model_config = ConfigDict(extra="ignore")

    piece_code: str | None = Field(default=None, max_length=64)
    piece_id: int | None = None
    # 可选：本单绑定/先行拆除的支架，必须是该件已登记的独立承托支架之一。
    stand_code: str | None = Field(default=None, max_length=64)
    stand_id: int | None = None
    worker: str = Field(default="", max_length=64, description="领单工人/班组（可选）")
    note: str = Field(default="", max_length=512)

    @model_validator(mode="before")
    @classmethod
    def _accept_common_aliases(cls, data: Any) -> Any:
        """兼容 item/exhibit/support/bracket 等常见命名。"""
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not d.get("piece_code"):
            for key in ("item_code", "exhibit_code", "piece_no", "item"):
                if d.get(key):
                    d["piece_code"] = d[key]
                    break
        if d.get("piece_id") is None:
            for key in ("item_id", "exhibit_id"):
                if d.get(key) is not None:
                    d["piece_id"] = d[key]
                    break
        if not d.get("stand_code"):
            for key in ("support_code", "bracket_code", "stand_no", "support"):
                if d.get(key):
                    d["stand_code"] = d[key]
                    break
        if d.get("stand_id") is None:
            for key in ("support_id", "bracket_id"):
                if d.get(key) is not None:
                    d["stand_id"] = d[key]
                    break
        if not d.get("worker"):
            for key in ("worker_name", "assignee", "claimant", "operator"):
                if d.get(key):
                    d["worker"] = d[key]
                    break
        return d


class WorkerNoteIn(BaseModel):
    """路径类回报的通用 body：工人与备注（单号来自路径）。"""

    model_config = ConfigDict(extra="ignore")

    worker: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=512)


class OrderReportIn(WorkerNoteIn):
    """按 body 单号回报。"""

    order_no: str = Field(min_length=1, max_length=64)


class CancelIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    worker: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=512)
    # 撤单的前提是“确认该件仍在原位”；调用撤单接口即视为完成该确认。
    confirm_in_place: bool = True


class OrderCancelIn(CancelIn):
    """按 body 中的单号撤单。"""

    order_no: str = Field(min_length=1, max_length=64)


class ResetIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    confirm: bool = False
    # 清场后的样例处理方式（本轮新增，推荐）：
    #   "demo" 清场后回填标准样例清单；"empty" 清场留空且重启后仍为空。
    seed_mode: str | None = Field(
        default=None,
        description="清场后样例处理：demo=回填样例（默认）；empty=留空（重启仍为空）",
    )
    # 兼容字段/别名：mode 与 seed 接受同样的模式语义；reseed=false 等价 seed_mode=empty。
    mode: str | None = Field(default=None, description="seed_mode 的别名")
    seed: bool | None = Field(default=None, description="true=回填样例；false=留空")
    reseed: bool = Field(default=True, description="旧字段：是否重新种子；false=清场留空")
