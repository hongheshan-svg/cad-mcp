import base64
import hashlib

import pytest

from cadmcp.ir.assembly_resolve import translate
from test_guide_travel import box
from test_pickup_vacuum import spec


def inputs():
    data = spec()
    place = translate(0, 0, 0)
    data["seat_trial"] = dict(seat=dict(data["products"]["cap"], native_sha256="3"*64, sha256="4"*64),
                              source_world_mm=place, destination_world_mm=place)
    front = dict(maker="test", part_number="cup", source="catalog", male_thread="M3", projection_mm=3,
                 projection_error_mm=.2, lost_thread_mm=.6, min_engagement_mm=2, wrench_flats_mm=5,
                 tool_radius_mm=4)
    option = dict(front=front, nominal_lip_mm=4, max_lip_mm=4.7, height_mm=5.5, theoretical_normal_N=.4,
                  reference_vacuum_kpa=60, reference_surface="smooth",
                  vacuum=dict(basis="trial", minimum_kpa=[45, 45]))
    data["redesign"] = dict(basis="new stock", options=dict(small=option),
                            rear=dict(front, male_thread="M5", projection_mm=4.5, tool_radius_mm=5),
                            rear_pilot_depth_mm=7, boss_diameter_mm=10, min_wall_mm=1.5,
                            radial_error_mm=.1, thickness_loss_mm=.2, min_end_gap_mm=1,
                            density_kg_m3=2700, export_step=True)
    return data
