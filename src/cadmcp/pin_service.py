"""Compare access for the same fixed equipment, slotted joint and captive pins."""
import math
from types import SimpleNamespace

from pydantic import Field, model_validator

from .backed_fastening import BackedTools
from .captive_bracing import CaptiveBracing
from .ir.common import Strict
from .recessed_mount import RecessMount
from .slot_layout import Allowance, Length
from .socket_access import SocketAccess


class PinService(Strict):
    trial: CaptiveBracing = Field(description="指定同一靠销方案及固定邻件，先查背板直退，再查整组抬起")
    mount: RecessMount = Field(description="底板长槽至背板的全部紧固点，按原板和原位登记")
    tools: BackedTools
    length_error_mm: Allowance
    lift_trials_mm: list[Length] = Field(min_length=1, max_length=6)
    snapshot_mm: Length | None = Field(None, description="选填一档已列出的抬升量，仅返回几何评审 STEP")

    @model_validator(mode="after")
    def registered(self):
        t, m = self.trial, self.mount
        j = t.template.joint
        if t.service != "withdraw_backing" or not t.export_code or not j.neighbors:
            raise ValueError("require a registered environment, backing withdrawal and a selected pin layout")
        if m.plate != j.tapped or m.receiver != j.backing:
            raise ValueError("service slots must use the identical original plate and backing poses")
        if (len(set(self.lift_trials_mm)) != len(self.lift_trials_mm)
                or self.snapshot_mm is not None and self.snapshot_mm not in self.lift_trials_mm):
            raise ValueError("use distinct trials and select only a listed lift")
        if len(m.sites)*sum(1+len(d.tail) for d in self.tools.drivers) > 512:
            raise ValueError("split driver trials into smaller groups")
        return self


def passage(q, row, screw):
    """Inscribed circle about the screw axis in a shortened capsule at the installed position."""
    m, t = q.mount, q.tools
    slot = row["slot"]
    dx, dy = (a-b for a, b in zip(row["axis_mm"], slot["center_mm"], strict=True))
    along, across = (dx, dy) if slot["angle_deg"] == 0 else (dy, dx)
    reach = (slot["pitch_mm"]-m.pitch_loss_mm)/2
    eccentric = math.hypot(across, max(0., abs(along)-reach))
    bore = slot["head_width_mm"]-m.width_loss_mm-2*eccentric
    radial = math.hypot(*m.position_error_mm)
    axial = m.depth_loss_mm + m.head_height_max_mm-screw["head_height_mm"]
    a, b = slot["head_z_mm"]
    span = b-a-screw["head_height_mm"]+axial
    if min(bore, span, screw["head_height_mm"]-axial, screw["length_mm"]-q.length_error_mm) <= 0:
        raise ValueError("invalid socket head, length or recess limits")
    request = SocketAccess(**t.model_dump(exclude={"follow_mm"}), preassembly_excludes=[],
        removal=dict(seat_layer=0, overall_max_mm=screw["length_mm"]+q.length_error_mm+m.head_height_max_mm,
                     head_diameter_max_mm=m.head_max_mm, follow_mm=t.follow_mm),
        layers=[dict(owner="slot", span_mm=[0., span], bore_min_mm=bore,
                     offset_max_mm=radial+t.centering_mm)])
    return request, SimpleNamespace(tools=t, radial_loss_mm=radial, face_error_mm=axial)
