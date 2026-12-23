"""Check a possible cylindrical side locator against a trimmed outer support plane."""
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .ir.assembly_resolve import invert_rigid, matmul
from .pair_regions import PairMember, Scalar

Vector = tuple[Scalar, Scalar, Scalar]
Length = Annotated[float, Field(strict=True, gt=0, le=1e5)]
EPS = 1e-5  # geometry comparison in mm, never a manufacturing allowance


class InstalledLocatorPair(Strict):
    assembly_file: str = Field(pattern=r"\S")
    assembly_configuration: str = Field(pattern=r"\S")
    base_instance: str = Field(pattern=r"\S", max_length=256)
    mate_instance: str = Field(pattern=r"\S", max_length=256)

    def members(self, structure, paths):
        if structure.get("ok") is not True or structure["configuration"] != self.assembly_configuration:
            raise ValueError("unexpected active assembly configuration")
        members = []
        for name, path in zip((self.base_instance, self.mate_instance), paths, strict=True):
            rows = [r for r in structure["locations"] if r["path"] == name.split("/")]
            if len(rows) != 1 or any(name.split("/")[:len(s)] == s for s in structure["suppressed"]):
                raise ValueError(f"missing, suppressed or ambiguous instance {name}")
            row, = rows
            file, configuration = row["definition"].rsplit("|", 1)
            if file != str(path):
                raise ValueError(f"{name} does not reference the requested workspace part")
            members.append(PairMember(instance=name, configuration=configuration, pose=row["matrix_mm"],
                                      sha256=structure["native_sha256"][file]))
        return dict(base=members[0], mate=members[1])

    def bind(self, structure, paths):
        return LocatorPair(**self.members(structure, paths))


class LocatorPair(Strict):
    base: PairMember
    mate: PairMember

    @model_validator(mode="after")
    def distinct(self):
        if self.base.instance.casefold() == self.mate.instance.casefold():
            raise ValueError("require two different occurrences")
        return self

    def mate_from_base(self):
        return matmul(invert_rigid(self.mate.pose), self.base.pose)
