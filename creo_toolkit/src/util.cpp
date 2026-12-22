// 公用辅助实现。注意：本文件凭 Creo TOOLKIT API 记忆编写，无法在 macOS 上编译；
// 不确定处以 TODO(实机核对) 标注，汇总在 creo_toolkit/README.md。
#include <windows.h>

#include <algorithm>
#include <cmath>
#include <cwchar>
#include <map>

extern "C" {
#include <ProArray.h>
#include <ProAsmcomppath.h>
#include <ProContour.h>
#include <ProEdge.h>
#include <ProFeature.h>
#include <ProGeomitem.h>
#include <ProParamval.h>
#include <ProParameter.h>
#include <ProSolidBody.h>
#include <ProSurface.h>
#include <ProMdlUnits.h>
}

#include "util.h"

namespace cadmcp {

static void instance_parameter_name(size_t index, ProName name) {
    to_proname(index == 0 ? "CADMCP_INSTANCE" : "CADMCP_INSTANCE_" + std::to_string(index), name);
}

void record_component_instance(ProFeature* component, const std::string& instance) {
    // Encode before splitting so long or Unicode instance names fit Creo's string parameters losslessly.
    const std::string serialized = json(instance).dump(-1, ' ', true);
    const size_t width = PRO_LINE_SIZE - 1;
    for (size_t offset = 0; offset < serialized.size(); offset += width) {
        ProName name;
        instance_parameter_name(offset / width, name);
        ProParamvalue value{};
        value.type = PRO_PARAM_STRING;
        to_line(serialized.substr(offset, width), value.value.s_val);
        ProParameter parameter;
        check(ProParameterWithUnitsCreate(reinterpret_cast<ProModelitem*>(component), name, &value, nullptr, &parameter),
              "ProParameterWithUnitsCreate(CADMCP_INSTANCE)");
    }
}

std::string component_instance(ProFeature* component) {
    std::string serialized;
    for (size_t index = 0; ; ++index) {
        ProName name;
        instance_parameter_name(index, name);
        ProParameter parameter;
        auto status = ProParameterInit(reinterpret_cast<ProModelitem*>(component), name, &parameter);
        if (status == PRO_TK_E_NOT_FOUND) break;
        check(status, "ProParameterInit(CADMCP_INSTANCE)");
        ProParamvalue value{};
        check(ProParameterValueWithUnitsGet(&parameter, &value, nullptr), "ProParameterValueWithUnitsGet(CADMCP_INSTANCE)");
        if (value.type != PRO_PARAM_STRING) throw CmdError("BAD_CONTEXT", "CADMCP_INSTANCE is not a string");
        serialized += narrow(value.value.s_val);
        if (std::wcslen(value.value.s_val) < PRO_LINE_SIZE - 1) break;
    }
    return serialized.empty() ? std::string() : json::parse(serialized).get<std::string>();
}

ProFeature find_component_instance(ProSolid assembly, const std::string& instance) {
    if (instance.empty()) throw CmdError("BAD_ARGS", "An assembly instance name is required");
    ProFeature result{};
    bool found = false;
    for (auto feature : list_features(assembly)) {
        ProFeattype type;
        check(ProFeatureTypeGet(&feature, &type), "ProFeatureTypeGet");
        if (type != PRO_FEAT_COMPONENT || component_instance(&feature) != instance) continue;
        if (found) throw CmdError("BAD_CONTEXT", "Duplicate assembly instance " + instance);
        result = feature;
        found = true;
    }
    if (!found) throw CmdError("PRO_TK_E_NOT_FOUND", "Assembly instance " + instance + " was not found");
    return result;
}

// ====================== 错误 ======================

const char* pro_err_name(ProError e) {
    switch (e) {
        case PRO_TK_NO_ERROR: return "PRO_TK_NO_ERROR";
        case PRO_TK_GENERAL_ERROR: return "PRO_TK_GENERAL_ERROR";
        case PRO_TK_BAD_INPUTS: return "PRO_TK_BAD_INPUTS";
        case PRO_TK_USER_ABORT: return "PRO_TK_USER_ABORT";
        case PRO_TK_E_NOT_FOUND: return "PRO_TK_E_NOT_FOUND";
        case PRO_TK_E_FOUND: return "PRO_TK_E_FOUND";
        case PRO_TK_LINE_TOO_LONG: return "PRO_TK_LINE_TOO_LONG";
        case PRO_TK_CONTINUE: return "PRO_TK_CONTINUE";
        case PRO_TK_BAD_CONTEXT: return "PRO_TK_BAD_CONTEXT";
        case PRO_TK_NOT_IMPLEMENTED: return "PRO_TK_NOT_IMPLEMENTED";
        case PRO_TK_OUT_OF_MEMORY: return "PRO_TK_OUT_OF_MEMORY";
        case PRO_TK_COMM_ERROR: return "PRO_TK_COMM_ERROR";
        case PRO_TK_NO_CHANGE: return "PRO_TK_NO_CHANGE";
        case PRO_TK_SUPPRESSED: return "PRO_TK_SUPPRESSED";
        case PRO_TK_NO_LICENSE: return "PRO_TK_NO_LICENSE";
        case PRO_TK_E_AMBIGUOUS: return "PRO_TK_E_AMBIGUOUS";
        case PRO_TK_E_DEADLOCK: return "PRO_TK_E_DEADLOCK";
        case PRO_TK_E_BUSY: return "PRO_TK_E_BUSY";
        case PRO_TK_INVALID_DIR: return "PRO_TK_INVALID_DIR";
        case PRO_TK_INVALID_FILE: return "PRO_TK_INVALID_FILE";
        case PRO_TK_INVALID_TYPE: return "PRO_TK_INVALID_TYPE";
        case PRO_TK_INVALID_PTR: return "PRO_TK_INVALID_PTR";
        case PRO_TK_UNAV_SEC: return "PRO_TK_UNAV_SEC";
        case PRO_TK_UNSUPPORTED: return "PRO_TK_UNSUPPORTED";
        // TODO(实机核对): 其余枚举（PRO_TK_BAD_SRFS_ORIENT / PRO_TK_NOT_EXIST 等）按需补；未列出的回落为数字
        default: break;
    }
    static thread_local char buf[40];
    std::snprintf(buf, sizeof buf, "PRO_TK_ERR_%d", static_cast<int>(e));
    return buf;
}

void check(ProError e, const char* what) {
    if (e != PRO_TK_NO_ERROR) throw CmdError(pro_err_name(e), what);
}

// ====================== 参数 ======================

static const json& need(const json& a, const char* key) {
    if (!a.is_object() || !a.contains(key) || a[key].is_null())
        throw CmdError("BAD_ARGS", std::string("缺少参数: ") + key);
    return a[key];
}

std::string arg_str(const json& a, const char* key) {
    const json& v = need(a, key);
    if (!v.is_string()) throw CmdError("BAD_ARGS", std::string("参数应为字符串: ") + key);
    return v.get<std::string>();
}

double arg_num(const json& a, const char* key) {
    const json& v = need(a, key);
    if (!v.is_number()) throw CmdError("BAD_ARGS", std::string("参数应为数字: ") + key);
    return v.get<double>();
}

static std::vector<double> num_list(const json& a, const char* key, size_t n) {
    const json& v = need(a, key);
    if (!v.is_array() || v.size() != n)
        throw CmdError("BAD_ARGS", std::string("参数应为 ") + std::to_string(n) + " 个数字的数组: " + key);
    std::vector<double> out;
    for (const auto& x : v) {
        if (!x.is_number()) throw CmdError("BAD_ARGS", std::string("数组元素应为数字: ") + key);
        out.push_back(x.get<double>());
    }
    return out;
}

std::array<double, 2> arg_pt2(const json& a, const char* key) {
    auto v = num_list(a, key, 2);
    return {v[0], v[1]};
}

std::array<double, 3> arg_pt3(const json& a, const char* key) {
    auto v = num_list(a, key, 3);
    return {v[0], v[1], v[2]};
}

bool has(const json& a, const char* key) {
    return a.is_object() && a.contains(key) && !a[key].is_null();
}

// ====================== 字符串 ======================

std::wstring widen(const std::string& utf8) {
    if (utf8.empty()) return std::wstring();
    int n = MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (n <= 0) throw CmdError("BAD_ARGS", "字符串不是合法 UTF-8");
    std::wstring w(static_cast<size_t>(n), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), &w[0], n);
    return w;
}

std::string narrow(const wchar_t* w) {
    if (!w || !*w) return std::string();
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, nullptr, 0, nullptr, nullptr);
    if (n <= 1) return std::string();
    std::string s(static_cast<size_t>(n - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, w, -1, &s[0], n, nullptr, nullptr);
    return s;
}

void to_proname(const std::string& utf8, ProName out) {
    std::wstring w = widen(utf8);
    if (w.size() > PRO_NAME_SIZE - 1)  // ProName 最长 31 字符
        throw CmdError("BAD_ARGS", "名称超过 31 字符: " + utf8);
    std::wmemcpy(out, w.c_str(), w.size() + 1);
}

void to_line(const std::string& utf8, ProLine out) {
    std::wstring w = widen(utf8);
    if (w.size() > PRO_LINE_SIZE - 1) throw CmdError("BAD_ARGS", "文本超过 ProLine 长度（79 字符）");
    std::wmemcpy(out, w.c_str(), w.size() + 1);
}

// ====================== 模型 ======================

static std::string lower(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return s;
}

// 去掉 .prt/.asm/.drw 及其后的版本号（.prt.3），返回基名；hint 返回扩展名暗示的类型（无则 -1）
static std::string strip_ext(const std::string& name, int* hint) {
    *hint = -1;
    std::string s = name;
    // 去掉版本号 ".<数字>"
    size_t dot = s.rfind('.');
    if (dot != std::string::npos && dot + 1 < s.size() &&
        std::all_of(s.begin() + dot + 1, s.end(), [](unsigned char c) { return std::isdigit(c); }))
        s = s.substr(0, dot);
    dot = s.rfind('.');
    if (dot != std::string::npos) {
        std::string ext = lower(s.substr(dot + 1));
        if (ext == "prt") *hint = 0;
        else if (ext == "asm") *hint = 1;
        else if (ext == "drw") *hint = 2;
        if (*hint >= 0) s = s.substr(0, dot);
    }
    return s;
}

static const ProMdlfileType kFileTypes[3] = {PRO_MDLFILE_PART, PRO_MDLFILE_ASSEMBLY, PRO_MDLFILE_DRAWING};

ProMdl find_model(const std::string& name) {
    int hint;
    std::string base = strip_ext(name, &hint);
    ProName pn;
    to_proname(base, pn);
    // 有扩展名则只试对应类型，否则依次试 part/assembly/drawing
    for (int i = 0; i < 3; ++i) {
        if (hint >= 0 && hint != i) continue;
        ProMdl m = nullptr;
        // TODO(实机核对): ProMdlnameInit(ProName, ProMdlfileType, ProMdl*)；老接口为 ProMdlInit(name, ProMdlType, &mdl)
        if (ProMdlnameInit(pn, kFileTypes[i], &m) == PRO_TK_NO_ERROR && m) return m;
    }
    throw CmdError("PRO_TK_E_NOT_FOUND", "会话中找不到模型: " + name);
}

std::string model_name(ProMdl m) {
    ProName n;
    // TODO(实机核对): ProMdlMdlnameGet(ProMdl, ProName)
    if (ProMdlMdlnameGet(m, n) != PRO_TK_NO_ERROR) return std::string();
    return narrow(n);
}

std::string model_type_name(ProMdl m) {
    ProMdlType t;
    if (ProMdlTypeGet(m, &t) != PRO_TK_NO_ERROR) return "other";
    switch (t) {
        case PRO_MDL_PART: return "part";
        case PRO_MDL_ASSEMBLY: return "assembly";
        case PRO_MDL_DRAWING: return "drawing";
        default: return "other";
    }
}

static ProMdl find_part_or_asm_check(ProMdl m, const char* want, const std::string& name) {
    if (model_type_name(m) != want)
        throw CmdError("PRO_TK_E_NOT_FOUND", "模型 " + name + " 不是 " + want);
    return m;
}

ProMdl find_part(const std::string& name) {
    return find_part_or_asm_check(find_model(name), "part", name);
}

ProDrawing find_drawing(const std::string& name) {
    int hint;
    const auto base = strip_ext(name, &hint);
    ProMdl m = find_part_or_asm_check(find_model(hint < 0 ? base + ".drw" : name), "drawing", name);
    return reinterpret_cast<ProDrawing>(m);  // ProDrawing 与 ProMdl 同为不透明句柄
}

std::string creo_release() {
    // TODO(实机核对): ProEngineerReleaseGet 是否存在及其参数类型（此处假设 ProLine，宽字符）；取不到则回落 unknown
#ifdef CADMCP_NO_RELEASE_GET
    return "unknown";
#else
    ProLine rel;
    if (ProEngineerReleaseGet(rel) == PRO_TK_NO_ERROR) return narrow(rel);
    return "unknown";
#endif
}

static void unit_mm(ProMdl owner, ProUnititem* mm) {
    ProName n;
    to_proname("mm", n);
    check(ProUnitInit(owner, n, mm), "ProUnitInit(mm)");
}

double model_mm_factor(ProMdl m) {
    ProUnitsystem us;
    check(ProMdlPrincipalunitsystemGet(m, &us), "ProMdlPrincipalunitsystemGet");
    ProUnititem len;
    check(ProUnitsystemUnitGet(&us, PRO_UNITTYPE_LENGTH, &len), "ProUnitsystemUnitGet(LENGTH)");
    ProUnititem mm;
    unit_mm(m, &mm);
    // mm → 模型长度单位：value_model = value_mm * scale + offset（长度 offset=0）
    ProUnitConversion conv;
    check(ProUnitConversionCalculate(&mm, &len, &conv), "ProUnitConversionCalculate(model)");
    return conv.scale;
}

// ====================== 特征 ======================

struct FeatCollect {
    std::vector<ProFeature> v;
};

static ProError feat_collect_cb(ProFeature* f, ProError, ProAppData d) {
    static_cast<FeatCollect*>(d)->v.push_back(*f);
    return PRO_TK_NO_ERROR;
}

std::vector<ProFeature> list_features(ProSolid s) {
    FeatCollect c;
    // TODO(实机核对): ProSolidFeatVisit(ProSolid, visit, filter, appdata)；filter 传 NULL 表示全部
    check(ProSolidFeatVisit(s, feat_collect_cb, nullptr, &c), "ProSolidFeatVisit");
    return c.v;
}

std::string feature_name(ProFeature* f) {
    ProName n;
    if (ProModelitemNameGet(reinterpret_cast<ProModelitem*>(f), n) != PRO_TK_NO_ERROR) return std::string();
    return narrow(n);
}

void set_feature_name(ProFeature* f, const std::string& name) {
    ProName n;
    to_proname(name, n);
    check(ProModelitemNameSet(reinterpret_cast<ProModelitem*>(f), n), "ProModelitemNameSet");
}

bool find_feature(ProSolid s, const std::string& name, ProFeature* out) {
    for (auto& f : list_features(s)) {
        if (feature_name(&f) == name) {
            *out = f;
            return true;
        }
    }
    return false;
}

// 取基准特征下的曲面 modelitem
struct SurfPick {
    ProModelitem item;
    bool found = false;
};

static ProError geom_surf_cb(ProGeomitem* g, ProError, ProAppData d) {
    auto* p = static_cast<SurfPick*>(d);
    if (!p->found) {
        p->item = *reinterpret_cast<ProModelitem*>(g);
        p->found = true;
    }
    return PRO_TK_NO_ERROR;
}

static bool datum_surface_of_feature(ProFeature* f, ProModelitem* out) {
    SurfPick sp;
    // TODO(实机核对): ProFeatureGeomitemVisit(ProFeature*, ProType, action, filter, appdata)
    ProFeatureGeomitemVisit(f, PRO_SURFACE, geom_surf_cb, nullptr, &sp);
    if (sp.found) *out = sp.item;
    return sp.found;
}

bool find_datum_plane(ProSolid s, const std::string& name, ProModelitem* surf_out) {
    // 1) 直接按名字找曲面（基准面的曲面名通常即基准名）
    ProName pn;
    to_proname(name, pn);
    // TODO(实机核对): ProModelitemByNameInit(ProMdl, ProType, ProName, ProModelitem*) 对基准面是否能用 PRO_SURFACE
    ProModelitem it;
    if (ProModelitemByNameInit(reinterpret_cast<ProMdl>(s), PRO_SURFACE, pn, &it) == PRO_TK_NO_ERROR) {
        *surf_out = it;
        return true;
    }
    // 2) 按特征名找基准特征，再取其曲面
    ProFeature f;
    if (find_feature(s, name, &f) && datum_surface_of_feature(&f, surf_out)) return true;
    // 3) Creo 默认模板基准面特征名为 DTM1/DTM2/DTM3（对应 RIGHT/TOP/FRONT）时的别名
    //    TODO(实机核对): 不同模板顺序可能不同；Creo 10 英文模板直接叫 RIGHT/TOP/FRONT，此分支多为兼容旧模板
    std::string alias;
    if (name == "RIGHT") alias = "DTM1";
    else if (name == "TOP") alias = "DTM2";
    else if (name == "FRONT") alias = "DTM3";
    if (!alias.empty() && find_feature(s, alias, &f) && datum_surface_of_feature(&f, surf_out)) return true;
    return false;
}

// ====================== 图纸 ======================

double sheet_mm_factor(ProDrawing d, int sheet) {
    if (sheet == 0) check(ProDrawingCurrentSheetGet(d, &sheet), "ProDrawingCurrentSheetGet");
    ProUnititem su;
    check(ProDrawingSheetUnitsGet(d, sheet, &su), "ProDrawingSheetUnitsGet");
    ProUnititem mm;
    unit_mm(reinterpret_cast<ProMdl>(d), &mm);
    ProUnitConversion conv;
    check(ProUnitConversionCalculate(&mm, &su, &conv), "ProUnitConversionCalculate(sheet)");
    return conv.scale;
}

void sheet_mm_to_drw(ProDrawing d, const std::array<double, 2>& mm, ProPoint3d out) {
    // TODO(实机核对): 假定图纸坐标原点在图纸左下角（Creo 绘图“屏幕坐标”约定），单位为图纸单位
    double f = sheet_mm_factor(d);
    out[0] = mm[0] * f;
    out[1] = mm[1] * f;
    out[2] = 0.0;
}

static double view_sheet_transform(ProDrawing d, ProView v, ProMatrix screen_to_sheet) {
    int sheet = 0;
    check(ProDrawingViewSheetGet(d, v, &sheet), "ProDrawingViewSheetGet");
    ProName size;
    check(ProDrawingSheetTrfGet(d, sheet, size, screen_to_sheet), "ProDrawingSheetTrfGet");
    return sheet_mm_factor(d, sheet);
}

void sheet_position_to_screen(ProDrawing d, int sheet, const std::array<double, 2>& mm, ProPoint3d out) {
    ProMatrix screen_to_sheet;
    ProName size;
    check(ProDrawingSheetTrfGet(d, sheet, size, screen_to_sheet), "ProDrawingSheetTrfGet");
    double factor = sheet_mm_factor(d, sheet);
    double x = mm[0] * factor - screen_to_sheet[3][0];
    double y = mm[1] * factor - screen_to_sheet[3][1];
    double a = screen_to_sheet[0][0], b = screen_to_sheet[1][0];
    double c = screen_to_sheet[0][1], e = screen_to_sheet[1][1];
    double det = a * e - b * c;
    if (!std::isfinite(det) || det == 0.0)
        throw CmdError("PRO_TK_BAD_CONTEXT", "图纸屏幕坐标变换不可逆");
    out[0] = (e * x - b * y) / det;
    out[1] = (a * y - c * x) / det;
    out[2] = 0.0;
}

void sheet_mm_to_screen(ProDrawing d, ProView v, const std::array<double, 2>& mm, ProPoint3d out) {
    int sheet = 0;
    check(ProDrawingViewSheetGet(d, v, &sheet), "ProDrawingViewSheetGet");
    sheet_position_to_screen(d, sheet, mm, out);
}

static std::map<std::string, ProView>& view_aliases() {
    static std::map<std::string, ProView> m;
    return m;
}

void register_view_alias(const std::string& alias, ProView v) { view_aliases()[alias] = v; }

ProView find_view(ProDrawing d, const std::string& view_name) {
    auto it = view_aliases().find(view_name);  // 别名优先（TOOLKIT 建的视图名由 Creo 指定，不一定能改）
    if (it != view_aliases().end()) return it->second;
    ProView* views = nullptr;
    // TODO(实机核对): ProDrawingViewsCollect(ProDrawing, ProView** array)；用 ProArrayFree 释放
    check(ProDrawingViewsCollect(d, &views), "ProDrawingViewsCollect");
    int n = 0;
    ProArraySizeGet(views, &n);
    ProView result;
    bool ok = false;
    for (int i = 0; i < n && !ok; ++i) {
        ProName nm;
        // TODO(实机核对): ProDrawingViewNameGet(ProDrawing, ProView, ProName)
        if (ProDrawingViewNameGet(d, views[i], nm) == PRO_TK_NO_ERROR && narrow(nm) == view_name) {
            result = views[i];
            ok = true;
        }
    }
    ProArrayFree(reinterpret_cast<ProArray*>(&views));
    if (!ok) throw CmdError("PRO_TK_E_NOT_FOUND", "找不到视图: " + view_name);
    return result;
}

// ---- 边拾取 ----

struct PickCtx {
    ProMatrix model_to_screen, screen_to_sheet, member_to_model;
    double px, py;
    ProSolid solid = nullptr;
    ProSurface surface = nullptr;
    ProAsmcomppath* component = nullptr;
    int top_component_id = -1;
    double best = 1e300;
    double best_parameter = 0;
    double rim_z = 0, rim_radius = 0, rim_tolerance = 0;
    ProEdge best_edge = nullptr;
    ProSolid best_owner = nullptr;
    ProAsmcomppath best_path{};
};

static bool matches_shaft_rim(ProEdge edge, const PickCtx& ctx) {
    ProEnttype type;
    if (ProEdgeTypeGet(edge, &type) != PRO_TK_NO_ERROR || (type != PRO_ENT_ARC && type != PRO_ENT_CIRCLE))
        return false;
    for (double t : {0.0, 0.25, 0.5, 0.75, 1.0}) {
        ProVector point;
        if (ProEdgeXyzdataEval(edge, t, point, nullptr, nullptr, nullptr) != PRO_TK_NO_ERROR ||
            std::abs(point[1] - ctx.rim_z) > ctx.rim_tolerance ||
            std::abs(std::hypot(point[0], point[2]) - ctx.rim_radius) > ctx.rim_tolerance)
            return false;
    }
    return true;
}

static ProError edge_cb(ProEdge edge, ProError, ProAppData d) {
    auto* c = static_cast<PickCtx*>(d);
    if (c->rim_radius > 0 && !matches_shaft_rim(edge, *c)) return PRO_TK_NO_ERROR;
    const int N = 24;  // 每条边采样点数；直线/圆弧足够
    double ax = 0, ay = 0;
    for (int i = 0; i <= N; ++i) {
        double t = static_cast<double>(i) / N;
        ProVector point;
        if (ProEdgeXyzdataEval(edge, t, point, nullptr, nullptr, nullptr) != PRO_TK_NO_ERROR)
            return PRO_TK_NO_ERROR;
        if (c->component) ProPntTrfEval(point, c->member_to_model, point);
        ProPntTrfEval(point, c->model_to_screen, point);
        ProPntTrfEval(point, c->screen_to_sheet, point);
        if (i > 0) {
            double dx = point[0] - ax, dy = point[1] - ay;
            double length_squared = dx * dx + dy * dy;
            double fraction = length_squared > 0 ? ((c->px - ax) * dx + (c->py - ay) * dy) / length_squared : 0.0;
            fraction = std::clamp(fraction, 0.0, 1.0);
            double distance = std::hypot(ax + fraction * dx - c->px, ay + fraction * dy - c->py);
            if (distance < c->best) {
                c->best = distance;
                c->best_parameter = (i - 1 + fraction) / N;
                c->best_edge = edge;
                c->best_owner = c->solid;
                c->best_path = c->component ? *c->component : ProAsmcomppath{};
            }
        }
        ax = point[0];
        ay = point[1];
    }
    return PRO_TK_NO_ERROR;
}

static ProError contour_cb(ProContour contour, ProError, ProAppData d) {
    auto* c = static_cast<PickCtx*>(d);
    ProError status = ProContourEdgeVisit(c->surface, contour, edge_cb, nullptr, d);
    return status == PRO_TK_E_NOT_FOUND ? PRO_TK_NO_ERROR : status;
}

static ProError surface_cb(ProSurface surf, ProError, ProAppData d) {
    static_cast<PickCtx*>(d)->surface = surf;
    ProError status = ProSurfaceContourVisit(surf, contour_cb, nullptr, d);
    return status == PRO_TK_E_NOT_FOUND ? PRO_TK_NO_ERROR : status;
}

static ProError visit_part_surfaces(ProSolid solid, PickCtx& ctx) {
    ctx.solid = solid;
    ProSolidBody* bodies = nullptr;
    ProError status = ProSolidBodiesCollect(solid, &bodies);
    if (status != PRO_TK_NO_ERROR) return status;
    int count = 0;
    if (bodies) status = ProArraySizeGet(bodies, &count);
    for (int i = 0; i < count && status == PRO_TK_NO_ERROR; ++i) {
        status = ProSolidBodySurfaceVisit(&bodies[i], surface_cb, &ctx);
        if (status == PRO_TK_E_NOT_FOUND) status = PRO_TK_NO_ERROR;
    }
    if (bodies) ProArrayFree(reinterpret_cast<ProArray*>(&bodies));
    return status;
}

static ProError component_cb(ProAsmcomppath* path, ProSolid handle, ProBoolean down, ProAppData data) {
    if (down != PRO_B_TRUE || !handle) return PRO_TK_NO_ERROR;
    auto& ctx = *static_cast<PickCtx*>(data);
    if (ctx.top_component_id >= 0 && (path->table_num < 1 || path->comp_id_table[0] != ctx.top_component_id))
        return PRO_TK_NO_ERROR;
    ProMdlType type;
    ProError status = ProMdlTypeGet(reinterpret_cast<ProMdl>(handle), &type);
    if (status != PRO_TK_NO_ERROR) return status;
    if (type != PRO_MDL_PART) return PRO_TK_NO_ERROR;
    status = ProAsmcomppathTrfGet(path, PRO_B_TRUE, ctx.member_to_model);
    if (status != PRO_TK_NO_ERROR) return status;
    ctx.component = path;
    status = visit_part_surfaces(handle, ctx);
    ctx.component = nullptr;
    return status;
}

static ProError set_pick_point(ProSelection* selection, const PickCtx& ctx) {
    ProPoint3d point;
    ProError status = ProEdgeXyzdataEval(ctx.best_edge, ctx.best_parameter, point, nullptr, nullptr, nullptr);
    if (status == PRO_TK_NO_ERROR) return ProSelectionPoint3dSet(point, selection);
    return status;
}

static ProError make_edge_selection(ProView v, PickCtx& ctx, ProSelection* selection) {
    ProGeomitem item;
    ProError status = ProEdgeToGeomitem(ctx.best_owner, ctx.best_edge, &item);
    if (status != PRO_TK_NO_ERROR) return status;
    status = ProSelectionAlloc(ctx.best_path.table_num ? &ctx.best_path : nullptr, &item, selection);
    if (status != PRO_TK_NO_ERROR) return status;
    status = ProSelectionViewSet(v, selection);
    if (status == PRO_TK_NO_ERROR) status = set_pick_point(selection, ctx);
    if (status != PRO_TK_NO_ERROR) ProSelectionFree(selection);
    return status;
}

ProSelection pick_edge_at(ProDrawing d, ProView v, const std::array<double, 2>& sheet_mm, double tol_mm,
                          int top_component_id) {
    PickCtx ctx{};
    ctx.top_component_id = top_component_id;
    ProSolid solid = nullptr;
    check(ProDrawingViewSolidGet(d, v, &solid), "ProDrawingViewSolidGet");
    check(ProDrawingViewTransformGet(d, v, PRO_B_TRUE, ctx.model_to_screen), "ProDrawingViewTransformGet");
    double f = view_sheet_transform(d, v, ctx.screen_to_sheet);
    ctx.px = sheet_mm[0] * f;
    ctx.py = sheet_mm[1] * f;

    ProMdlType type;
    check(ProMdlTypeGet(reinterpret_cast<ProMdl>(solid), &type), "ProMdlTypeGet");
    if (type == PRO_MDL_PART && top_component_id < 0) {
        check(visit_part_surfaces(solid, ctx), "visit part surfaces");
    } else if (type == PRO_MDL_ASSEMBLY) {
        check(ProSolidDispCompVisit(solid, component_cb, nullptr, &ctx), "ProSolidDispCompVisit");
    } else {
        throw CmdError("PRO_TK_INVALID_TYPE", "视图模型类型不支持拾取模型边");
    }

    if (!ctx.best_edge || ctx.best > tol_mm * f)
        throw CmdError("PRO_TK_E_NOT_FOUND", "视图内该点附近没有模型边（容差 " + std::to_string(tol_mm) + " mm）");

    ProSelection sel = nullptr;
    check(make_edge_selection(v, ctx, &sel), "create drawing edge selection");
    return sel;
}

ProSelection pick_shaft_rim(ProDrawing d, ProView v, double axial_mm, double diameter_mm) {
    if (!std::isfinite(axial_mm) || !std::isfinite(diameter_mm) || diameter_mm <= 0)
        throw CmdError("BAD_ARGS", "invalid shaft rim");
    PickCtx ctx{};
    ProSolid solid = nullptr;
    check(ProDrawingViewSolidGet(d, v, &solid), "ProDrawingViewSolidGet(shaft)");
    ProMdlType type;
    check(ProMdlTypeGet(reinterpret_cast<ProMdl>(solid), &type), "ProMdlTypeGet(shaft)");
    if (type != PRO_MDL_PART) throw CmdError("BAD_ARGS", "shaft rim must belong to a part view");
    check(ProDrawingViewTransformGet(d, v, PRO_B_TRUE, ctx.model_to_screen), "ProDrawingViewTransformGet");
    view_sheet_transform(d, v, ctx.screen_to_sheet);
    double units = model_mm_factor(reinterpret_cast<ProMdl>(solid));
    ctx.rim_z = axial_mm * units;
    ctx.rim_radius = diameter_mm * units / 2;
    ctx.rim_tolerance = 0.0001 * units;
    // Pick the upper intersection of the exact model rim with the section plane.
    ProVector point{-ctx.rim_radius, ctx.rim_z, 0};
    check(ProPntTrfEval(point, ctx.model_to_screen, point), "ProPntTrfEval(shaft screen)");
    check(ProPntTrfEval(point, ctx.screen_to_sheet, point), "ProPntTrfEval(shaft sheet)");
    ctx.px = point[0];
    ctx.py = point[1];
    check(visit_part_surfaces(solid, ctx), "visit shaft surfaces");
    if (!ctx.best_edge) throw CmdError("PRO_TK_E_NOT_FOUND", "no circular edge at the specified shaft rim");
    ProSelection selection = nullptr;
    check(make_edge_selection(v, ctx, &selection), "create shaft rim selection");
    return selection;
}

}  // namespace cadmcp
