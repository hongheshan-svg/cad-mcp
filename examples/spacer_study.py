"""Synthetic stack, bounds and relative costs. No supplier or production data."""
from cadmcp.spacer import SpacerRequest


def spacer_study():
    basis = "合成测量支架 R3，底板与隔套串联，两支点并联，单价仅供相对比较"

    def candidate(code, outer, bore, price):
        return dict(code=code, source=basis, outer_mm=outer, bore_mm=bore,
                    outer_pm_mm=0.1, bore_pm_mm=0.1, length_pm_mm=0.05,
                    max_length_mm=55, edge_loss_mm=0.3, unit_cost=price,
                    manufacturing_rank=1, installation_rank=1)

    return SpacerRequest(
        project="GaugeStand", revision="R3", model="StandSleeve", part_no="TRY-02",
        title="测量支架隔套", quantity=2, material="45#", density_kg_m3=7850,
        surface_treatment="无", basis=basis, target_mm=60, target_pm_mm=0.15,
        stack_mm=14, stack_pm_mm=0.08, shaft_max_mm=8, offset_max_mm=0.1,
        min_clearance_mm=0.25, envelope_diameter_mm=26, seat_opening_max_mm=9.8,
        seat_outer_min_mm=26, min_support_mm2=250, min_wall_mm=3,
        options=[candidate("Narrow", 18, 9, 4), candidate("Tight", 22, 8.5, 5),
                 candidate("Light", 22, 9, 6), candidate("Wide", 24, 9, 8)])
