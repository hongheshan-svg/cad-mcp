"""Independent release requirements supplied by the project owner at node startup."""
from pydantic import ConfigDict, Field, model_validator

from .ir.assembly import MountingSite
from .ir.common import Strict


def project_key(name: str) -> str:
    # A Windows directory can also be addressed with different case or a final dot.
    return name.rstrip(" .").casefold()


class MountingBaseline(Strict):
    # A caller may supply typed sites or a previously parsed schedule. Revalidate
    # nested declarations and keep them independent of the editable assembly.
    model_config = ConfigDict(revalidate_instances="always")

    project: str
    assembly: str
    part_no: str
    source: str
    revision: str
    configurations: dict[str, str]
    required: tuple[MountingSite, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_schedule(self):
        labels = (self.project, self.assembly, self.part_no, self.source, self.revision, *self.configurations.values())
        if any(not value.strip() or value != value.strip() for value in labels) or self.project.endswith("."):
            raise ValueError("expected nonempty baseline identifiers without surrounding spaces or a final project dot")
        sites = {(s.tap, s.plate, s.entry_mm) for s in self.required}
        if len(sites) != len(self.required):
            raise ValueError("duplicate mounting requirement")
        if set(self.configurations) != {key for site in self.required for key in (site.tap, site.plate)}:
            raise ValueError("provide the expected configuration of every required occurrence")
        return self


def parse_baselines(rows) -> tuple[MountingBaseline, ...]:
    if not isinstance(rows, (list, tuple)):
        raise ValueError("mounting_baselines must be a list")
    result = tuple(MountingBaseline.model_validate(row) for row in rows)
    if len({(project_key(b.project), b.assembly.casefold()) for b in result}) != len(result):
        raise ValueError("duplicate project assembly in mounting_baselines")
    return result
