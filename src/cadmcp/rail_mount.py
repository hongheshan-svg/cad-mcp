"""Screen direct rail mounting in the revised support frame. No gauge release."""
from .counterbore_joint import CounterboreJoint, ScrewScreen
from .ir.assembly import MountingSite
from .ir.common import Strict
from .joint_preload import PreloadInputs
from .rail_loads import RailLoads, distribute_rail_loads
from .rail_parking import RailParking
from .rail_translation import RailTranslation
from .slot_layout import Length
from .socket_trial import CounterboreTooling, compare_strokes, screen_socket_pairs
from .standards import ext_thread


class RailMount(Strict):
    clearance_diameter_mm: Length
    seat_diameter_mm: Length
    screws: ScrewScreen
    tooling: CounterboreTooling
    parking: RailParking | None = None
    preload: PreloadInputs | None = None
    moving_loads: RailLoads | None = None
    translation: RailTranslation | None = None

    def screen(self, taps, grip, recess, layout):
        screw = self.screws
        major, pitch, _, _ = ext_thread(taps.size_label)
        if (screw.major_mm, screw.pitch_mm) != (major, pitch):
            raise ValueError("rail screws must match the support thread and pitch")
        if any(o.root_mm is None for o in screw.options):
            raise ValueError("rail options require a root diameter bound")
        for error, limits in ((screw.thread_depth_error_mm, taps.thread_depth_tolerance),
                              (screw.pilot_depth_error_mm, taps.pilot_depth_tolerance)):
            if limits and error < max(map(abs, limits)):
                raise ValueError("rail depth errors must cover support tolerances")
        sites = [MountingSite(
            tap="Support", plate="Rail", entry_mm=i.xyz, inward=tuple(-x for x in i.normal),
            drill_diameter_mm=taps.drill, drill_depth_mm=taps.depth, web_mm=grip,
            clearance_diameter_mm=self.clearance_diameter_mm,
            seat_diameter_mm=self.seat_diameter_mm, seat_depth_mm=recess)
            for i in taps.instances]
        joint = CounterboreJoint(**screw.model_dump(), sites=sites, tap_type="blind",
                                 thread_depth_mm=taps.thread_depth)
        preload = self.preload
        extra = {}
        moving = self.moving_loads
        if self.translation:
            if moving:
                raise ValueError("choose translation or moving loads, not both")
            moving, extra["translation"] = self.translation.resolve()
        if moving:
            if not preload or preload.loads or preload.evidence != "trial":
                raise ValueError("moving loads require trial preload with empty loads")
            loads, extra["load_distribution"] = distribute_rail_loads(moving, sites, layout)
            preload = preload.model_copy(update={"loads": loads})
        ranked, tools = screen_socket_pairs(joint, self.tooling, preload=preload)
        ranked["trial"] = None
        issues = []
        pair = None
        if self.preload and ranked["status"] == "trial_only":
            issues.append("rail_preload_trial_only")
        if tools is None:
            if self.preload and ranked["geometry_selected"] is not None:
                issues.append("rail_preload_" + ranked["preload"]["status"])
            else:
                issues.append("no_compatible_rail_screw")
        else:
            tools["trial"] = None
            tools.pop("withdrawal", None)
            if tools["selected"] is None:
                issues.append("no_compatible_rail_driver")
            else:
                pair = dict(screw=screw.options[ranked["selected"]].code,
                            driver=self.tooling.drivers[tools["selected"]].code)
        return dict(status="hold", issues=issues, procurement_verified=False, production_release=False,
                    frame="support_local_mm", sites=[s.model_dump(mode="json") for s in sites],
                    screws=ranked, tooling=tools, candidate_pair=pair,
                    follow_comparison=compare_strokes(joint, self.tooling, [], preload=preload), **extra,
                    neighbors_supplied=self.tooling.neighbors is not None,
                    pending=["rail_underside_relief", "thread_strength", "purchase_dimensions",
                             "installation_sequence", "native_assembly"])
