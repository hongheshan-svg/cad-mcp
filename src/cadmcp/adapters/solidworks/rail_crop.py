"""Cut back an isolated rail copy with native, separately named end features."""
import math
import shutil

from ...changeset import _sha256
from .cylinder_poses import _read, _solids


def _end_cut(ex, label, box, a, b):
    if abs(a-b) <= 1e-5:
        return
    sketch = "SK_Crop_"+label
    ex.op_sketch_on_plane(sketch, "Top Plane")
    manager = ex.model.SketchManager
    p = ex._to_sketch([box[0]-2., 0., a])
    q = ex._to_sketch([box[3]+2., 0., b])
    old = manager.AddToDB
    try:
        manager.AddToDB = True
        segments = manager.CreateCornerRectangle(*p, 0., *q, 0.)
        if not segments or len(segments) != 4:
            raise ValueError("cannot sketch the rail end")
    finally:
        manager.AddToDB = old
    ex.op_extrude_cut("RailCrop_"+label, sketch, "mid_plane", 2*max(abs(box[1]), abs(box[4]))+4.)
    if not ex.model.ForceRebuild3(False):
        raise ValueError("failed to rebuild the cropped rail")


def build_trial_rail(adapter, source, destination, plan):
    config, digest = plan["configuration"], plan["source_sha256"]
    if (source.parent.resolve() != destination.parent.resolve() or source.suffix.lower() != ".sldprt"
            or destination.name != "TrialRail.SLDPRT" or _sha256(source) != digest):
        raise ValueError("rail source or staging location mismatch")
    with source.open("rb") as src, destination.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    if _sha256(destination) != digest:
        raise ValueError("rail copy mismatch")
    box = plan["box_mm"]
    a, b = plan["keep_mm"]
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=False, configuration=config) as ex:
        before, = _read(ex, _solids(ex, config))
        if math.dist(before["box_mm"], box) > 1e-4 or not box[2]-1e-5 <= a < b <= box[5]+1e-5:
            raise ValueError("native rail extents differ from the source")
        if a-box[2] > 1e-5:
            _end_cut(ex, "Low", box, box[2]-2., a)
        if box[5]-b > 1e-5:
            _end_cut(ex, "High", box, b, box[5]+2.)
        ex.op_set_custom_properties({"CADMCP_TRIAL": "Cropped rail for interference review only",
                                     "PartNo": "TrialRail", "Description": "截取轨条几何试件"})
        ex.op_save_document()
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=True, configuration=config) as ex:
        after, = _read(ex, _solids(ex, config))
        expected = [*box[:2], a, *box[3:5], b]
        if (math.dist(after["box_mm"], expected) > 1e-4 or
                not math.isclose(after["volume_mm3"], plan["volume_mm3"], rel_tol=1e-7, abs_tol=.001)):
            raise ValueError("unexpected extents or volume after reopening cropped rail")
    if _sha256(source) != digest:
        raise ValueError("rail source changed")
    return dict(before=before, after=after, sha256=_sha256(destination))
