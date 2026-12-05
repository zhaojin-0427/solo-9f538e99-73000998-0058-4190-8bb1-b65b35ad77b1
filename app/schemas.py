"""请求/响应模型（OpenAPI 文档由此生成，/docs 可直接演示）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator


class SortsIn(BaseModel):
    sorts: dict[str, int] = Field(
        description="各字的活字枚数，键为单个字符（空白键拒收）；只排同一字号，故不区分字号"
    )


class PageIn(BaseModel):
    page_id: str = Field(description="页号", examples=["p1"])
    body: str = Field(description="页正文；空白字符不占字，建页时自动剥离", examples=["天地玄黃"])


class PrintedIn(BaseModel):
    run_no: int = Field(ge=1, description="印次号；首印为 1，重印另开印次")


class InspectionIn(BaseModel):
    run_no: int = Field(ge=1, description="受检印次号")
    ok: bool = Field(description="true 抽检通过；false 退样")
    reason: str | None = Field(default=None, description="退样原因（ok=false 时建议填写）")


class _ErrataInterval(BaseModel):
    """勘误区间字段：坐标锚定该印次“实印正文”的 Unicode 码位。"""

    start: int = Field(
        ge=0,
        description="区间起点：实印正文 Unicode 字符下标，从 0 起计，含空白，含起点",
        examples=[3],
    )
    end: int = Field(
        ge=1,
        description="区间终点（不含）；左闭右开且必须 end > start（区间非空）",
        examples=[4],
    )
    replacement: str = Field(
        default="",
        description="替换文字，可为空串（空串表示整段删除）；其中空白不占字",
        examples=["正"],
    )

    @model_validator(mode="after")
    def _interval_non_empty(self) -> "_ErrataInterval":
        if self.end <= self.start:
            raise ValueError("勘误区间必须非空：左闭右开要求 end > start")
        return self


class ErrataIn(_ErrataInterval):
    """POST /errata 入参：页号、印次与区间都在请求体。"""

    page_id: str = Field(description="页号", examples=["p1"])
    run_no: int = Field(ge=1, description="勘误所依据的实印印次号（该次退样印次）", examples=[1])


class ErrataPageIn(_ErrataInterval):
    """POST /pages/{page_id}/errata 入参：页号取自路径，其余字段同 ErrataIn。"""

    run_no: int = Field(ge=1, description="勘误所依据的实印印次号（该次退样印次）", examples=[1])


class ErrorOut(BaseModel):
    error: str
    code: str
    detail: dict[str, Any] | None = None
