"""Synthetic requirements and relative prices for a four-post passage study."""
from cadmcp.support import SupportRequest


def support_study():
    basis = "合成通道试验 S1，板材按同面积两板合计，隔套按单件，成本为相对值"

    def post(code, outer, bore, price, pm=0.04):
        return dict(code=code, source=basis, outer_mm=outer, bore_mm=bore,
                    outer_pm_mm=0.1, bore_pm_mm=0.1, length_pm_mm=pm,
                    max_length_mm=80, edge_loss_mm=0.3, unit_cost=price,
                    manufacturing_rank=1, installation_rank=1)

    def plate(thickness, hole):
        return dict(thickness_mm=thickness, thickness_pm_mm=0.05, hole_mm=hole, hole_pm_mm=0.1,
                    edge_loss_mm=0.3, position_radius_mm=0.08)

    return SupportRequest(
        project="Passage", number_prefix="TRS", revision="S1", basis=basis,
        material="45#", density_kg_m3=7850, surface_treatment="无",
        bottom=plate(14, 9), top=plate(10, 9.5), target_mm=70, target_pm_mm=0.2,
        passage_width_mm=64, passage_height_mm=45, max_width_mm=140, max_depth_mm=94,
        min_pitch_y_mm=44, grid_mm=2, outline_pm_mm=0.2, local_height_pm_mm=0.01,
        max_spread_mm=0.1, max_diagonal_mm=0.2, shaft_max_mm=8, post_offset_mm=0.1,
        min_clearance_mm=0.25, min_wall_mm=3, min_support_mm2=250, min_post_gap_mm=4,
        min_edge_mm=5, tool_radius_mm=12, pair_cost_per_mm2=0.004,
        options=[post("Small", 18, 9, 3), post("Tight", 22, 8.5, 4), post("Loose", 22, 9, 4.5, 0.06),
                 post("Wide", 26, 9, 5), post("Compact", 22, 9, 5.5)])
