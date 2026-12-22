"""Independent expectations for a repeated group review within a STEP assembly."""
from collections import Counter
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict

_Name = Annotated[Label, Field(max_length=1024)]
_Count = Annotated[int, Field(strict=True, ge=1, le=4096)]
_Digest = Annotated[str, Field(strict=True, pattern=r"^[0-9a-fA-F]{64}$")]


class StepGroupManifest(Strict):
    group_count: int = Field(strict=True, ge=2, le=2048, description="独立清单中的完整工位数")
    group_ids: list[_Name] | None = Field(default=None, min_length=2, max_length=2048,
                                         description="若提供，须完整列出工位登记名")
    role_products: dict[_Name, _Name] | None = Field(default=None, min_length=2, max_length=64,
                                                     description="每个工位的完整角色到 STEP 产品名映射")
    product_counts: dict[_Name, _Count] | None = Field(default=None, min_length=1, max_length=128,
                                                      description="全文件各叶件产品名及总数，含未分组件")
    role_brep_sha256: dict[_Name, _Digest] | None = Field(default=None, min_length=1, max_length=64,
                                                        description="指定角色的独立实体引用摘要，不是 STEP 文件摘要")

    @model_validator(mode="after")
    def consistent(self):
        if self.group_ids is not None and (len(self.group_ids) != self.group_count
                                           or len(set(self.group_ids)) != self.group_count):
            raise ValueError("expected one distinct identifier per manifest group")
        if self.role_products:
            if self.role_brep_sha256 and not self.role_brep_sha256.keys() <= self.role_products.keys():
                raise ValueError("unknown manifest role in STEP solid fingerprints")
            if self.product_counts:
                per_group = Counter(self.role_products.values())
                if any(self.product_counts.get(name, 0) < n * self.group_count for name, n in per_group.items()):
                    raise ValueError("manifest product totals cannot cover the specified roles")
        return self
