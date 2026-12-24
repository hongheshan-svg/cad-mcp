"""读装配里一个零件组件的平面和整圈圆柱面，供面贴面、孔对孔配合选用。"""
from .executor import MM
from .interference_check import component_solids

MAX_FACES = 1500  # 面太多的外购件逐面读取太慢，仍用基准面距离配合


def read_component_faces(ex, component):
    """→ [面]，零件坐标、mm；pick = (第几个实体, 第几个面)。同一文件同一构型只读一次。
    子装配里的面属于更下层的零件，不在这里读。"""
    path = str(component.GetPathName())
    if not path.casefold().endswith(".sldprt"):
        return []
    cache = ex.__dict__.setdefault("_contact_faces", {})
    key = path.casefold(), str(component.ReferencedConfiguration)
    if key not in cache:
        cache[key] = _read(ex, component)
    return cache[key]


def _read(ex, component):
    bodies = [ex._qi(raw, "Body2") for raw in component_solids(ex, component)]
    if sum(body.GetFaceCount() for body in bodies) > MAX_FACES:
        return []
    out = []
    for b, body in enumerate(bodies):
        for f, raw in enumerate(body.GetFaces() or ()):
            face = ex._qi(raw, "Face2")
            surface = ex._qi(face.GetSurface(), "Surface")
            if surface.IsPlane():
                row = {"kind": "plane", "normal": [float(v) for v in face.Normal]}
            elif surface.IsCylinder() and _full_circle(ex, face):
                x, y, z, dx, dy, dz, r = surface.CylinderParams
                row = {"kind": "cylinder", "axis": [dx, dy, dz], "point": [v / MM for v in (x, y, z)],
                       "radius": r / MM, "inner": bool(face.FaceInSurfaceSense())}
            else:
                continue
            out.append({**row, "box": [v / MM for v in face.GetBox()], "pick": (b, f)})
    return out


def _full_circle(ex, face):
    """圆角、槽端的半圆柱没有闭合的圆边，不能当孔用。"""
    for raw in face.GetEdges() or ():
        edge = ex._qi(raw, "Edge")
        if edge.GetStartVertex() is None and ex._qi(edge.GetCurve(), "Curve").IsCircle():
            return True
    return False


def pick_face(ex, component, face):
    """→ 选中这个面的函数；参数为是否追加到已有选择。"""
    body, index = face["pick"]
    entity = ex._qi(ex._qi(component_solids(ex, component)[body], "Body2").GetFaces()[index], "Entity")

    def select(append):
        data = ex.model.SelectionManager.CreateSelectData()
        data.Mark = 1
        return entity.Select4(append, data)

    return select
