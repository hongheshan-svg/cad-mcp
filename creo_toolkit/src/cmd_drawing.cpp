// 出图细节命令（协议见 docs/CREO_TOOLKIT.md §3.3）。
// 视图由 CREOSON 创建，本文件只做：注释、尺寸、基准、形位公差、粗糙度、表格、剖视、球标、回读。
// 约定：入参图纸坐标为 mm、左下角原点；用 sheet_mm_to_drw 换算成图纸单位坐标。
// 注意：本机无 TOOLKIT 头文件，API 名称凭文档记忆编写；不确定处统一标 TODO(实机核对)。
// 命令处理函数的参数名统一为 a，且只在处理函数内读取参数键（tests/test_toolkit_drawing_cmds.py 依赖此约定）。
extern "C" {
#include <ProToolkit.h>
#include <ProMdl.h>
#include <ProSolid.h>
#include <ProDrawing.h>
#include <ProDtlnote.h>
#include <ProNote.h>
#include <ProDtlentity.h>
#include <ProDtlattach.h>
#include <ProDtlsymdef.h>
#include <ProDtlsyminst.h>
#include <ProDwgtable.h>
#include <ProBomballoon.h>
#include <ProAsmcomp.h>
#include <ProFeature.h>
#include <ProDimension.h>
#include <ProGtol.h>
#include <ProGtolAttach.h>
#include <ProSetDatumTag.h>
#include <ProSelection.h>
#include <ProModelitem.h>
#include <ProXsec.h>
#include <ProAxis.h>
#include <ProAnnotation.h>
#include <ProArray.h>
#include <ProAsmcomppath.h>
#include <ProUtil.h>
#include <ProDrawingView.h>
#include <ProEdge.h>
#include <ProGeomitemdata.h>
#include <ProPoint.h>
#include <ProCurvedata.h>
#include <Pro2dEntdef.h>
}

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <cwctype>
#include <exception>
#include <iomanip>
#include <limits>
#include <locale>
#include <memory>
#include <set>
#include <sstream>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

#include "registry.h"
#include "util.h"

namespace cadmcp {
namespace {

using Pt = std::array<double, 2>;

// 回读视图名回调用的上下文（服务单线程，安全）
ProDrawing g_readback_drawing = nullptr;

// ---------- 通用小工具 ----------

using NoteData = std::unique_ptr<std::remove_pointer_t<ProDtlnotedata>, decltype(&ProDtlnotedataFree)>;
using DetailAttachment = std::unique_ptr<std::remove_pointer_t<ProDtlattach>, decltype(&ProDtlattachFree)>;

// 图纸 mm 长度 → 图纸单位长度（图纸单位与模型单位换算同 model_mm_factor）

// UTF-8 按 '\n' 切行
std::vector<std::string> split_lines(const std::string& s) {
    std::vector<std::string> out;
    std::string cur;
    for (char c : s) {
        if (c == '\n') { out.push_back(cur); cur.clear(); }
        else if (c != '\r') cur.push_back(c);
    }
    out.push_back(cur);
    return out;
}

// 构造 ProDtlattach：free（无引线，位置即文字位置）
ProDtlattach make_free_attach(ProDrawing d, const Pt& pos_mm, int screen_sheet = 0) {
    ProPoint3d p;
    if (screen_sheet) sheet_position_to_screen(d, screen_sheet, pos_mm, p);
    else sheet_mm_to_drw(d, pos_mm, p);
    ProDtlattach att = nullptr;
    // TODO(实机核对): ProDtlattachAlloc(type, view, position, attach_pt, &att) 参数顺序与 PRO_DTLATTACHTYPE_FREE 枚举名
    check(ProDtlattachAlloc(PRO_DTLATTACHTYPE_FREE, nullptr, p, nullptr, &att), "ProDtlattachAlloc(FREE)");
    return att;
}

// 参数化附着从 selection 读取所属视图、模型边和引线终点。
ProDtlattach make_leader_attach(ProSelection sel) {
    ProPoint3d unused{};
    ProDtlattach att = nullptr;
    check(ProDtlattachAlloc(PRO_DTLATTACHTYPE_PARAMETRIC, nullptr, unused, sel, &att), "ProDtlattachAlloc(PARAMETRIC)");
    return att;
}

// 创建并显示一个注释，返回注释 id；leader_sel 非空则带引线
int create_note(ProDrawing d, const std::vector<std::string>& lines, const Pt& at_mm, double height_mm,
                ProSelection leader_sel, int screen_sheet = 0) {
    ProDtlnotedata data = nullptr;
    check(ProDtlnotedataAlloc((ProMdl)d, &data), "ProDtlnotedataAlloc");
    NoteData owned_note(data, ProDtlnotedataFree);

    ProTextStyle style = nullptr;
    check(ProTextStyleAlloc(&style), "ProTextStyleAlloc");
    auto release_style = [](ProTextStyle p) { ProTextStyleFree(&p); };
    std::unique_ptr<std::remove_pointer_t<ProTextStyle>, decltype(release_style)> owned_style(style, release_style);
    check(ProTextStyleHeightSet(style, height_mm * sheet_mm_factor(d)), "ProTextStyleHeightSet");

    for (const auto& ln : lines) {
        ProDtlnoteline line = nullptr;
        check(ProDtlnotelineAlloc(&line), "ProDtlnotelineAlloc");
        ProDtlnotetext text = nullptr;
        check(ProDtlnotetextAlloc(&text), "ProDtlnotetextAlloc");
        ProLine value;
        to_line(ln, value);
        check(ProDtlnotetextStringSet(text, value), "ProDtlnotetextStringSet");
        check(ProDtlnotetextStyleSet(text, style), "ProDtlnotetextStyleSet");
        // TODO(实机核对): 也可能是 ProDtlnotelineTextsSet(line, ProArray)；此处用 Add 形式
        check(ProDtlnotelineTextAdd(line, text), "ProDtlnotelineTextAdd");
        check(ProDtlnotedataLineAdd(data, line), "ProDtlnotedataLineAdd");
    }

    // 文字位置：free 附着
    DetailAttachment attachment(make_free_attach(d, at_mm, screen_sheet), ProDtlattachFree);
    check(ProDtlnotedataAttachmentSet(data, attachment.get()), "ProDtlnotedataAttachmentSet");

    // 引线：指向模型边
    DetailAttachment leader(nullptr, ProDtlattachFree);
    if (leader_sel) {
        leader.reset(make_leader_attach(leader_sel));
        check(ProDtlnotedataLeaderAdd(data, leader.get()), "ProDtlnotedataLeaderAdd");
    }

    ProDtlnote note;
    check(ProDtlnotedataDisplayedSet(data, PRO_B_TRUE), "ProDtlnotedataDisplayedSet");
    check(ProDtlnoteCreate((ProMdl)d, nullptr, data, &note), "ProDtlnoteCreate");
    return note.id;
}

using SymbolData = std::unique_ptr<std::remove_pointer_t<ProDtlsyminstdata>, decltype(&ProDtlsyminstdataFree)>;
using SymbolDefinitionData = std::unique_ptr<std::remove_pointer_t<ProDtlsymdefdata>, decltype(&ProDtlsymdefdataFree)>;
using SymbolVariantText = std::unique_ptr<std::remove_pointer_t<ProDtlvartext>, decltype(&ProDtlvartextFree)>;

ProDtlsymdef surface_finish_definition(ProDrawing drawing, const std::string& family) {
    auto folder = widen("surffins\\" + family);
    ProName filename = L"standard1";
    ProDtlsymdef definition{};
    const auto status = ProDrawingSystemDtlsymdefRetrieve(reinterpret_cast<ProMdl>(drawing), folder.data(), filename,
                                                          PRO_VALUE_UNUSED, PRO_B_FALSE, &definition);
    if (status == PRO_TK_NO_ERROR) return definition;
    if (status != PRO_TK_E_FOUND) check(status, "ProDrawingSystemDtlsymdefRetrieve(surface finish)");
    ProDtlsymdef* definitions = nullptr;
    check(ProDrawingDtlsymdefsCollect(drawing, &definitions), "ProDrawingDtlsymdefsCollect");
    auto owned = own_array(definitions);
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(definitions), &count), "ProArraySizeGet(symbol definitions)");
    for (int i = 0; i < count; ++i) {
        ProDtlsymdefdata data = nullptr;
        check(ProDtlsymdefDataGet(&definitions[i], &data), "ProDtlsymdefDataGet");
        SymbolDefinitionData owned_data(data, ProDtlsymdefdataFree);
        ProName name{};
        ProPath path{};
        if (ProDtlsymdefdataNameGet(data, name) != PRO_TK_NO_ERROR || std::wcscmp(name, filename) != 0
                || ProDtlsymdefdataPathGet(data, path) != PRO_TK_NO_ERROR) continue;
        auto location = narrow(path);
        std::replace(location.begin(), location.end(), '\\', '/');
        if (location.find("surffins/" + family + "/") != std::string::npos) return definitions[i];
    }
    throw CmdError("SURFACE_FINISH_DEFINITION", "The drawing already contains a different standard1 symbol definition");
}

constexpr std::pair<const char*, ProGtolType> GTOL_TYPES[] = {
    {"flatness", PROGTOLTYPE_FLATNESS}, {"straightness", PROGTOLTYPE_STRAIGHTNESS},
    {"roundness", PROGTOLTYPE_CIRCULAR}, {"cylindricity", PROGTOLTYPE_CYLINDRICAL},
    {"parallelism", PROGTOLTYPE_PARALLEL}, {"perpendicularity", PROGTOLTYPE_PERPENDICULAR},
    {"angularity", PROGTOLTYPE_ANGULAR}, {"position", PROGTOLTYPE_POSITION},
    {"coaxiality", PROGTOLTYPE_CONCENTRICITY}, {"symmetry", PROGTOLTYPE_SYMMETRY},
    {"circular_runout", PROGTOLTYPE_CIRCULAR_RUNOUT}, {"total_runout", PROGTOLTYPE_TOTAL_RUNOUT},
};

// ---------- 回读辅助 ----------

struct CountCtx { int count = 0; };

template <typename Item>
ProError count_visit(Item*, ProError status, ProAppData data) {
    if (status == PRO_TK_NO_ERROR) static_cast<CountCtx*>(data)->count++;
    return status;
}

ProError view_name_visit(ProView view, ProError /*status*/, ProAppData data) {
    auto* names = (std::vector<std::string>*)data;
    ProName nm;
    // TODO(实机核对): ProDrawingViewNameGet(drawing, view, name)
    if (ProDrawingViewNameGet(g_readback_drawing, view, nm) == PRO_TK_NO_ERROR) names->push_back(narrow(nm));
    return PRO_TK_NO_ERROR;
}

template <typename T>
auto own_array(T* items) {
    return std::unique_ptr<T, void(*)(T*)>(items, [](T* p) {
        auto array = reinterpret_cast<ProArray>(p);
        ProArrayFree(&array);
    });
}

// 图纸注释或表格单元格文字（多行以 \n 连接）
std::string detail_note_text(ProDtlnotedata nd) {
    std::string out;
    ProDtlnoteline* lines = nullptr;
    if (ProDtlnotedataLinesCollect(nd, &lines) == PRO_TK_NO_ERROR && lines) {
        auto owned_lines = own_array(lines);
        int nl = 0;
        ProArraySizeGet((ProArray)lines, &nl);
        for (int i = 0; i < nl; ++i) {
            ProDtlnotetext* texts = nullptr;
            if (ProDtlnotelineTextsCollect(lines[i], &texts) == PRO_TK_NO_ERROR && texts) {
                auto owned_texts = own_array(texts);
                int nt = 0;
                ProArraySizeGet((ProArray)texts, &nt);
                if (i > 0) out += "\n";
                for (int j = 0; j < nt; ++j) {
                    ProLine text;
                    if (ProDtlnotetextStringGet(texts[j], text) == PRO_TK_NO_ERROR) out += narrow(text);
                }
            }
        }
    }
    return out;
}

std::string table_cell_text(ProDwgtable* t, int col, int row, bool displayed = false) {
    ProDtlnote note;
    if (ProDwgtableCellNoteGet(t, col, row, &note) != PRO_TK_NO_ERROR) return "";
    ProDtlnotedata nd = nullptr;
    auto mode = displayed ? PRODISPMODE_NUMERIC : PRODISPMODE_SYMBOLIC;
    if (ProDtlnoteDataGet(&note, nullptr, mode, &nd) != PRO_TK_NO_ERROR) return "";
    NoteData owned_note(nd, ProDtlnotedataFree);
    return detail_note_text(nd);
}

struct DimensionReadback {
    ProDrawing drawing;
    bool include_targets;
    json dimensions = json::array();
    std::exception_ptr error;
};

bool plate_pitch_symbol(const std::string& symbol) {
    return symbol.rfind("CADMCP_PITCH_", 0) == 0;
}

json pitch_attachment_centers(ProDrawing d, ProView view, ProDimension* dim) {
    ProDimAttachment* attachments = nullptr;
    ProDimSense* senses = nullptr;
    auto status = ProDrawingDimAttachpointsGet(d, dim, &attachments, &senses);
    std::unique_ptr<ProDimAttachment, decltype(&ProDimattachmentarrayFree)> owned(attachments, ProDimattachmentarrayFree);
    auto owned_senses = own_array(senses);
    int count = 0, sense_count = 0;
    ProSolid solid = nullptr;
    if (status != PRO_TK_NO_ERROR || !attachments || !senses ||
        ProArraySizeGet(reinterpret_cast<ProArray>(attachments), &count) != PRO_TK_NO_ERROR || count != 2 ||
        ProArraySizeGet(reinterpret_cast<ProArray>(senses), &sense_count) != PRO_TK_NO_ERROR || sense_count != 2 ||
        ProDrawingViewSolidGet(d, view, &solid) != PRO_TK_NO_ERROR || !solid) return json::array();
    auto model = reinterpret_cast<ProMdl>(solid);
    const double units_per_mm = model_mm_factor(model);
    json centers = json::array();
    for (int i = 0; i < count; ++i) {
        ProModelitem item{};
        ProEdge edge{};
        ProEnttype curve_type;
        if (!attachments[i][0] || attachments[i][1] || senses[i].type != PRO_DIM_SNS_TYP_PNT ||
            senses[i].sense != PRO_POINT_TYP_CENTER || ProSelectionVerify(attachments[i][0]) != PRO_TK_NO_ERROR ||
            ProSelectionModelitemGet(attachments[i][0], &item) != PRO_TK_NO_ERROR ||
            item.type != PRO_EDGE || item.owner != model || ProGeomitemToEdge(&item, &edge) != PRO_TK_NO_ERROR ||
            ProEdgeTypeGet(edge, &curve_type) != PRO_TK_NO_ERROR || (curve_type != PRO_ENT_ARC && curve_type != PRO_ENT_CIRCLE))
            return json::array();
        ProGeomitemdata* geometry = nullptr;
        if (ProGeomitemdataGet(&item, &geometry) != PRO_TK_NO_ERROR || !geometry) return json::array();
        ProPoint3d center{};
        auto read = ProArcdataGet(geometry->data.p_curve_data, nullptr, nullptr, center, nullptr, nullptr, nullptr);
        ProGeomitemdataFree(&geometry);
        if (read != PRO_TK_NO_ERROR || !std::isfinite(center[0]) || !std::isfinite(center[2])) return json::array();
        centers.push_back({center[0] / units_per_mm, -center[2] / units_per_mm});
    }
    return centers;
}

json dimension_attachment_identities(ProDrawing drawing, ProDimension* dim);

ProError read_dimension(ProDimension* dim, ProError status, ProAppData data) {
    if (status != PRO_TK_NO_ERROR) return status;
    auto& out = *static_cast<DimensionReadback*>(data);
    try {
        auto d = out.drawing;
        ProView view = nullptr;
        auto view_status = ProDrawingDimensionViewGet(d, dim, &view);
        if (view_status == PRO_TK_NOT_DISPLAYED) return PRO_TK_NO_ERROR;
        check(view_status, "ProDrawingDimensionViewGet");
        if (!view) return PRO_TK_NO_ERROR;
        ProBoolean displayed = PRO_B_FALSE;
        check(ProDrawingDimensionIsDisplayed(d, dim, &displayed), "ProDrawingDimensionIsDisplayed");
        if (displayed != PRO_B_TRUE) return PRO_TK_NO_ERROR;

        ProBoolean ordinate = PRO_B_FALSE;
        ProDimension base{};
        check(ProDrawingDimIsOrdinate(d, dim, &ordinate, &base), "ProDrawingDimIsOrdinate");
        ProDimensiontype type;
        check(ProDimensionTypeGet(dim, &type), "ProDimensionTypeGet");
        if (ordinate != PRO_B_TRUE && type != PRODIMTYPE_LINEAR) return PRO_TK_NO_ERROR;

        ProBoolean associative = PRO_B_FALSE;
        check(ProDrawingDimIsAssociative(d, dim, &associative), "ProDrawingDimIsAssociative");
        ProDimensionValueDisplay display;
        check(ProDimensionValuedisplayGet(dim, &display), "ProDimensionValuedisplayGet");

        int sheet = 0;
        check(ProDrawingViewSheetGet(d, view, &sheet), "ProDrawingViewSheetGet");
        double units_per_mm;
        if (dim->owner == reinterpret_cast<ProMdl>(d)) {
            units_per_mm = sheet_mm_factor(d, sheet);
            ProSolid solid = nullptr;
            if (ProDrawingViewSolidGet(d, view, &solid) != PRO_TK_NO_ERROR || !solid) return PRO_TK_NO_ERROR;
            // A drawing-owned dimension in a mixed-unit view needs separate native validation.
            if (std::abs(model_mm_factor(reinterpret_cast<ProMdl>(solid)) / units_per_mm - 1.0) > 1e-9)
                return PRO_TK_NO_ERROR;
        } else {
            units_per_mm = model_mm_factor(dim->owner);
        }
        double value;
        check(ProDimensionNomvalueGet(dim, &value), "ProDimensionNomvalueGet");
        value /= units_per_mm;
        if (!std::isfinite(value)) return PRO_TK_NO_ERROR;
        ProName name{}, view_name{};
        check(ProDimensionSymbolGet(dim, name), "ProDimensionSymbolGet");
        check(ProDrawingViewNameGet(d, view, view_name), "ProDrawingViewNameGet");
        json row{{"id", dim->id}, {"name", narrow(name)}, {"view", narrow(view_name)}, {"sheet", sheet},
                 {"kind", ordinate == PRO_B_TRUE ? "ordinate" : "linear"}, {"value_mm", value},
                 {"drawing_owned", dim->owner == reinterpret_cast<ProMdl>(d)},
                 {"associative", associative == PRO_B_TRUE}, {"nominal", display == PRO_DIMVALUEDISPLAY_NOMINAL}};
        if (out.include_targets && dim->owner == reinterpret_cast<ProMdl>(d) && ordinate != PRO_B_TRUE && associative == PRO_B_TRUE) {
            auto targets = dimension_attachment_identities(d, dim);
            if (!targets.empty() && std::all_of(targets.begin(), targets.end(), [](const json& target) { return target.is_string(); }))
                row["attachment_targets"] = std::move(targets);
        }
        if (plate_pitch_symbol(narrow(name))) {
            ProLine prefix{}, suffix{};
            row["prefix"] = ProDimensionPrefixGet(dim, prefix) == PRO_TK_NO_ERROR ? narrow(prefix) : "";
            row["suffix"] = ProDimensionSuffixGet(dim, suffix) == PRO_TK_NO_ERROR ? narrow(suffix) : "";
            row["pitch_ends_mm"] = pitch_attachment_centers(d, view, dim);
        }
        out.dimensions.push_back(std::move(row));
        return PRO_TK_NO_ERROR;
    } catch (...) {
        out.error = std::current_exception();
        return PRO_TK_GENERAL_ERROR;
    }
}

void visit_drawing_dimensions(ProDrawing d, ProDimensionVisitAction action, ProAppData data, const std::exception_ptr& error) {
    auto check_visit = [&](ProError status, const char* api) {
        if (error) std::rethrow_exception(error);
        if (status != PRO_TK_E_NOT_FOUND) check(status, api);
    };
    for (auto type : {PRO_DIMENSION, PRO_REF_DIMENSION}) {
        check_visit(ProDrawingDimensionVisit(d, type, action, nullptr, data), "ProDrawingDimensionVisit");
    }
    ProSolid* solids = nullptr;
    auto status = ProDrawingSolidsCollect(d, &solids);
    auto owned_solids = own_array(solids);
    if (status == PRO_TK_E_NOT_FOUND) return;
    check(status, "ProDrawingSolidsCollect");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(solids), &count), "ProArraySizeGet(solids)");
    for (int i = 0; i < count; ++i) {
        for (auto reference : {PRO_B_FALSE, PRO_B_TRUE}) {
            check_visit(ProSolidDimensionVisit(solids[i], reference, action, nullptr, data), "ProSolidDimensionVisit");
        }
    }
}

json native_drawing_dimensions(ProDrawing d, bool include_targets = false) {
    DimensionReadback out{d, include_targets};
    visit_drawing_dimensions(d, read_dimension, &out, out.error);
    return std::move(out.dimensions);
}

struct AnnotationReferences {
    ProDrawing drawing;
    json items = json::array();
    std::exception_ptr error;
};

json selection_identity(ProSelection selection) {
    ProModelitem item{};
    ProAsmcomppath path{};
    if (!selection || ProSelectionModelitemGet(selection, &item) != PRO_TK_NO_ERROR || !item.owner || item.id < 0 ||
        ProSelectionAsmcomppathGet(selection, &path) != PRO_TK_NO_ERROR || path.table_num < 0 ||
        static_cast<size_t>(path.table_num) > sizeof(path.comp_id_table) / sizeof(path.comp_id_table[0]) ||
        (path.table_num > 0 && !path.owner)) return nullptr;
    json occurrence = json::array();
    for (int i = 0; i < path.table_num; ++i) occurrence.push_back(path.comp_id_table[i]);
    return json::array({model_name(item.owner), static_cast<int>(item.type), item.id,
                        path.table_num > 0 ? model_name(reinterpret_cast<ProMdl>(path.owner)) : "", occurrence});
}

struct DatumAttachment {
    ProSelection selection = nullptr;
    ~DatumAttachment() { if (selection) ProSelectionFree(&selection); }
};

std::string datum_label(ProSetDatumTag& tag) {
    wchar_t* label = nullptr;
    auto status = ProSetdatumtagLabelGet(&tag, &label);
    std::unique_ptr<wchar_t, decltype(&ProWstringFree)> owned(label, ProWstringFree);
    check(status, "ProSetdatumtagLabelGet");
    return label ? narrow(label) : std::string{};
}

struct DatumPlacement {
    bool attached = false;
    json target = nullptr;
};

DatumPlacement datum_attachment(ProSetDatumTag& tag) {
    DatumAttachment attachment;
    auto status = ProSetdatumtagAttachmentGet(&tag, &attachment.selection);
    if (status == PRO_TK_E_NOT_FOUND) {
        // A tag can refer directly to its datum without returning a drawing selection.
        ProModelitem item{};
        return {ProSetdatumtagPlacementGet(&tag, &item) == PRO_TK_NO_ERROR && item.owner && item.id >= 0, nullptr};
    }
    check(status, "ProSetdatumtagAttachmentGet");
    if (!attachment.selection || ProSelectionVerify(attachment.selection) != PRO_TK_NO_ERROR) return {};
    return {true, selection_identity(attachment.selection)};
}

struct DatumReferences {
    AnnotationReferences& out;
    ProView* views;
    int count;
};

ProError read_datum_reference(ProSetDatumTag* tag, ProError status, ProAppData data) {
    if (status != PRO_TK_NO_ERROR) return status;
    auto& inventory = *static_cast<DatumReferences*>(data);
    auto& out = inventory.out;
    try {
        for (int i = 0; i < inventory.count; ++i) {
            auto view = inventory.views[i];
            ProBoolean shown = PRO_B_FALSE;
            status = ProDrawingSetDatumTagIsShown(tag, out.drawing, view, &shown);
            if (status == PRO_TK_BAD_CONTEXT || status == PRO_TK_E_AMBIGUOUS || status == PRO_TK_E_NOT_FOUND) continue;
            check(status, "ProDrawingSetDatumTagIsShown");
            if (shown != PRO_B_TRUE) continue;
            int sheet = 0, view_id = 0;
            check(ProDrawingViewSheetGet(out.drawing, view, &sheet), "ProDrawingViewSheetGet(datum)");
            check(ProDrawingViewIdGet(out.drawing, view, &view_id), "ProDrawingViewIdGet(datum)");
            auto placement = datum_attachment(*tag);
            auto target = placement.target.is_null() ? json(nullptr) : json(placement.target.dump());
            auto targets = placement.attached ? json::array({target}) : json::array();
            out.items.push_back({{"kind", "datum"}, {"id", tag->id}, {"sheet", sheet}, {"view_id", view_id},
                                 {"owner", model_name(tag->owner)}, {"references", targets.size()}, {"dangling", !placement.attached},
                                 {"content", {{"label", datum_label(*tag)}}}, {"targets", std::move(targets)}});
        }
        return PRO_TK_NO_ERROR;
    } catch (...) {
        out.error = std::current_exception();
        return PRO_TK_GENERAL_ERROR;
    }
}

void read_datum_references(AnnotationReferences& out) {
    ProView* views = nullptr;
    auto status = ProDrawingViewsCollect(out.drawing, &views);
    auto owned = own_array(views);
    if (status == PRO_TK_E_NOT_FOUND || (status == PRO_TK_NO_ERROR && !views)) return;
    check(status, "ProDrawingViewsCollect(datum)");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(views), &count), "ProArraySizeGet(datum views)");
    DatumReferences inventory{out, views, count};
    status = ProDrawingSetdatumtagVisit(out.drawing, read_datum_reference, nullptr, &inventory);
    if (out.error) std::rethrow_exception(out.error);
    if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingSetdatumtagVisit");
}

json dimension_attachment_identities(ProDrawing drawing, ProDimension* dim) {
    ProDimAttachment* attachments = nullptr;
    ProDimSense* senses = nullptr;
    auto status = ProDrawingDimAttachpointsGet(drawing, dim, &attachments, &senses);
    std::unique_ptr<ProDimAttachment, decltype(&ProDimattachmentarrayFree)> owned(attachments, ProDimattachmentarrayFree);
    auto owned_senses = own_array(senses);
    int count = 0, sense_count = 0;
    json targets = json::array();
    if (status != PRO_TK_NO_ERROR || !attachments || !senses ||
        ProArraySizeGet(reinterpret_cast<ProArray>(attachments), &count) != PRO_TK_NO_ERROR ||
        ProArraySizeGet(reinterpret_cast<ProArray>(senses), &sense_count) != PRO_TK_NO_ERROR || count != sense_count) return targets;
    for (int i = 0; i < count; ++i) {
        auto first = selection_identity(attachments[i][0]);
        auto second = selection_identity(attachments[i][1]);
        if (first.is_null() || (attachments[i][1] && second.is_null())) {
            targets.push_back(nullptr);
            continue;
        }
        // Each witness can be the intersection of two entities. Preserve that pairing.
        if (!second.is_null() && second < first) std::swap(first, second);
        int point_sense = senses[i].type == PRO_DIM_SNS_TYP_PNT ? senses[i].sense : 0;
        targets.push_back(json::array({first, second, static_cast<int>(senses[i].type), point_sense}).dump());
    }
    return targets;
}

ProError read_dimension_references(ProDimension* dim, ProError status, ProAppData data) {
    if (status != PRO_TK_NO_ERROR) return status;
    auto& out = *static_cast<AnnotationReferences*>(data);
    try {
        auto d = out.drawing;
        ProView view = nullptr;
        status = ProDrawingDimensionViewGet(d, dim, &view);
        if (status == PRO_TK_NOT_DISPLAYED) return PRO_TK_NO_ERROR;
        check(status, "ProDrawingDimensionViewGet");
        ProBoolean displayed = PRO_B_FALSE;
        check(ProDrawingDimensionIsDisplayed(d, dim, &displayed), "ProDrawingDimensionIsDisplayed");
        if (displayed != PRO_B_TRUE || !view) return PRO_TK_NO_ERROR;

        int sheet = 0, view_id = 0;
        ProName name{}, view_name{};
        check(ProDrawingViewSheetGet(d, view, &sheet), "ProDrawingViewSheetGet");
        check(ProDrawingViewIdGet(d, view, &view_id), "ProDrawingViewIdGet");
        check(ProDrawingViewNameGet(d, view, view_name), "ProDrawingViewNameGet");
        check(ProDimensionSymbolGet(dim, name), "ProDimensionSymbolGet");
        ProBoolean associative = PRO_B_FALSE;
        check(ProDrawingDimIsAssociative(d, dim, &associative), "ProDrawingDimIsAssociative");
        ProMdlType owner_type;
        check(ProMdlTypeGet(dim->owner, &owner_type), "ProMdlTypeGet(dimension owner)");
        ProBoolean can_regenerate = PRO_B_TRUE;
        json targets = json::array();
        if (associative == PRO_B_TRUE) {
            // Feature-owned dimensions are tracked by their drawing visibility. The regeneration
            // predicate applies to driven dimensions, including drawing-created dimensions stored in solids.
            ProFeature owner{};
            bool drawing_owned = dim->owner == reinterpret_cast<ProMdl>(d);
            auto feature_status = drawing_owned ? PRO_TK_E_NOT_FOUND : ProDimensionOwnerfeatureGet(dim, &owner);
            if (feature_status == PRO_TK_E_NOT_FOUND) {
                check(ProDimensionCanRegenerate(dim, d, &can_regenerate), "ProDimensionCanRegenerate");
                if (can_regenerate == PRO_B_TRUE) targets = dimension_attachment_identities(d, dim);
            } else
                check(feature_status, "ProDimensionOwnerfeatureGet");
            if (targets.empty()) targets.push_back(nullptr);
        }
        out.items.push_back({{"kind", "dimension"}, {"id", dim->id}, {"sheet", sheet}, {"view_id", view_id},
                             {"view", narrow(view_name)}, {"name", narrow(name)}, {"owner", model_name(dim->owner)},
                             {"owner_type", static_cast<int>(owner_type)}, {"dimension_type", static_cast<int>(dim->type)},
                             {"references", targets.size()}, {"dangling", can_regenerate != PRO_B_TRUE}, {"targets", std::move(targets)}});
        return PRO_TK_NO_ERROR;
    } catch (...) {
        out.error = std::current_exception();
        return PRO_TK_GENERAL_ERROR;
    }
}

void check_note_attachment(ProDrawing drawing, ProDtlattach attachment, const char* role, json& targets, bool& dangling) {
    if (!attachment) return;
    ProDtlattachType type;
    ProView view = nullptr;
    ProVector location{};
    ProSelection selection = nullptr;
    check(ProDtlattachGet(attachment, &type, &view, location, &selection), "ProDtlattachGet");
    if (type != PRO_DTLATTACHTYPE_PARAMETRIC && type != PRO_DTLATTACHTYPE_OFFSET) return;
    bool valid = selection && ProSelectionVerify(selection) == PRO_TK_NO_ERROR;
    dangling = dangling || !valid;
    auto target = valid ? selection_identity(selection) : json(nullptr);
    int view_id = 0;
    if (target.is_null() || (view && ProDrawingViewIdGet(drawing, view, &view_id) != PRO_TK_NO_ERROR)) targets.push_back(nullptr);
    else targets.push_back(json::array({role, static_cast<int>(type), view_id, target}).dump());
}

json read_surface_finish(ProDrawing drawing, ProDtlsyminst& symbol, int sheet) {
    ProDtlsyminstdata data = nullptr;
    check(ProDtlsyminstDataGet(&symbol, PRODISPMODE_NUMERIC, &data), "ProDtlsyminstDataGet");
    SymbolData owned_data(data, ProDtlsyminstdataFree);
    ProBoolean displayed = PRO_B_FALSE, invisible = PRO_B_FALSE;
    check(ProDtlsyminstdataIsDisplayed(data, &displayed), "ProDtlsyminstdataIsDisplayed");
    check(ProDtlsyminstdataIsInvisible(data, &invisible), "ProDtlsyminstdataIsInvisible");
    if (displayed != PRO_B_TRUE || invisible == PRO_B_TRUE) return nullptr;
    ProDtlvartext* strings = nullptr;
    auto status = ProDtlsyminstdataVartextsCollect(data, &strings);
    auto owned_strings = own_array(strings);
    if (status == PRO_TK_E_NOT_FOUND || (status == PRO_TK_NO_ERROR && !strings)) return nullptr;
    check(status, "ProDtlsyminstdataVartextsCollect");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(strings), &count), "ProArraySizeGet(symbol variant texts)");
    json content = json::object();
    for (int i = 0; i < count; ++i) {
        ProLine prompt{}, value{};
        check(ProDtlvartextDataGet(strings[i], prompt, value), "ProDtlvartextDataGet");
        if (std::wcscmp(prompt, L"roughness_height") == 0) content["roughness_text"] = narrow(value);
    }
    if (content.empty()) return nullptr;
    ProDtlsymdef definition{};
    check(ProDtlsyminstdataDefGet(data, &definition), "ProDtlsyminstdataDefGet");
    content["definition_id"] = definition.id;
    json targets = json::array();
    bool dangling = false;
    ProDtlattach attachment = nullptr;
    status = ProDtlsyminstdataAttachmentGet(data, &attachment);
    DetailAttachment owned_attachment(attachment, ProDtlattachFree);
    if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDtlsyminstdataAttachmentGet");
    check_note_attachment(drawing, attachment, "anchor", targets, dangling);
    ProDtlattach* leaders = nullptr;
    status = ProDtlsyminstdataLeadersCollect(data, &leaders);
    auto owned_leaders = own_array(leaders);
    if (status != PRO_TK_E_NOT_FOUND) {
        check(status, "ProDtlsyminstdataLeadersCollect");
        int count = 0;
        if (leaders) check(ProArraySizeGet(reinterpret_cast<ProArray>(leaders), &count), "ProArraySizeGet(symbol leaders)");
        for (int i = 0; i < count; ++i) check_note_attachment(drawing, leaders[i], "leader", targets, dangling);
    }
    return {{"kind", "surface_finish"}, {"id", symbol.id}, {"sheet", sheet}, {"references", targets.size()},
            {"dangling", dangling}, {"content", std::move(content)}, {"targets", std::move(targets)}};
}

void read_surface_finish_references(ProDrawing drawing, json& items) {
    int sheets = 0;
    check(ProDrawingSheetsCount(drawing, &sheets), "ProDrawingSheetsCount");
    for (int sheet = 1; sheet <= sheets; ++sheet) {
        ProDtlsyminst* symbols = nullptr;
        auto status = ProDrawingDtlsyminstsCollect(drawing, sheet, &symbols);
        auto owned = own_array(symbols);
        if (status == PRO_TK_E_NOT_FOUND || (status == PRO_TK_NO_ERROR && !symbols)) continue;
        check(status, "ProDrawingDtlsyminstsCollect");
        int count = 0;
        check(ProArraySizeGet(reinterpret_cast<ProArray>(symbols), &count), "ProArraySizeGet(symbols)");
        for (int i = 0; i < count; ++i) {
            auto row = read_surface_finish(drawing, symbols[i], sheet);
            if (!row.is_null()) items.push_back(std::move(row));
        }
    }
}

json gtol_reference(ProDrawing drawing, ProGtol& gtol, int note_id, int sheet, ProDtlnotedata note,
                    json targets, bool dangling);

void read_note_references(ProDrawing d, json& items) {
    int sheets = 0;
    check(ProDrawingSheetsCount(d, &sheets), "ProDrawingSheetsCount");
    for (int sheet = 1; sheet <= sheets; ++sheet) {
        ProDtlnote* notes = nullptr;
        auto status = ProDrawingDtlnotesCollect(d, nullptr, sheet, &notes);
        auto owned_notes = own_array(notes);
        if (status == PRO_TK_E_NOT_FOUND) continue;
        check(status, "ProDrawingDtlnotesCollect");
        int count = 0;
        check(ProArraySizeGet(reinterpret_cast<ProArray>(notes), &count), "ProArraySizeGet(notes)");
        for (int i = 0; i < count; ++i) {
            ProDtlnotedata note = nullptr;
            check(ProDtlnoteDataGet(&notes[i], nullptr, PRODISPMODE_SYMBOLIC, &note), "ProDtlnoteDataGet");
            NoteData owned_note(note, ProDtlnotedataFree);
            ProBoolean displayed = PRO_B_FALSE;
            check(ProDtlnotedataIsDisplayed(note, &displayed), "ProDtlnotedataIsDisplayed");
            if (displayed != PRO_B_TRUE) continue;
            ProDtlattach attachment = nullptr;
            check(ProDtlnotedataAttachmentGet(note, &attachment), "ProDtlnotedataAttachmentGet");
            DetailAttachment owned_attachment(attachment, ProDtlattachFree);
            json targets = json::array();
            bool dangling = false;
            check_note_attachment(d, attachment, "anchor", targets, dangling);

            ProDtlattach* leaders = nullptr;
            status = ProDtlnotedataLeadersCollect(note, &leaders);
            auto owned_leaders = own_array(leaders);
            if (status != PRO_TK_E_NOT_FOUND) {
                check(status, "ProDtlnotedataLeadersCollect");
                int leader_count = 0;
                check(ProArraySizeGet(reinterpret_cast<ProArray>(leaders), &leader_count), "ProArraySizeGet(leaders)");
                for (int leader = 0; leader < leader_count; ++leader)
                    check_note_attachment(d, leaders[leader], "leader", targets, dangling);
            }
            ProGtol gtol{};
            auto gtol_status = ProDtlnoteGtolGet(&notes[i], &gtol);
            if (gtol_status == PRO_TK_NO_ERROR) {
                items.push_back(gtol_reference(d, gtol, notes[i].id, sheet, note, std::move(targets), dangling));
            } else {
                if (gtol_status != PRO_TK_E_NOT_FOUND) check(gtol_status, "ProDtlnoteGtolGet");
                if (targets.empty()) continue;
                items.push_back({{"kind", "note"}, {"id", notes[i].id}, {"sheet", sheet},
                                 {"references", targets.size()}, {"dangling", dangling}, {"targets", std::move(targets)}});
            }
        }
    }
}

json circular_leaders(ProDrawing drawing, ProDtlnotedata note, bool report_center = false) {
    json rims = json::array();
    ProDtlattach* leaders = nullptr;
    auto status = ProDtlnotedataLeadersCollect(note, &leaders);
    auto owned_leaders = own_array(leaders);
    if (status == PRO_TK_E_NOT_FOUND) return rims;
    check(status, "ProDtlnotedataLeadersCollect");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(leaders), &count), "ProArraySizeGet(leaders)");
    for (int i = 0; i < count; ++i) {
        ProDtlattachType type;
        ProView view = nullptr;
        ProVector location{};
        ProSelection selection = nullptr;
        if (ProDtlattachGet(leaders[i], &type, &view, location, &selection) != PRO_TK_NO_ERROR ||
            type != PRO_DTLATTACHTYPE_PARAMETRIC || !selection || ProSelectionVerify(selection) != PRO_TK_NO_ERROR)
            continue;
        ProModelitem item;
        ProEdge edge;
        ProEnttype curve_type;
        if (ProSelectionModelitemGet(selection, &item) != PRO_TK_NO_ERROR || item.type != PRO_EDGE ||
            ProGeomitemToEdge(&item, &edge) != PRO_TK_NO_ERROR || ProEdgeTypeGet(edge, &curve_type) != PRO_TK_NO_ERROR ||
            (curve_type != PRO_ENT_ARC && curve_type != PRO_ENT_CIRCLE))
            continue;
        ProGeomitemdata* geometry = nullptr;
        if (ProGeomitemdataGet(&item, &geometry) != PRO_TK_NO_ERROR || !geometry) continue;
        double radius = geometry->data.p_curve_data->arc.radius;
        ProPoint3d center{};
        auto center_status = report_center
            ? ProArcdataGet(geometry->data.p_curve_data, nullptr, nullptr, center, nullptr, nullptr, nullptr)
            : PRO_TK_NOT_EXIST;
        ProGeomitemdataFree(&geometry);
        double scale = model_mm_factor(item.owner);
        double mm = 2 * radius / scale;
        if (!std::isfinite(mm) || mm <= 0) continue;
        json rim{{"diameter_mm", mm}};
        ProVector point;
        if (ProEdgeXyzdataEval(edge, 0.5, point, nullptr, nullptr, nullptr) == PRO_TK_NO_ERROR)
            rim["axial_mm"] = point[1] / scale;
        ProView selected_view = nullptr;
        if (ProSelectionViewGet(selection, &selected_view) == PRO_TK_NO_ERROR && selected_view) view = selected_view;
        ProName name{};
        if (view && ProDrawingViewNameGet(drawing, view, name) == PRO_TK_NO_ERROR) rim["view"] = narrow(name);
        ProSolid solid = nullptr;
        if (report_center && center_status == PRO_TK_NO_ERROR && view &&
            ProDrawingViewSolidGet(drawing, view, &solid) == PRO_TK_NO_ERROR &&
            item.owner == reinterpret_cast<ProMdl>(solid))
            rim["center_mm"] = {center[0] / scale, -center[2] / scale};
        rims.push_back(std::move(rim));
    }
    return rims;
}

json balloon_leaders(ProDrawing drawing, ProDtlnotedata note) {
    json result = json::array();
    ProDtlattach* leaders = nullptr;
    auto status = ProDtlnotedataLeadersCollect(note, &leaders);
    auto owned_leaders = own_array(leaders);
    if (status == PRO_TK_E_NOT_FOUND || (status == PRO_TK_NO_ERROR && !leaders)) return result;
    check(status, "ProDtlnotedataLeadersCollect(BOM balloon)");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(leaders), &count), "ProArraySizeGet(BOM leaders)");
    for (int i = 0; i < count; ++i) {
        ProDtlattachType type;
        ProView view = nullptr;
        ProVector location{};
        ProSelection selection = nullptr;
        ProAsmcomppath path{};
        json row = json::object();
        if (ProDtlattachGet(leaders[i], &type, &view, location, &selection) == PRO_TK_NO_ERROR &&
            type == PRO_DTLATTACHTYPE_PARAMETRIC && selection && ProSelectionVerify(selection) == PRO_TK_NO_ERROR &&
            ProSelectionAsmcomppathGet(selection, &path) == PRO_TK_NO_ERROR && path.owner && path.table_num > 0) {
            ProFeature component;
            check(ProFeatureInit(path.owner, path.comp_id_table[0], &component), "ProFeatureInit(BOM leader)");
            ProMdl model = nullptr;
            check(ProAsmcompMdlGet(&component, &model), "ProAsmcompMdlGet(BOM leader)");
            row = {{"instance", component_instance(&component)}, {"model", model_name(model)},
                   {"assembly", model_name(reinterpret_cast<ProMdl>(path.owner))}};
            ProName view_name{};
            if (ProSelectionViewGet(selection, &view) == PRO_TK_NO_ERROR && view &&
                ProDrawingViewNameGet(drawing, view, view_name) == PRO_TK_NO_ERROR)
                row["view"] = narrow(view_name);
        }
        result.push_back(std::move(row));
    }
    return result;
}

json native_drawing_notes(ProDrawing d, bool balloons_only = false) {
    json details = json::array();
    int sheets = 0;
    check(ProDrawingSheetsCount(d, &sheets), "ProDrawingSheetsCount");
    for (int sheet = 1; sheet <= sheets; ++sheet) {
        ProDtlnote* notes = nullptr;
        auto status = ProDrawingDtlnotesCollect(d, nullptr, sheet, &notes);
        auto owned_notes = own_array(notes);
        if (status == PRO_TK_E_NOT_FOUND) continue;
        check(status, "ProDrawingDtlnotesCollect");
        int count = 0;
        check(ProArraySizeGet(reinterpret_cast<ProArray>(notes), &count), "ProArraySizeGet(notes)");
        for (int i = 0; i < count; ++i) {
            if (balloons_only) {
                ProBoolean balloon = PRO_B_FALSE;
                check(ProDtlnoteIsBomBalloon(&notes[i], &balloon), "ProDtlnoteIsBomBalloon");
                if (balloon != PRO_B_TRUE) continue;
            }
            ProDtlnotedata nd = nullptr;
            check(ProDtlnoteDataGet(&notes[i], nullptr, PRODISPMODE_NUMERIC, &nd), "ProDtlnoteDataGet");
            NoteData owned_note(nd, ProDtlnotedataFree);
            ProBoolean displayed = PRO_B_FALSE;
            check(ProDtlnotedataIsDisplayed(nd, &displayed), "ProDtlnotedataIsDisplayed");
            if (displayed == PRO_B_TRUE) {
                if (balloons_only) {
                    details.push_back({{"item", detail_note_text(nd)}, {"leaders", balloon_leaders(d, nd)}});
                    continue;
                }
                auto rims = circular_leaders(d, nd);
                json diameters = json::array();
                for (const auto& rim : rims) diameters.push_back(rim.at("diameter_mm"));
                json row{{"id", notes[i].id}, {"text", detail_note_text(nd)},
                         {"circular_leader_diameters_mm", diameters}, {"circular_leaders", rims}};
                ProDtlnotedata symbolic = nullptr;
                check(ProDtlnoteDataGet(&notes[i], nullptr, PRODISPMODE_SYMBOLIC, &symbolic), "ProDtlnoteDataGet(symbolic)");
                NoteData owned_symbolic(symbolic, ProDtlnotedataFree);
                row["symbolic_text"] = detail_note_text(symbolic);
                details.push_back(std::move(row));
            }
        }
    }
    return details;
}

// ---------- 命令实现（参数键只在这些函数内读取） ----------

// drw.note
json cmd_drw_note(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    std::string text = arg_str(a, "text");
    Pt at = arg_pt2(a, "at");
    double height = has(a, "height") ? arg_num(a, "height") : 3.5;
    if (height <= 0) throw CmdError("BAD_ARGS", "height 必须为正");
    int screen_sheet = 0;
    if (a.value("plate_table_mark", false)) {
        check(ProDrawingCurrentSheetGet(d, &screen_sheet), "ProDrawingCurrentSheetGet(hole mark)");
        if (screen_sheet != 1) throw CmdError("BAD_ARGS", "hole table marks must be created on the first sheet");
    }

    ProSelection sel = nullptr;
    if (has(a, "shaft_rim")) {
        auto view = find_view(d, arg_str(a, "view"));
        const auto rim = arg_pt2(a, "shaft_rim");
        sel = pick_shaft_rim(d, view, rim[0], rim[1]);
    } else if (has(a, "leader_to")) {
        if (!has(a, "view")) throw CmdError("BAD_ARGS", "leader_to 需要同时给 view");
        auto view = find_view(d, arg_str(a, "view"));
        sel = pick_edge_at(d, view, arg_pt2(a, "leader_to"));
    }
    int id;
    try {
        id = create_note(d, split_lines(text), at, height, sel, screen_sheet);
    } catch (...) {
        if (sel) ProSelectionFree(&sel);
        throw;
    }
    if (sel) ProSelectionFree(&sel);
    return json{{"id", id}};
}

void replace_one_line_note(ProDtlnote& note, const std::string& replacement, bool single_run = false) {
    ProDtlnotedata data = nullptr;
    check(ProDtlnoteDataGet(&note, nullptr, PRODISPMODE_SYMBOLIC, &data), "ProDtlnoteDataGet(symbolic)");
    NoteData owned_note(data, ProDtlnotedataFree);
    ProDtlnoteline* old_lines = nullptr;
    check(ProDtlnotedataLinesCollect(data, &old_lines), "ProDtlnotedataLinesCollect");
    auto owned_lines = own_array(old_lines);
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(old_lines), &count), "ProArraySizeGet(note lines)");
    if (count != 1) throw CmdError("BAD_ARGS", "expected a one-line drawing note");
    ProDtlnotetext* old_texts = nullptr;
    check(ProDtlnotelineTextsCollect(old_lines[0], &old_texts), "ProDtlnotelineTextsCollect");
    auto owned_texts = own_array(old_texts);
    check(ProArraySizeGet(reinterpret_cast<ProArray>(old_texts), &count), "ProArraySizeGet(note texts)");
    if (count < 1 || (single_run && count != 1))
        throw CmdError("BAD_ARGS", "drawing note has an unexpected number of native text runs");
    ProTextStyle style = nullptr;
    check(ProDtlnotetextStyleGet(old_texts[0], &style), "ProDtlnotetextStyleGet");
    auto release_style = [](ProTextStyle p) { ProTextStyleFree(&p); };
    std::unique_ptr<std::remove_pointer_t<ProTextStyle>, decltype(release_style)> owned_style(style, release_style);
    ProDtlnoteline* lines = nullptr;
    check(ProArrayAlloc(1, sizeof(ProDtlnoteline), 1, reinterpret_cast<ProArray*>(&lines)), "ProArrayAlloc(note line)");
    auto lines_owner = own_array(lines);
    check(ProDtlnotelineAlloc(&lines[0]), "ProDtlnotelineAlloc");
    ProDtlnotetext text = nullptr;
    check(ProDtlnotetextAlloc(&text), "ProDtlnotetextAlloc");
    ProLine value;
    to_line(replacement, value);
    check(ProDtlnotetextStringSet(text, value), "ProDtlnotetextStringSet");
    check(ProDtlnotetextStyleSet(text, style), "ProDtlnotetextStyleSet");
    check(ProDtlnotelineTextAdd(lines[0], text), "ProDtlnotelineTextAdd");
    check(ProDtlnoteldataLinesSet(data, lines), "ProDtlnoteldataLinesSet");
    check(ProDtlnoteModify(&note, nullptr, data), "ProDtlnoteModify");
}

json cmd_drw_update_note(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    int id = a.at("id").get<int>();
    ProDtlnote note{};
    check(ProModelitemInit(reinterpret_cast<ProMdl>(d), id, PRO_DTL_NOTE, &note), "ProModelitemInit(drawing note)");
    replace_one_line_note(note, arg_str(a, "text"));
    return {{"id", id}};
}

// ---------- drw.dim ----------
// 签名依据 Creo TOOLKIT API 参考（ProDrawing.h / ProDimension.h）：
//   ProDrawingDimensionCreate(ProDrawing, ProDimAttachment* attachment_arr /*ProArray*/, ProDimSense* dsense_arr /*ProArray*/,
//                             ProDimOrient orient_hint, ProVector location, ProBoolean ref_dim, ProDimension*)
//   typedef ProSelection ProDimAttachment[2];  ProDimSense{type, sense, angle_sense, orient_hint}
//   ProDrawingOrdbaselineCreate(drawing, ProDimension* linear, ProVector location, ProDimension* base_out)
//     —— 线性尺寸转为坐标尺寸，同时生成基线（0）尺寸；location 为线性尺寸某条尺寸界线上的点
//   ProDrawingDimToOrdinate(drawing, ProDimension* linear, ProDimension* base)
//   ProDrawingDimIsOrdinate(drawing, ProDimension*, ProBoolean*, ProDimension* base_out)

// 选中边的尺寸意义：直线边 → 整条边；圆/圆弧 → 圆心（孔位坐标、孔距都量到圆心）
ProDimSense sense_for(ProSelection sel, bool center_for_arcs) {
    ProDimSense s;
    std::memset(&s, 0, sizeof(s));
    s.type = PRO_DIM_SNS_TYP_NONE;
    s.orient_hint = PRO_DIM_ORNT_NONE;
    if (!center_for_arcs) return s;
    ProModelitem mi;
    if (ProSelectionModelitemGet(sel, &mi) != PRO_TK_NO_ERROR || mi.type != PRO_EDGE) return s;
    ProEdge edge;
    ProEnttype et;
    // TODO(实机核对): ProGeomitemToEdge / ProEdgeTypeGet(ProEdge, ProEnttype*)，PRO_ENT_CIRCLE / PRO_ENT_ARC
    if (ProGeomitemToEdge(&mi, &edge) == PRO_TK_NO_ERROR && ProEdgeTypeGet(edge, &et) == PRO_TK_NO_ERROR &&
        (et == PRO_ENT_CIRCLE || et == PRO_ENT_ARC)) {
        s.type = PRO_DIM_SNS_TYP_PNT;
        s.sense = PRO_POINT_TYP_CENTER;
    }
    return s;
}

bool same_item(ProSelection a, ProSelection b) {
    ProModelitem ma, mb;
    if (ProSelectionModelitemGet(a, &ma) != PRO_TK_NO_ERROR || ProSelectionModelitemGet(b, &mb) != PRO_TK_NO_ERROR)
        return false;
    if (ma.id != mb.id || ma.type != mb.type || ma.owner != mb.owner) return false;
    ProAsmcomppath pa{}, pb{};
    if (ProSelectionAsmcomppathGet(a, &pa) != PRO_TK_NO_ERROR || ProSelectionAsmcomppathGet(b, &pb) != PRO_TK_NO_ERROR)
        return false;
    return pa.table_num == pb.table_num && (pa.table_num == 0 ||
        (pa.owner == pb.owner && std::equal(pa.comp_id_table, pa.comp_id_table + pa.table_num, pb.comp_id_table)));
}

ProDimension create_dim(ProDrawing d, ProView v, const std::vector<ProSelection>& sels, bool center_for_arcs, ProDimOrient ori,
                        const Pt& at) {
    ProPoint3d loc;
    sheet_mm_to_screen(d, v, at, loc);
    ProDimAttachment* atts = nullptr;
    ProDimSense* senses = nullptr;
    check(ProArrayAlloc(0, sizeof(ProDimAttachment), 2, (ProArray*)&atts), "ProArrayAlloc(attachments)");
    check(ProArrayAlloc(0, sizeof(ProDimSense), 2, (ProArray*)&senses), "ProArrayAlloc(senses)");
    for (ProSelection s : sels) {
        ProDimAttachment att;
        att[0] = s;
        att[1] = nullptr;
        ProDimSense sn = sense_for(s, center_for_arcs);
        ProArrayObjectAdd((ProArray*)&atts, PRO_VALUE_UNUSED, 1, &att);
        ProArrayObjectAdd((ProArray*)&senses, PRO_VALUE_UNUSED, 1, &sn);
    }
    ProDimension dim;
    // ref_dim：文档写"PRO_B_TRUE 建 PRO_DIMENSION"。TODO(实机核对): 若建出参考尺寸（带 REF/括号）则改 PRO_B_FALSE
    ProError e = ProDrawingDimensionCreate(d, atts, senses, ori, loc, PRO_B_TRUE, &dim);
    ProArrayFree((ProArray*)&atts);
    ProArrayFree((ProArray*)&senses);
    check(e, "ProDrawingDimensionCreate");
    ProBoolean displayed = PRO_B_FALSE;
    check(ProDrawingDimensionIsDisplayed(d, &dim, &displayed), "ProDrawingDimensionIsDisplayed");
    if (displayed != PRO_B_TRUE)
        check(ProAnnotationShow(reinterpret_cast<ProAnnotation*>(&dim), nullptr, v), "ProAnnotationShow(dimension)");
    return dim;
}

// 坐标尺寸基线缓存：同一图纸、同一视图、同一方向、同一基准边点 → 共用一条基线（0 尺寸）
struct OrdBase {
    std::string key;
    ProDimension base;
};
std::vector<OrdBase> g_ord_bases;

struct DrawingOrdinateQuery {
    ProDrawing drawing;
    int id;
    std::vector<ProDimension> matches;
};

ProError find_drawing_dimension(ProDimension* dim, ProError status, ProAppData data) {
    if (status != PRO_TK_NO_ERROR) return status;
    auto& query = *static_cast<DrawingOrdinateQuery*>(data);
    if (dim->id == query.id && dim->owner == reinterpret_cast<ProMdl>(query.drawing)) query.matches.push_back(*dim);
    return PRO_TK_NO_ERROR;
}

ProDimension owned_drawing_dimension(ProDrawing d, ProView view, int id) {
    DrawingOrdinateQuery query{d, id, {}};
    for (auto type : {PRO_DIMENSION, PRO_REF_DIMENSION}) {
        auto status = ProDrawingDimensionVisit(d, type, find_drawing_dimension, nullptr, &query);
        if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingDimensionVisit");
    }
    if (query.matches.size() != 1) throw CmdError("BAD_DIMENSION", "expected one drawing-owned dimension by ID");
    auto dim = query.matches.front();
    ProView owner_view = nullptr;
    check(ProDrawingDimensionViewGet(d, &dim, &owner_view), "ProDrawingDimensionViewGet");
    if (owner_view != view) throw CmdError("BAD_DIMENSION", "dimension belongs to a different drawing view");
    return dim;
}

ProDimension drawing_ordinate(ProDrawing d, ProView view, int id, ProDimension* baseline) {
    auto dim = owned_drawing_dimension(d, view, id);
    ProBoolean ordinate = PRO_B_FALSE, associative = PRO_B_FALSE;
    check(ProDrawingDimIsOrdinate(d, &dim, &ordinate, baseline), "ProDrawingDimIsOrdinate");
    check(ProDrawingDimIsAssociative(d, &dim, &associative), "ProDrawingDimIsAssociative");
    if (ordinate != PRO_B_TRUE || associative != PRO_B_TRUE || dim.id == baseline->id)
        throw CmdError("BAD_DIMENSION", "expected associative ordinate linked to the specified view and a separate baseline");
    return dim;
}

json cmd_drw_delete_ordinate(const json& a) {
    auto d = find_drawing(arg_str(a, "drawing"));
    auto view = find_view(d, arg_str(a, "view"));
    ProDimension base{};
    auto dim = drawing_ordinate(d, view, a.at("id").get<int>(), &base);
    check(ProDimensionDelete(&dim), "ProDimensionDelete");
    return json{{"id", dim.id}};
}

json cmd_drw_delete_plate_pitch(const json& a) {
    auto d = find_drawing(arg_str(a, "drawing"));
    auto view = find_view(d, arg_str(a, "view"));
    auto dim = owned_drawing_dimension(d, view, a.at("id").get<int>());
    ProName symbol{};
    ProDimensiontype type;
    ProBoolean ordinate = PRO_B_FALSE;
    ProDimension base{};
    check(ProDimensionSymbolGet(&dim, symbol), "ProDimensionSymbolGet");
    check(ProDimensionTypeGet(&dim, &type), "ProDimensionTypeGet");
    check(ProDrawingDimIsOrdinate(d, &dim, &ordinate, &base), "ProDrawingDimIsOrdinate");
    if (!plate_pitch_symbol(narrow(symbol)) || type != PRODIMTYPE_LINEAR || ordinate == PRO_B_TRUE)
        throw CmdError("BAD_DIMENSION", "expected a generated plate pitch dimension");
    check(ProDimensionDelete(&dim), "ProDimensionDelete");
    return json{{"id", dim.id}};
}

std::string ord_key(const std::string& drawing, const std::string& view, const std::string& orient, const Pt& p1) {
    char buf[96];
    std::snprintf(buf, sizeof(buf), "|%s|%.2f|%.2f", orient.c_str(), p1[0], p1[1]);
    return drawing + "|" + view + buf;
}

bool find_base(ProDrawing d, const std::string& key, ProDimension* out) {
    for (auto it = g_ord_bases.begin(); it != g_ord_bases.end(); ++it) {
        if (it->key != key) continue;
        ProBoolean is_ord = PRO_B_FALSE;
        ProDimension bb;
        // 基线可能已被删除或图纸已重开：校验仍是坐标尺寸
        if (ProDrawingDimIsOrdinate(d, &it->base, &is_ord, &bb) == PRO_TK_NO_ERROR && is_ord) {
            *out = it->base;
            return true;
        }
        g_ord_bases.erase(it);
        return false;
    }
    return false;
}

void set_dim_text(ProDimension* dim, const std::string& text) {
    std::wstring w = widen(text);
    ProWstring* lines = nullptr;
    check(ProArrayAlloc(1, sizeof(ProWstring), 1, (ProArray*)&lines), "ProArrayAlloc");
    lines[0] = (ProWstring)w.c_str();
    // TODO(实机核对): ProDimensionTextWstringsSet(ProDimension*, ProWstring* /*ProArray*/)；@D 保留实测值时文字写 "@D" 前后缀
    ProError e = ProDimensionTextWstringsSet(dim, lines);
    ProArrayFree((ProArray*)&lines);
    check(e, "ProDimensionTextWstringsSet");
}

// 极限偏差：Creo 原生"正负"公差显示（上下叠写）。失败只记数，不中断。
// TODO(实机核对): ProDimensionToltypeSet(dim, PRO_TOL_PLUS_MINUS) 与 ProDimensionToleranceSet(dim, upper, lower)
//   在 Creo 7/9/10 的签名；ProDimensionToleranceSet 的下偏差是否传绝对值（Creo 界面输入下偏差时自带负号）。
//   公差显示需 config 选项 tol_display=yes：首次调用时在会话里打开（ProConfigoptSet，ProUtil.h）。
bool set_dim_tol(ProDimension* dim, double upper, double lower) {
    static bool cfg_done = false;
    if (!cfg_done) {
        ProConfigoptSet(const_cast<wchar_t*>(L"tol_display"), const_cast<wchar_t*>(L"yes"));
        cfg_done = true;
    }
    if (ProDimensionToltypeSet(dim, PRO_TOL_PLUS_MINUS) != PRO_TK_NO_ERROR) return false;
    return ProDimensionToleranceSet(dim, upper, -lower) == PRO_TK_NO_ERROR;
}

// drw.dim
//  linear：p1/p2 两条被标注边上的点；diameter/radius：p1 为圆/圆弧边上的点
//  ordinate：p1 = 基准轮廓边上的点，p2 = 被标注要素边上的点（孔取圆周点 → 量到圆心）。
//    同一视图同一方向同一基准边的第一个坐标尺寸：先建 p1→p2 线性尺寸，再 ProDrawingOrdbaselineCreate 转为坐标尺寸并生成基线；
//    之后的：先建线性尺寸，再 ProDrawingDimToOrdinate 挂到已有基线。p2 选到与基准同一条边（值为 0）时不重复建，只确保基线存在。
json cmd_drw_dim(const json& a) {
    std::string dname = arg_str(a, "drawing");
    ProDrawing d = find_drawing(dname);
    std::string vname = arg_str(a, "view");
    ProView view = find_view(d, vname);
    std::string kind = arg_str(a, "kind");
    Pt p1 = arg_pt2(a, "p1");
    Pt at = arg_pt2(a, "at");
    std::string orient = has(a, "orient") ? arg_str(a, "orient") : "aligned";
    std::string text = has(a, "text") ? arg_str(a, "text") : "";
    std::string symbol = a.value("symbol", "");
    bool has_tol = has(a, "tol");
    double tol_up = 0, tol_lo = 0;
    if (has_tol) {
        if (!a["tol"].is_array() || a["tol"].size() != 2) throw CmdError("BAD_ARGS", "tol 须为 [上偏差, 下偏差]（mm）");
        tol_up = a["tol"][0].get<double>();
        tol_lo = a["tol"][1].get<double>();
    }
    int tol_failed = 0;

    if (kind != "linear" && kind != "diameter" && kind != "radius" && kind != "ordinate")
        throw CmdError("BAD_ARGS", "kind 须为 linear|diameter|radius|ordinate");
    if (orient != "h" && orient != "v" && orient != "aligned")
        throw CmdError("BAD_ARGS", "orient 须为 h|v|aligned");
    if (kind == "ordinate" && orient == "aligned") throw CmdError("BAD_ARGS", "ordinate 须给 orient=h|v");
    if (has(a, "base_from") && kind != "ordinate") throw CmdError("BAD_ARGS", "base_from needs an ordinate dimension");
    if (has(a, "pitch") && (kind != "linear" || !text.empty() || !plate_pitch_symbol(symbol)))
        throw CmdError("BAD_ARGS", "pitch needs a marked native linear dimension and no text override");

    ProDimOrient ori = orient == "h" ? PRO_DIM_ORNT_HORIZ : orient == "v" ? PRO_DIM_ORNT_VERT : PRO_DIM_ORNT_SLANTED;
    if (kind == "diameter" || kind == "radius") ori = PRO_DIM_ORNT_NONE;  // 由附着圆边决定

    std::vector<ProSelection> sels;
    auto free_sels = [&]() { for (auto& s : sels) if (s) ProSelectionFree(&s); sels.clear(); };
    json out;
    try {
        if (has(a, "shaft_rims")) {
            const auto& rims = a["shaft_rims"];
            if (kind != "linear" || orient != "h" || !rims.is_array() || rims.size() != 2)
                throw CmdError("BAD_ARGS", "shaft_rims needs two rings and a horizontal linear dimension");
            for (const auto& rim : rims) {
                if (!rim.is_array() || rim.size() != 2) throw CmdError("BAD_ARGS", "shaft rim needs axial position and diameter");
                sels.push_back(pick_shaft_rim(d, view, rim.at(0).get<double>(), rim.at(1).get<double>()));
            }
        } else {
            sels.push_back(pick_edge_at(d, view, p1));
            if (kind == "linear" || kind == "ordinate") sels.push_back(pick_edge_at(d, view, arg_pt2(a, "p2")));
        }

        if (kind == "ordinate") {
            std::string key = ord_key(dname, vname, orient, p1);
            ProDimension base;
            bool have_base = true;
            if (has(a, "base_from")) drawing_ordinate(d, view, a.at("base_from").get<int>(), &base);
            else have_base = find_base(d, key, &base);
            if (same_item(sels[0], sels[1])) {  // 值为 0：就是基线本身
                free_sels();
                return json{{"id", have_base ? json(base.id) : json(nullptr)}, {"baseline", true}};
            }
            ProDimension dim = create_dim(d, view, sels, true, ori, at);
            if (have_base) {
                check(ProDrawingDimToOrdinate(d, &dim, &base), "ProDrawingDimToOrdinate");
            } else {
                ProPoint3d loc;
                check(ProSelectionPoint3dGet(sels[0], loc), "ProSelectionPoint3dGet(baseline)");
                ProAsmcomppath path{};
                check(ProSelectionAsmcomppathGet(sels[0], &path), "ProSelectionAsmcomppathGet(baseline)");
                if (path.table_num > 0) {
                    ProMatrix member_to_model;
                    check(ProAsmcomppathTrfGet(&path, PRO_B_TRUE, member_to_model), "ProAsmcomppathTrfGet(baseline)");
                    check(ProPntTrfEval(loc, member_to_model, loc), "ProPntTrfEval(baseline)");
                }
                check(ProDrawingOrdbaselineCreate(d, &dim, loc, &base), "ProDrawingOrdbaselineCreate");
                g_ord_bases.push_back({key, base});
            }
            if (!text.empty()) set_dim_text(&dim, text);
            if (has_tol && !set_dim_tol(&dim, tol_up, tol_lo)) ++tol_failed;
            out = json{{"id", dim.id}, {"baseline_id", base.id}};
        } else {
            // diameter/radius：Creo 按圆边自动加 Φ/R；TODO(实机核对): 圆边上直接建出的是直径还是半径——
            //   若与 kind 不符，改用 ProDimSense.type=PRO_DIM_SNS_TYP_PNT + orient_hint 指定，或建后 ProDimensionTypeSet
            ProDimension dim = create_dim(d, view, sels, kind == "linear", ori, at);
            if (!symbol.empty()) {
                ProName label;
                to_proname(symbol, label);
                check(ProDimensionSymbolSet(&dim, label), "ProDimensionSymbolSet");
            }
            if (has(a, "pitch")) {
                const auto& pitch = a.at("pitch");
                ProLine prefix{}, suffix{};
                to_line(arg_str(pitch, "prefix"), prefix);
                to_line(arg_str(pitch, "suffix"), suffix);
                check(ProDimensionPrefixSet(&dim, prefix), "ProDimensionPrefixSet");
                check(ProDimensionSuffixSet(&dim, suffix), "ProDimensionSuffixSet");
            }
            if (!text.empty()) set_dim_text(&dim, text);
            if (has_tol && !set_dim_tol(&dim, tol_up, tol_lo)) ++tol_failed;
            out = json{{"id", dim.id}};
        }
    } catch (...) {
        free_sels();
        throw;
    }
    free_sels();
    if (has_tol) out["tol_set"] = tol_failed == 0;
    return out;
}

// drw.datum：图纸原生基准符号。Creo 根据指定边及其选点放置引线。
json cmd_drw_datum(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    ProView view = find_view(d, arg_str(a, "view"));
    Pt at = arg_pt2(a, "at");
    std::string label = arg_str(a, "label");
    auto native_label = widen(label);
    DatumAttachment planned{pick_edge_at(d, view, at)};
    auto expected = selection_identity(planned.selection);
    if (expected.is_null()) throw CmdError("DATUM_ATTACHMENT", "Cannot identify the planned datum edge");
    ProSetDatumTag tag{};
    check(ProMdlSetdatumtagCreate(reinterpret_cast<ProMdl>(d), planned.selection, nullptr, native_label.data(), &tag),
          "ProMdlSetdatumtagCreate");
    try {
        auto status = ProAnnotationShow(&tag, nullptr, view);
        if (status != PRO_TK_NO_CHANGE) check(status, "ProAnnotationShow(datum)");
        ProBoolean shown = PRO_B_FALSE;
        check(ProDrawingSetDatumTagIsShown(&tag, d, view, &shown), "ProDrawingSetDatumTagIsShown");
        if (shown != PRO_B_TRUE || datum_label(tag) != label || datum_attachment(tag).target != expected)
            throw CmdError("DATUM_READBACK", "Creo did not retain the planned datum label and edge");
        return {{"id", tag.id}, {"label", label}, {"attached", true}, {"shown", true}};
    } catch (...) {
        check(ProMdlSetdatumtagDelete(&tag), "ProMdlSetdatumtagDelete(failed datum)");
        throw;
    }
}

struct GtolPlacement {
    ProGtolAttach attachment = nullptr;
    ProSelection selection = nullptr;
    ProGtolleader leader = nullptr;
    ProGtolleader* leaders = nullptr;

    ~GtolPlacement() {
        if (attachment) ProGtolAttachFree(&attachment);
        if (leader) {
            ProGtolleaderFree(&leader);
            if (leaders) ProArrayFree(reinterpret_cast<ProArray*>(&leaders));
        } else if (leaders) {
            ProGtolleadersFree(&leaders);
        }
        if (selection) ProSelectionFree(&selection);
    }
};

struct GtolText {
    wchar_t* value = nullptr;
    std::array<wchar_t*, 3> datums{};

    ~GtolText() {
        if (value) ProWstringFree(value);
        for (auto* datum : datums) if (datum) ProWstringFree(datum);
    }
};

void read_gtol_text(ProGtol& gtol, GtolText& text) {
    check(ProGtolValueStringGet(&gtol, &text.value), "ProGtolValueStringGet");
    check(ProGtolDatumReferencesGet(&gtol, &text.datums[0], &text.datums[1], &text.datums[2]), "ProGtolDatumReferencesGet");
}

std::wstring gtol_diameter_prefix(ProMdl drawing);

json measure_gtol(ProGtolType type, const GtolText& text, double factor, const std::wstring& prefix) {
    const char* name = nullptr;
    for (const auto& entry : GTOL_TYPES) if (entry.second == type) name = entry.first;
    if (!name || !text.value || !std::isfinite(factor) || factor <= 0) return nullptr;
    std::wstring number(text.value);
    const bool diameter = number.compare(0, prefix.size(), prefix) == 0;
    if (diameter) number.erase(0, prefix.size());
    std::wistringstream input(number);
    input.imbue(std::locale::classic());
    double value = 0;
    if (!(input >> value) || !(input >> std::ws).eof()) return nullptr;
    const double value_mm = value / factor;
    if (!std::isfinite(value_mm) || value_mm <= 0) return nullptr;
    json datums = json::array();
    bool blank_seen = false;
    for (const auto* datum : text.datums) {
        if (!datum || !*datum) blank_seen = true;
        else if (blank_seen) return nullptr;
        else datums.push_back(narrow(datum));
    }
    return {{"type", name}, {"value_mm", value_mm}, {"diameter", diameter}, {"datums", datums}};
}

ProMdl gtol_reference_model(ProDrawing drawing, ProMdl owner) {
    if (owner != reinterpret_cast<ProMdl>(drawing)) return owner;
    // A free drawing-owned frame has no model selection. Only infer units for a single-model drawing.
    ProSolid* solids = nullptr;
    const auto status = ProDrawingSolidsCollect(drawing, &solids);
    auto owned_solids = own_array(solids);
    if (status == PRO_TK_E_NOT_FOUND) return nullptr;
    check(status, "ProDrawingSolidsCollect(gtol)");
    if (!solids) return nullptr;
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(solids), &count), "ProArraySizeGet(gtol models)");
    return count == 1 ? reinterpret_cast<ProMdl>(solids[0]) : nullptr;
}

json gtol_reference(ProDrawing drawing, ProGtol& gtol, int note_id, int sheet, ProDtlnotedata note,
                    json targets, bool dangling) {
    ProGtolType type;
    check(ProGtolTypeGet(&gtol, &type), "ProGtolTypeGet");
    GtolText text;
    read_gtol_text(gtol, text);
    json datums = json::array();
    for (const auto* datum : text.datums) datums.push_back(datum ? narrow(datum) : "");
    GtolPlacement placement;
    check(ProGtolAttachGet(&gtol, &placement.attachment), "ProGtolAttachGet");
    ProGtolAttachType attachment;
    check(ProGtolAttachTypeGet(placement.attachment, &attachment), "ProGtolAttachTypeGet");
    if (attachment == PRO_GTOL_ATTACH_LEADERS) {
        targets = json::array();
        int missing = 0;
        check(ProGtolAttachSuppressedLeadersGet(placement.attachment, &missing), "ProGtolAttachSuppressedLeadersGet");
        Pro3dPnt location{};
        ProAnnotationPlane plane{};
        ProGtolLeaderAttachType leader_kind;
        auto* plane_result = gtol.owner == reinterpret_cast<ProMdl>(drawing) ? nullptr : &plane;
        const auto status = ProGtolAttachLeadersGet(placement.attachment, plane_result, &leader_kind, &placement.leaders, location);
        if (status != PRO_TK_E_NOT_FOUND) check(status, "ProGtolAttachLeadersGet");
        int count = 0;
        if (placement.leaders) check(ProArraySizeGet(reinterpret_cast<ProArray>(placement.leaders), &count), "ProArraySizeGet(gtol leaders)");
        dangling = dangling || missing > 0 || count == 0;
        for (int i = 0; i < count; ++i) {
            ProLeaderType arrow;
            ProSelection selection = nullptr;
            check(ProGtolleaderGet(placement.leaders[i], &arrow, &selection), "ProGtolleaderGet");
            const bool valid = selection && ProSelectionVerify(selection) == PRO_TK_NO_ERROR;
            dangling = dangling || !valid;
            ProView view = nullptr;
            int view_id = 0;
            auto target = valid ? selection_identity(selection) : json(nullptr);
            if (!target.is_null() && ProSelectionViewGet(selection, &view) == PRO_TK_NO_ERROR && view)
                check(ProDrawingViewIdGet(drawing, view, &view_id), "ProDrawingViewIdGet(gtol leader)");
            targets.push_back(target.is_null() ? json(nullptr) : json(json::array({view_id, static_cast<int>(arrow), target}).dump()));
        }
    }
    json record{{"kind", "gtol"}, {"id", note_id}, {"sheet", sheet}, {"references", targets.size()},
                {"dangling", dangling}, {"targets", std::move(targets)},
                {"content", {{"native_id", gtol.id}, {"owner", model_name(gtol.owner)},
                         {"type", static_cast<int>(type)}, {"value", text.value ? narrow(text.value) : ""},
                         {"datums", datums}, {"attachment", static_cast<int>(attachment)}, {"text", detail_note_text(note)}}}};
    try {
        if (ProMdl model = gtol_reference_model(drawing, gtol.owner)) {
            auto tolerance = measure_gtol(type, text, model_mm_factor(model),
                                          gtol_diameter_prefix(reinterpret_cast<ProMdl>(drawing)));
            if (!tolerance.is_null()) record["tolerance"] = std::move(tolerance);
        }
    } catch (const CmdError&) {
        // Preserve the complete native record when its displayed units or symbols cannot be normalized.
    }
    return record;
}

std::wstring gtol_diameter_prefix(ProMdl drawing) {
    ProLine option{}, value{};
    to_line("symbol_font", option);
    check(ProMdlDetailOptionGet(drawing, option, value), "ProMdlDetailOptionGet(symbol_font)");
    std::wstring font(value);
    for (auto& ch : font) ch = static_cast<wchar_t>(std::towlower(ch));
    ProSymbolFont selected;
    if (font == L"legacy") selected = PRO_FONT_LEGACY;
    else if (font == L"asme") selected = PRO_FONT_ASME;
    else if (font == L"iso") selected = PRO_FONT_ISO;
    else if (font == L"stroked_asme") selected = PRO_FONT_STROKED_ASME;
    else if (font == L"stroked_iso") selected = PRO_FONT_STROKED_ISO;
    else throw CmdError("PRO_TK_BAD_CONTEXT", "未知的图纸 symbol_font: " + narrow(value));
    GtolText symbol;
    check(ProGtolSymbolStringGet(PRO_GTOL_SYMBOL_DIAMETER, selected, &symbol.value), "ProGtolSymbolStringGet(diameter)");
    if (!symbol.value || !*symbol.value) throw CmdError("PRO_TK_BAD_CONTEXT", "Creo 未返回直径公差带符号");
    return symbol.value;
}

double gtol_length_factor(ProDrawing drawing, ProView view) {
    ProSolid solid = nullptr;
    check(ProDrawingViewSolidGet(drawing, view, &solid), "ProDrawingViewSolidGet(gtol)");
    if (!solid) throw CmdError("PRO_TK_BAD_CONTEXT", "原生公差框格视图没有参考模型");
    const double factor = model_mm_factor(reinterpret_cast<ProMdl>(solid));
    if (!std::isfinite(factor) || factor <= 0) throw CmdError("PRO_TK_BAD_CONTEXT", "无效的公差长度单位");
    return factor;
}

json read_native_gtol(ProDrawing drawing, ProGtol& gtol, double factor, const std::wstring& prefix,
                      ProSelection expected = nullptr) {
    ProGtolType type;
    check(ProGtolTypeGet(&gtol, &type), "ProGtolTypeGet");
    GtolText text;
    read_gtol_text(gtol, text);
    auto measured = measure_gtol(type, text, factor, prefix);
    if (measured.is_null()) throw CmdError("PRO_TK_BAD_CONTEXT", "未识别的原生形位公差类型、数值或基准");
    GtolPlacement placement;
    check(ProGtolAttachGet(&gtol, &placement.attachment), "ProGtolAttachGet");
    ProGtolAttachType attachment;
    check(ProGtolAttachTypeGet(placement.attachment, &attachment), "ProGtolAttachTypeGet");
    if (attachment != PRO_GTOL_ATTACH_FREE && attachment != PRO_GTOL_ATTACH_LEADERS)
        throw CmdError("PRO_TK_BAD_CONTEXT", "原生公差框格的附着类型不受支持");
    if (attachment == PRO_GTOL_ATTACH_LEADERS) {
        Pro3dPnt location{};
        ProGtolLeaderAttachType leader_kind;
        check(ProGtolAttachLeadersGet(placement.attachment, nullptr, &leader_kind, &placement.leaders, location),
              "ProGtolAttachLeadersGet");
        int count = 0;
        if (placement.leaders) check(ProArraySizeGet(reinterpret_cast<ProArray>(placement.leaders), &count), "ProArraySizeGet(gtol leaders)");
        if (count != 1) throw CmdError("PRO_TK_BAD_CONTEXT", "原生公差框格缺少唯一关联引线");
        ProSelection target = nullptr;
        ProLeaderType arrow;
        check(ProGtolleaderGet(placement.leaders[0], &arrow, &target), "ProGtolleaderGet");
        ProModelitem item{};
        if (!target || ProSelectionModelitemGet(target, &item) != PRO_TK_NO_ERROR || item.type != PRO_EDGE
                || (expected && !same_item(expected, target)))
            throw CmdError("PRO_TK_BAD_CONTEXT", "原生公差引线未附着到预期的模型边");
    }
    ProBoolean shown = PRO_B_FALSE;
    check(ProAnnotationIsShown(reinterpret_cast<ProAnnotation*>(&gtol), drawing, &shown), "ProAnnotationIsShown(gtol)");
    measured.update({{"id", gtol.id}, {"attached", attachment == PRO_GTOL_ATTACH_LEADERS}, {"shown", shown == PRO_B_TRUE}});
    return measured;
}

// drw.gtol：创建并复核可编辑的形位公差框格。
json cmd_drw_gtol(const json& a) {
    ProDrawing drawing = find_drawing(arg_str(a, "drawing"));
    auto owner = reinterpret_cast<ProMdl>(drawing);
    ProView view = find_view(drawing, arg_str(a, "view"));
    const auto type_name = arg_str(a, "type");
    ProGtolType type = PROGTOLTYPE_UNKNOWN;
    for (const auto& entry : GTOL_TYPES) if (type_name == entry.first) type = entry.second;
    if (type == PROGTOLTYPE_UNKNOWN) throw CmdError("BAD_ARGS", "未知形位公差类型: " + type_name);
    const double value = arg_num(a, "value");
    if (!std::isfinite(value) || value <= 0) throw CmdError("BAD_ARGS", "公差值须为有限正数");
    const bool diameter = has(a, "diameter") && a.at("diameter").get<bool>();
    const json datums = has(a, "datums") ? a.at("datums") : json::array();
    if (!datums.is_array() || datums.size() > 3) throw CmdError("BAD_ARGS", "datums 须为至多三项的基准列表");
    std::array<std::wstring, 3> labels{};
    std::set<char> used;
    for (size_t i = 0; i < datums.size(); ++i) {
        const auto label = datums.at(i).get<std::string>();
        if (label.size() != 1 || label[0] < 'A' || label[0] > 'Z' || label[0] == 'I' || label[0] == 'O'
                || !used.insert(label[0]).second)
            throw CmdError("BAD_ARGS", "无效或重复的基准字母: " + label);
        labels[i] = widen(label);
    }

    const double factor = gtol_length_factor(drawing, view);
    const auto prefix = gtol_diameter_prefix(owner);
    const double native_value = value * factor;
    if (!std::isfinite(native_value) || native_value <= 0)
        throw CmdError("BAD_ARGS", "公差值超出原生单位范围");
    const int decimals = std::max(0, 13 - static_cast<int>(std::floor(std::log10(native_value))));
    std::wostringstream number;
    number.imbue(std::locale::classic());
    number << std::fixed << std::setprecision(decimals) << native_value;
    auto numeric_text = number.str();
    if (decimals > 0) {
        numeric_text.erase(numeric_text.find_last_not_of(L'0') + 1);
        if (numeric_text.back() == L'.') numeric_text.pop_back();
    }
    std::wstring text = (diameter ? prefix : std::wstring{}) + numeric_text;
    Pro3dPnt location{};
    sheet_mm_to_screen(drawing, view, arg_pt2(a, "pos"), location);
    GtolPlacement placement;
    check(ProGtolAttachAlloc(owner, &placement.attachment), "ProGtolAttachAlloc");
    if (has(a, "at")) {
        placement.selection = pick_edge_at(drawing, view, arg_pt2(a, "at"));
        check(ProGtolleaderAlloc(PROLEADERTYPE_ARROWHEAD, placement.selection, &placement.leader), "ProGtolleaderAlloc");
        check(ProArrayAlloc(1, sizeof(ProGtolleader), 1, reinterpret_cast<ProArray*>(&placement.leaders)), "ProArrayAlloc(gtol leader)");
        placement.leaders[0] = placement.leader;
        check(ProGtolAttachLeadersSet(placement.attachment, nullptr, PRO_GTOL_LEADER, placement.leaders, location),
              "ProGtolAttachLeadersSet");
    } else {
        check(ProGtolAttachFreeSet(placement.attachment, nullptr, location), "ProGtolAttachFreeSet");
    }

    ProGtol gtol{};
    check(ProMdlGtolCreate(owner, type, placement.attachment, text.data(), &gtol), "ProMdlGtolCreate");
    try {
        if (!datums.empty()) {
            auto label_at = [&](size_t i) { return labels[i].empty() ? nullptr : labels[i].data(); };
            check(ProGtolDatumReferencesSet(&gtol, label_at(0), label_at(1), label_at(2)), "ProGtolDatumReferencesSet");
        }
        const ProError show = ProAnnotationShow(reinterpret_cast<ProAnnotation*>(&gtol), nullptr, view);
        if (show != PRO_TK_NO_CHANGE) check(show, "ProAnnotationShow(gtol)");
        json measured = read_native_gtol(drawing, gtol, factor, prefix, placement.selection);
        if (measured.at("type") != type_name || measured.at("datums") != datums || measured.at("diameter") != diameter
                || measured.at("attached") != (placement.selection != nullptr) || measured.at("shown") != true
                || std::abs(measured.at("value_mm").get<double>() - value) > std::max(1e-9, value * 1e-9))
            throw CmdError("PRO_TK_BAD_CONTEXT", "原生公差框格回读与出图计划不一致");
        return measured;
    } catch (...) {
        check(ProGtolDelete(&gtol), "ProGtolDelete(failed frame)");
        throw;
    }
}

json cmd_drw_gtol_readback(const json& a) {
    ProDrawing drawing = find_drawing(arg_str(a, "drawing"));
    auto owner = reinterpret_cast<ProMdl>(drawing);
    ProView view = find_view(drawing, arg_str(a, "view"));
    const auto& id = a.at("id");
    if (!id.is_number_integer() || id.get<double>() < 0 || id.get<double>() > std::numeric_limits<int>::max())
        throw CmdError("BAD_ARGS", "id 须为有效的非负原生公差编号");
    ProGtol gtol{};
    check(ProModelitemInit(owner, id.get<int>(), PRO_GTOL, &gtol), "ProModelitemInit(gtol)");
    return read_native_gtol(drawing, gtol, gtol_length_factor(drawing, view), gtol_diameter_prefix(owner));
}

// drw.surface_finish：表面粗糙度（Ra，去除材料/不去除）
json cmd_drw_surface_finish(const json& a) {
    auto drawing = find_drawing(arg_str(a, "drawing"));
    auto owner = reinterpret_cast<ProMdl>(drawing);
    auto view = find_view(drawing, arg_str(a, "view"));
    const auto pos = arg_pt2(a, "pos");
    const double ra = arg_num(a, "ra");
    if (!std::isfinite(ra) || ra <= 0) throw CmdError("BAD_ARGS", "Ra must be finite and positive");
    const auto removal = has(a, "removal") ? arg_str(a, "removal") : "required";
    if (removal != "required" && removal != "prohibited")
        throw CmdError("BAD_ARGS", "removal 须为 required|prohibited");

    auto definition = surface_finish_definition(drawing, removal == "required" ? "machined" : "unmachined");
    std::ostringstream number;
    number.imbue(std::locale::classic());
    number << std::setprecision(15) << ra;
    ProLine prompt = L"roughness_height", value{};
    to_line(number.str(), value);
    ProDtlvartext variant = nullptr;
    check(ProDtlvartextAlloc(prompt, value, &variant), "ProDtlvartextAlloc");
    SymbolVariantText owned_variant(variant, ProDtlvartextFree);

    const bool attached = has(a, "at");
    const auto at = attached ? arg_pt2(a, "at") : pos;
    DatumAttachment endpoint{attached ? pick_edge_at(drawing, view, at) : nullptr};
    const auto identity = attached ? selection_identity(endpoint.selection) : json(nullptr);
    if (attached && identity.is_null()) throw CmdError("SURFACE_FINISH_ATTACHMENT", "Cannot identify the planned surface finish edge");
    ProDtlsyminstdata data = nullptr;
    check(ProDtlsyminstdataAlloc(owner, &data), "ProDtlsyminstdataAlloc");
    SymbolData owned_data(data, ProDtlsyminstdataFree);
    check(ProDtlsyminstdataDefSet(data, &definition), "ProDtlsyminstdataDefSet");
    auto type = PROSYMDEFATTACHTYPE_FREE;
    if (attached) type = at[0] < pos[0] ? PROSYMDEFATTACHTYPE_LEFT_LEADER : PROSYMDEFATTACHTYPE_RIGHT_LEADER;
    check(ProDtlsyminstdataAttachtypeSet(data, type), "ProDtlsyminstdataAttachtypeSet");
    int sheet = 0;
    check(ProDrawingViewSheetGet(drawing, view, &sheet), "ProDrawingViewSheetGet(surface finish)");
    DetailAttachment origin(make_free_attach(drawing, pos, sheet), ProDtlattachFree);
    check(ProDtlsyminstdataAttachmentSet(data, origin.get()), "ProDtlsyminstdataAttachmentSet");
    DetailAttachment leader(attached ? make_leader_attach(endpoint.selection) : nullptr, ProDtlattachFree);
    if (leader) check(ProDtlsyminstdataLeaderAdd(data, leader.get()), "ProDtlsyminstdataLeaderAdd");
    check(ProDtlsyminstdataVartextAdd(data, variant), "ProDtlsyminstdataVartextAdd");
    if (has(a, "angle")) {
        const double radians = arg_num(a, "angle") * std::acos(-1.0) / 180.0;
        check(ProDtlsyminstdataAngleSet(data, radians), "ProDtlsyminstdataAngleSet");
    }

    ProDtlsyminst symbol{};
    check(ProDtlsyminstCreate(owner, data, &symbol), "ProDtlsyminstCreate");
    try {
        check(ProDtlsyminstShow(&symbol), "ProDtlsyminstShow");
        auto row = read_surface_finish(drawing, symbol, sheet);
        if (row.is_null() || row["dangling"].get<bool>() || row["content"]["roughness_text"] != number.str()
                || row["references"].get<int>() != int(attached)
                || (attached && (row["targets"][0].is_null()
                    || json::parse(row["targets"][0].get<std::string>()).back() != identity)))
            throw CmdError("SURFACE_FINISH_READBACK", "Creo did not retain the planned Ra and surface finish attachment");
        return {{"id", symbol.id}, {"roughness_text", row["content"]["roughness_text"]}, {"attached", attached}, {"shown", true}};
    } catch (...) {
        check(ProDtlsyminstDelete(&symbol), "ProDtlsyminstDelete(failed surface finish)");
        throw;
    }
}

// drw.table：origin 为左下角；header_bottom 时表头在最下行（数据行倒序，第一条数据紧挨表头之上）
json cmd_drw_table(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    Pt origin = arg_pt2(a, "origin");
    double row_h = has(a, "row_height") ? arg_num(a, "row_height") : 6.0;
    bool header_bottom = has(a, "header_bottom") && a["header_bottom"].is_boolean() && a["header_bottom"].get<bool>();
    if (!has(a, "columns") || !a["columns"].is_array() || a["columns"].empty())
        throw CmdError("BAD_ARGS", "columns 必须为非空数组");
    if (!has(a, "rows") || !a["rows"].is_array()) throw CmdError("BAD_ARGS", "rows 必须为二维数组");
    if (row_h <= 0) throw CmdError("BAD_ARGS", "row_height 必须为正");

    std::vector<std::string> titles;
    std::vector<double> widths;
    for (const auto& col : a["columns"]) {
        titles.push_back(col.at("title").get<std::string>());
        widths.push_back(col.at("width").get<double>());
    }
    const int ncols = (int)titles.size();

    std::vector<std::vector<std::string>> body, grid;
    for (const auto& r : a["rows"]) {
        std::vector<std::string> row;
        for (const auto& c : r) row.push_back(c.is_string() ? c.get<std::string>() : c.dump());
        row.resize(ncols);  // 缺的补空，多的截断
        body.push_back(row);
    }
    if (header_bottom) {
        for (auto it = body.rbegin(); it != body.rend(); ++it) grid.push_back(*it);
        grid.push_back(titles);
    } else {
        grid.push_back(titles);
        for (auto& r : body) grid.push_back(r);
    }
    const int nrows = (int)grid.size();

    // Creo 表格以左上角为原点向下、向右生长；origin 是左下角，故上移 nrows*row_h
    Pt top_left{origin[0], origin[1] + nrows * row_h};
    int sheet = 0;
    check(ProDrawingCurrentSheetGet(d, &sheet), "ProDrawingCurrentSheetGet(table)");
    if (has(a, "sheet")) {
        const auto requested = a.at("sheet").get<int>();
        if (requested != sheet) check(ProDrawingCurrentSheetSet(d, requested), "ProDrawingCurrentSheetSet(table)");
        sheet = requested;
    }
    ProPoint3d p, zero, dx, dy;
    sheet_position_to_screen(d, sheet, top_left, p);
    sheet_position_to_screen(d, sheet, {0, 0}, zero);
    sheet_position_to_screen(d, sheet, {1, 0}, dx);
    sheet_position_to_screen(d, sheet, {0, 1}, dy);
    const double x_per_mm = std::hypot(dx[0] - zero[0], dx[1] - zero[1]);
    const double y_per_mm = std::hypot(dy[0] - zero[0], dy[1] - zero[1]);

    ProDwgtabledata td = nullptr;
    check(ProDwgtabledataAlloc(&td), "ProDwgtabledataAlloc");
    auto free_data = [](auto* data) { ProDwgtabledataFree(&data); };
    std::unique_ptr<std::remove_pointer_t<ProDwgtabledata>, decltype(free_data)> owned_data(td, free_data);
    check(ProDwgtabledataOriginSet(td, p), "ProDwgtabledataOriginSet");
    check(ProDwgtabledataSizetypeSet(td, PRODWGTABLESIZE_SCREEN), "ProDwgtabledataSizetypeSet");
    std::vector<double> wd;
    for (double w : widths) wd.push_back(x_per_mm * w);
    std::vector<ProHorzJust> justifications(ncols, PROHORZJUST_LEFT);
    std::vector<double> ht(nrows, y_per_mm * row_h);
    check(ProDwgtabledataColumnsSet(td, ncols, wd.data(), justifications.data()), "ProDwgtabledataColumnsSet");
    check(ProDwgtabledataRowsSet(td, nrows, ht.data()), "ProDwgtabledataRowsSet");

    ProDwgtable table;
    check(ProDrawingTableCreate(d, td, PRO_B_FALSE, &table), "ProDrawingTableCreate");

    // 逐格写文字；Creo 行列号从 1 开始
    for (int r = 0; r < nrows; ++r) {
        for (int c = 0; c < ncols; ++c) {
            if (grid[r][c].empty()) continue;
            std::vector<std::wstring> fragments;
            for (const auto& line : split_lines(grid[r][c])) fragments.push_back(widen(line));
            ProWstring* lines = nullptr;
            check(ProArrayAlloc(static_cast<int>(fragments.size()), sizeof(ProWstring), 1,
                                reinterpret_cast<ProArray*>(&lines)), "ProArrayAlloc(table lines)");
            auto owned_lines = own_array(lines);
            for (size_t i = 0; i < fragments.size(); ++i) lines[i] = fragments[i].data();
            check(ProDwgtableTextEnter(&table, c + 1, r + 1, lines), "ProDwgtableTextEnter");
        }
    }
    check(ProDwgtableDisplay(&table), "ProDwgtableDisplay");
    return json{{"id", table.id}, {"rows", nrows}, {"cols", ncols}};
}

json cmd_drw_delete_table(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    const auto id = a.at("id").get<int>();
    ProDwgtable* tables = nullptr;
    auto status = ProDrawingTablesCollect(d, &tables);
    auto owned = own_array(tables);
    if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingTablesCollect");
    if (tables) {
        int count = 0;
        check(ProArraySizeGet(reinterpret_cast<ProArray>(tables), &count), "ProArraySizeGet(tables)");
        for (int i = 0; i < count; ++i) {
            if (tables[i].id != id) continue;
            check(ProDwgtableDelete(&tables[i], 0), "ProDwgtableDelete");
            return json{{"id", id}};
        }
    }
    throw CmdError("NOT_FOUND", "drawing table id does not exist");
}

json cmd_drw_plate_hole_table(const json& a) {
    auto d = find_drawing(arg_str(a, "drawing"));
    const auto id = a.at("id").get<int>();
    ProDwgtable* tables = nullptr;
    check(ProDrawingTablesCollect(d, &tables), "ProDrawingTablesCollect(hole table)");
    auto owned_tables = own_array(tables);
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(tables), &count), "ProArraySizeGet(tables)");
    auto* table = std::find_if(tables, tables + count, [id](const auto& candidate) { return candidate.id == id; });
    if (table == tables + count) throw CmdError("NOT_FOUND", "managed hole table id does not exist");
    int sheet = 0, nr = 0, nc = 0;
    check(ProDwgtableSegSheetGet(table, -1, &sheet), "ProDwgtableSegSheetGet(hole table)");
    check(ProDwgtableRowsCount(table, &nr), "ProDwgtableRowsCount(hole table)");
    check(ProDwgtableColumnsCount(table, &nc), "ProDwgtableColumnsCount(hole table)");
    if (sheet != 1 || nr < 2 || nc != 4 || table_cell_text(table, 1, 1) != "孔号" ||
        table_cell_text(table, 2, 1) != "X" || table_cell_text(table, 3, 1) != "Y" ||
        table_cell_text(table, 4, 1) != "规格")
        throw CmdError("BAD_CONTEXT", "expected the registered four-column hole table on sheet one");

    ProName sheet_size{};
    ProMatrix screen_to_sheet{};
    check(ProDrawingSheetTrfGet(d, sheet, sheet_size, screen_to_sheet), "ProDrawingSheetTrfGet(hole table)");
    const auto factor = sheet_mm_factor(d, sheet);
    const auto to_mm = [&](double* point) {
        ProPoint3d position{};
        check(ProPntTrfEval(point, screen_to_sheet, position), "ProPntTrfEval(hole table)");
        return Pt{position[0] / factor, position[1] / factor};
    };
    ProDwgtableInfo info{};
    check(ProDwgtableInfoGet(table, 0, &info), "ProDwgtableInfoGet(hole table)");
    const auto corner1 = to_mm(info.outline[0]), corner2 = to_mm(info.outline[1]);
    auto notes = json::array();
    ProDtlnote* drawing_notes = nullptr;
    check(ProDrawingDtlnotesCollect(d, nullptr, sheet, &drawing_notes), "ProDrawingDtlnotesCollect(hole marks)");
    auto owned_drawing_notes = own_array(drawing_notes);
    int note_count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(drawing_notes), &note_count), "ProArraySizeGet(hole marks)");
    for (const auto& mark : a.at("notes")) {
        auto note_id = mark.at("id").get<int>();
        auto* note = std::find_if(drawing_notes, drawing_notes + note_count,
                                  [note_id](const auto& candidate) { return candidate.id == note_id; });
        if (note == drawing_notes + note_count) throw CmdError("NOT_FOUND", "hole mark is missing from sheet one");
        ProDtlnotedata data = nullptr;
        check(ProDtlnoteDataGet(note, nullptr, PRODISPMODE_SYMBOLIC, &data), "ProDtlnoteDataGet(hole mark)");
        NoteData owned_note(data, ProDtlnotedataFree);
        ProBoolean displayed = PRO_B_FALSE;
        check(ProDtlnotedataIsDisplayed(data, &displayed), "ProDtlnotedataIsDisplayed(hole mark)");
        ProDtlattach attachment = nullptr;
        check(ProDtlnotedataAttachmentGet(data, &attachment), "ProDtlnotedataAttachmentGet(hole mark)");
        DetailAttachment owned_attachment(attachment, ProDtlattachFree);
        ProDtlattachType type;
        ProView view = nullptr;
        ProSelection selection = nullptr;
        ProPoint3d location{};
        check(ProDtlattachGet(attachment, &type, &view, location, &selection), "ProDtlattachGet(hole mark)");
        auto leaders = circular_leaders(d, data, true);
        if (displayed != PRO_B_TRUE || type != PRO_DTLATTACHTYPE_FREE || view)
            throw CmdError("BAD_CONTEXT", "managed hole marks must be visible sheet notes");
        if (has(mark, "at")) {
            if (leaders.size() != 1 || !leaders[0].contains("center_mm"))
                throw CmdError("BAD_CONTEXT", "hole tag move needs a native circular leader");
            DetailAttachment moved(make_free_attach(d, arg_pt2(mark, "at"), sheet), ProDtlattachFree);
            check(ProDtlnotedataAttachmentSet(data, moved.get()), "ProDtlnotedataAttachmentSet(hole mark)");
            check(ProDtlnoteModify(note, nullptr, data), "ProDtlnoteModify(hole mark)");
        }
        notes.push_back({{"id", note_id}, {"text", detail_note_text(data)}, {"at_mm", to_mm(location)}, {"leaders", leaders}});
    }

    for (const auto& edit : a.at("cells")) {
        const auto row = edit.at("row").get<int>(), column = edit.at("column").get<int>();
        const auto next = arg_str(edit, "after");
        if (row < 2 || row > nr || (column != 2 && column != 3) ||
            table_cell_text(table, 1, row) != arg_str(edit, "tag") ||
            table_cell_text(table, column, row) != arg_str(edit, "before") ||
            next.empty() || next.find_first_not_of("0123456789.") != std::string::npos)
            throw CmdError("BAD_ARGS", "hole table coordinates must match the registered row and previous value");
        ProDtlnote cell{};
        check(ProDwgtableCellNoteGet(table, column, row, &cell), "ProDwgtableCellNoteGet(hole coordinate)");
        replace_one_line_note(cell, next, true);
    }
    auto rows = json::array(), displayed_rows = json::array(), cell_ids = json::array();
    for (int row = 1; row <= nr; ++row) {
        auto values = json::array(), displayed = json::array();
        for (int column = 1; column <= nc; ++column) {
            ProDtlnote cell{};
            check(ProDwgtableCellNoteGet(table, column, row, &cell), "ProDwgtableCellNoteGet(hole table)");
            cell_ids.push_back(cell.id);
            values.push_back(table_cell_text(table, column, row));
            displayed.push_back(table_cell_text(table, column, row, true));
        }
        rows.push_back(values);
        displayed_rows.push_back(displayed);
    }
    return {{"id", id}, {"rows", rows}, {"displayed_rows", displayed_rows}, {"cell_ids", cell_ids}, {"notes", notes},
            {"box_mm", {std::min(corner1[0], corner2[0]), std::min(corner1[1], corner2[1]),
                        std::max(corner1[0], corner2[0]), std::max(corner1[1], corner2[1])}}};
}

// ---------- drw.section ----------
// 剖截面一律用 ProXSectionOffsetCreate（ProXsec.h，Creo 7+ 取代 ProXsecOffsetCreate）：
//   ProXSectionOffsetCreate(ProSolid, ProMdlName, double trf[4][3], Pro2dLinedef* ent_arr /*ProArray*/,
//                           ProXsecOffsetSide side, int flip, ProXsecExcludeModels, ProSelection* exclude_items,
//                           ProXSectionCreateData data, ProXsecMdlname* r_xsec)
//   折线所在平面 = trf 给出的局部坐标系（x 轴、y 轴、z 轴、原点）；只有一段的折线即平面剖（full/half），多段即阶梯剖（step）。
// 视图设剖视：ProDrawingView2DSectionSet(drawing, view, ProName sec_name, ProDrawingViewSectionAreaType,
//                                       ProSelection ref_sel, ProCurvedata* curve_data, ProView arrow_display_view)
//   FULL：ref_sel = NULL；HALF：ref_sel = 分界基准面；LOCAL：ref_sel = 局部区域内模型边上的点，curve_data = 样条边界。
//
// cut_points 是 IR 坐标（Z 向上）：剖切折线画在零件顶面（z = cut_points[0].z）上，剖切面沿 IR −Z 方向穿过零件。
// 折线平面局部系：x = IR +X → Creo (1,0,0)；y = IR +Y → Creo (0,0,−1)；z = x×y = Creo (0,1,0)（= IR +Z）；
// 原点 = IR (0,0,z) → Creo (0,z,0)。于是折线二维坐标就是 IR 的 (x, y)。

// 被替代视图的观察方向（IR）：剖切后保留"远离观察者"一侧的材料。GB 第一角：主视图从 −Y 看向 +Y，左视图从 −X 看向 +X
std::array<double, 2> view_keep_dir(const std::string& view) {
    if (view == "V_FRONT") return {0, 1};
    if (view == "V_BACK") return {0, -1};
    if (view == "V_LEFT") return {1, 0};
    if (view == "V_RIGHT") return {-1, 0};
    throw CmdError("BAD_ARGS", "剖视只能替代主/后/左/右视图（视线水平），收到 " + view);
}

// trf_in 为空：折线在顶面（见上方说明）；否则用给定局部系（行 = x 轴、y 轴、z 轴、原点[mm]，Creo 坐标）
void create_offset_xsec(ProSolid solid, const std::string& name, const std::vector<std::array<double, 3>>& cp,
                        int flip, const double (*trf_in)[3] = nullptr) {
    double f = model_mm_factor((ProMdl)solid);
    double trf[4][3] = {{1, 0, 0}, {0, 0, -1}, {0, 1, 0}, {0, cp[0][2] * f, 0}};
    if (trf_in) {
        for (int i = 0; i < 3; ++i)
            for (int j = 0; j < 3; ++j) trf[i][j] = trf_in[i][j];
        for (int j = 0; j < 3; ++j) trf[3][j] = trf_in[3][j] * f;
    }
    Pro2dLinedef* ents = nullptr;
    check(ProArrayAlloc(0, sizeof(Pro2dLinedef), (int)cp.size(), (ProArray*)&ents), "ProArrayAlloc(lines)");
    for (size_t i = 0; i + 1 < cp.size(); ++i) {
        Pro2dLinedef l;
        std::memset(&l, 0, sizeof(l));
        l.type = PRO_2D_LINE;
        l.end1[0] = cp[i][0] * f;
        l.end1[1] = cp[i][1] * f;
        l.end2[0] = cp[i + 1][0] * f;
        l.end2[1] = cp[i + 1][1] * f;
        ProArrayObjectAdd((ProArray*)&ents, PRO_VALUE_UNUSED, 1, &l);
    }
    ProMdlName wname;
    std::wstring wl = widen(name);
    if (wl.size() >= sizeof(wname) / sizeof(wname[0])) {
        ProArrayFree((ProArray*)&ents);
        throw CmdError("BAD_ARGS", "剖截面名过长: " + name);
    }
    std::wcscpy(wname, wl.c_str());
    ProXsecMdlname xs = nullptr;
    // side = SIDE_2：折线在顶面，材料都在局部 z 的负侧（IR 下方）。TODO(实机核对): 若剖面为空改 SIDE_1
    ProError e = ProXSectionOffsetCreate(solid, wname, trf, ents, PRO_XSEC_OFFSET_SIDE_2, flip,
                                         PRO_XSEC_MODEL_EXCLUDE, nullptr, nullptr, &xs);
    ProArrayFree((ProArray*)&ents);
    check(e, "ProXSectionOffsetCreate");
    if (xs) ProXsecMdlnameFree(&xs);
}

// 局部剖边界：图纸 mm 闭合折线 → 过各点的闭合样条（图纸坐标）
// TODO(实机核对): curve_data 的坐标系（图纸坐标 / 视图坐标）与 ProSplinedataInit(par, pnts, tans, n, ProCurvedata*) 签名
void make_boundary_spline(ProDrawing d, const std::vector<Pt>& pts_mm, ProCurvedata* cd) {
    size_t n = pts_mm.size();
    std::vector<ProPoint3d> pnts(n + 1), tans(n + 1);
    std::vector<double> par(n + 1);
    for (size_t i = 0; i <= n; ++i) sheet_mm_to_drw(d, pts_mm[i % n], pnts[i]);
    double acc = 0;
    for (size_t i = 0; i <= n; ++i) {
        if (i > 0) {
            double dx = pnts[i][0] - pnts[i - 1][0], dy = pnts[i][1] - pnts[i - 1][1];
            acc += std::sqrt(dx * dx + dy * dy);
        }
        par[i] = acc;
        const ProPoint3d& a = pnts[(i + n - 1) % n];  // 闭合：首尾切线一致
        const ProPoint3d& b = pnts[(i + 1) % n];
        tans[i][0] = (b[0] - a[0]) / 2;
        tans[i][1] = (b[1] - a[1]) / 2;
        tans[i][2] = 0;
    }
    for (auto& v : par) v /= acc > 0 ? acc : 1;
    check(ProSplinedataInit(par.data(), pnts.data(), tans.data(), (int)(n + 1), cd), "ProSplinedataInit");
}

// drw.section：full / half / step 先建剖截面（label 为名）再把 replaces 视图设为 2D 剖视；
// local 在 replaces 视图上按 boundary（图纸 mm 闭合折线）做局部剖。
json cmd_drw_section(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    std::string parent = has(a, "parent") ? arg_str(a, "parent") : "";
    std::string label = arg_str(a, "label");
    std::string kind = arg_str(a, "kind");
    if (kind != "full" && kind != "half" && kind != "step" && kind != "local")
        throw CmdError("BAD_ARGS", "kind 须为 full|half|step|local");
    std::string replaces = has(a, "replaces") ? arg_str(a, "replaces") : "";
    if (replaces.empty())
        throw CmdError("BAD_ARGS", "replaces 须指向已存在的视图（由 CREOSON 先建好），本命令把它设为剖视");
    if (has(a, "center")) (void)arg_pt2(a, "center");  // 仅校验格式；位置由已存在的视图决定
    ProView rv = find_view(d, replaces);
    ProView pv = parent.empty() ? nullptr : find_view(d, parent);

    if (!has(a, "cut_points") || !a["cut_points"].is_array() || a["cut_points"].size() < 2)
        throw CmdError("BAD_ARGS", "cut_points 至少 2 个模型坐标点");
    std::vector<std::array<double, 3>> cp;  // 仍是 IR 坐标；create_offset_xsec 内换到 Creo
    for (const auto& pt : a["cut_points"]) {
        if (!pt.is_array() || pt.size() < 2) throw CmdError("BAD_ARGS", "cut_points 元素须为 [x,y(,z)]");
        cp.push_back({pt[0].get<double>(), pt[1].get<double>(), pt.size() > 2 ? pt[2].get<double>() : 0.0});
    }
    if (kind != "step") cp.resize(2);  // full/half/local：平面剖，取前两点

    ProSolid solid = nullptr;
    // TODO(实机核对): ProDrawingViewSolidGet(drawing, view, &solid)
    check(ProDrawingViewSolidGet(d, rv, &solid), "ProDrawingViewSolidGet");

    // 保留侧：折线方向 (dx,dy) 从 +Z 看的右侧为 (dy,−dx)；flip=FALSE 保留右侧（ProXsec.h 说明）
    auto keep = view_keep_dir(replaces);
    double dx = cp[1][0] - cp[0][0], dy = cp[1][1] - cp[0][1];
    int flip = (dy * keep[0] - dx * keep[1]) > 0 ? 0 : 1;
    create_offset_xsec(solid, label, cp, flip);

    ProName sname;
    to_proname(label, sname);
    ProDrawingViewSectionAreaType area = kind == "half" ? PRO_VIEW_SECTION_AREA_HALF
                                         : kind == "local" ? PRO_VIEW_SECTION_AREA_LOCAL
                                                           : PRO_VIEW_SECTION_AREA_FULL;
    ProSelection ref = nullptr;
    ProCurvedata curve;
    ProCurvedata* curve_p = nullptr;
    if (kind == "half") {
        // 分界面：过原点、法向沿剖切线方向的默认基准面（IR X 向 → RIGHT，IR Y 向 → FRONT）
        // TODO(实机核对): 保留哪一半由 ProDrawingViewHalfVisibleAreaSet 的 keep_side 决定；此处用默认侧
        std::string pln = std::fabs(dx) >= std::fabs(dy) ? "RIGHT" : "FRONT";
        ProModelitem surf;
        if (!find_datum_plane(solid, pln, &surf)) throw CmdError("PRO_TK_E_NOT_FOUND", "半剖分界面 " + pln + " 不存在");
        check(ProSelectionAlloc(nullptr, &surf, &ref), "ProSelectionAlloc(half plane)");
    } else if (kind == "local") {
        if (!has(a, "boundary") || !a["boundary"].is_array() || a["boundary"].size() < 3)
            throw CmdError("BAD_ARGS", "local 需要 boundary：图纸 mm 闭合折线（≥3 点）");
        std::vector<Pt> bd;
        Pt c{0, 0};
        double xmin = 1e30, xmax = -1e30;
        for (const auto& q : a["boundary"]) {
            if (!q.is_array() || q.size() < 2) throw CmdError("BAD_ARGS", "boundary 元素须为 [x,y]");
            bd.push_back({q[0].get<double>(), q[1].get<double>()});
            c[0] += bd.back()[0];
            c[1] += bd.back()[1];
            xmin = std::min(xmin, bd.back()[0]);
            xmax = std::max(xmax, bd.back()[0]);
        }
        c[0] /= bd.size();
        c[1] /= bd.size();
        // ref_sel：区域中心附近的模型边（局部剖以它所在的位置为"剖开处"）
        ref = pick_edge_at(d, rv, c, std::max(1.5, (xmax - xmin) / 2));
        make_boundary_spline(d, bd, &curve);
        curve_p = &curve;
    }
    ProError e = ProDrawingView2DSectionSet(d, rv, sname, area, ref, curve_p, kind == "local" ? nullptr : pv);
    if (ref) ProSelectionFree(&ref);
    check(e, "ProDrawingView2DSectionSet");
    return json{{"xsec", label}, {"view", replaces}, {"kind", kind}};
}

// drw.removed_section：移出断面（轴类）。剖切面垂直于 IR Z 轴（轴线），位于 z；view 为 CREOSON 已建好的、
// 沿轴线观察的一般视图（如 V_SEC_A）。剖截面同样用 ProXSectionOffsetCreate：
//   局部系 x = IR +X → Creo (1,0,0)；z（扫掠方向）= IR +Y → Creo (0,0,−1)；y = z×x = Creo (0,−1,0)（= IR −Z）；
//   原点 = IR (0, 1000, 0) → Creo (0,0,−1000)，使零件全部落在局部 z 负侧（与 create_offset_xsec 的 SIDE_2 假设一致）。
//   折线 = 局部 y = −z 处沿 x 的一段直线 → 扫掠后即平面 IR z = const。
// 视图：ProDrawingView2DSectionSet(FULL，箭头画在 parent) → ProDrawingView2DSectionAreaSet（只显示切面，GB 断面图）。
json cmd_drw_removed_section(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    std::string view = arg_str(a, "view"), label = arg_str(a, "label");
    std::string parent = has(a, "parent") ? arg_str(a, "parent") : "";
    double z = arg_num(a, "z");
    double half = has(a, "half_span") ? arg_num(a, "half_span") : 500.0;
    ProView rv = find_view(d, view);
    ProView pv = parent.empty() ? nullptr : find_view(d, parent);
    ProSolid solid = nullptr;
    check(ProDrawingViewSolidGet(d, rv, &solid), "ProDrawingViewSolidGet");
    const double trf[4][3] = {{1, 0, 0}, {0, -1, 0}, {0, 0, -1}, {0, 0, -1000}};
    std::vector<std::array<double, 3>> cp = {{-half, -z, 0}, {half, -z, 0}};  // 局部 (x, y)
    // 保留侧：线向 +x，从局部 +z 看右侧 = 局部 −y = IR +Z。视图从 IR +Z 往下看（TOP），保留 IR z < z0 的一侧 → flip
    // TODO(实机核对): 断面图只显示切面，保留侧仅影响剖面线方向；若剖面为空改 flip 或 SIDE_1
    create_offset_xsec(solid, label, cp, 1, trf);
    ProName sname;
    to_proname(label, sname);
    check(ProDrawingView2DSectionSet(d, rv, sname, PRO_VIEW_SECTION_AREA_FULL, nullptr, nullptr, pv),
          "ProDrawingView2DSectionSet");
    // TODO(实机核对): ProDrawingView2DSectionAreaSet(ProDrawing, ProView)；已是 Area 时返回错误码，可忽略
    ProError e = ProDrawingView2DSectionAreaSet(d, rv);
    return json{{"xsec", label}, {"view", view}, {"section_only", e == PRO_TK_NO_ERROR}};
}

// drw.detail_view：局部放大图（GB/T 4458.1）。父视图中 circle（图纸 mm：圆心 + 半径）内的区域按 scale 放大，
// 放到 center（图纸 mm）；view 为别名（后续 drw.dim 用它找视图）。参考点 = 圆内最近的模型边。
// TODO(实机核对): ProDrawingViewDetailCreate(drawing, parent, ref_sel, ProCurvedata* boundary, ProPoint3d location,
//   ProView*) 签名与 boundary 的坐标系（图纸 / 父视图）；ProDrawingViewScaleSet 对局部放大图是否生效
json cmd_drw_detail_view(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    ProView pv = find_view(d, arg_str(a, "parent"));
    std::string alias = arg_str(a, "view");
    if (!has(a, "circle") || !a["circle"].is_array() || a["circle"].size() < 3)
        throw CmdError("BAD_ARGS", "circle 须为 [cx, cy, r]（图纸 mm）");
    Pt c{a["circle"][0].get<double>(), a["circle"][1].get<double>()};
    double r = a["circle"][2].get<double>();
    Pt at = arg_pt2(a, "center");
    double scale = arg_num(a, "scale");
    std::vector<Pt> ring;
    const double pi = 3.14159265358979323846;
    for (int k = 0; k < 24; ++k) ring.push_back({c[0] + r * std::cos(2 * pi * k / 24), c[1] + r * std::sin(2 * pi * k / 24)});
    ProSelection ref = pick_edge_at(d, pv, c, r);
    ProCurvedata curve;
    make_boundary_spline(d, ring, &curve);
    ProPoint3d loc;
    sheet_mm_to_drw(d, at, loc);
    ProView dv = nullptr;
    ProError e = ProDrawingViewDetailCreate(d, pv, ref, &curve, loc, &dv);
    ProSelectionFree(&ref);
    check(e, "ProDrawingViewDetailCreate");
    ProError es = ProDrawingViewScaleSet(d, dv, scale);
    register_view_alias(alias, dv);
    return json{{"view", alias}, {"scale_set", es == PRO_TK_NO_ERROR}};
}

// drw.line：图纸草绘直线（图纸 mm），指定线型与线宽（局部热处理粗点画线等）；view 可空（仅用于关联视图）。
// TODO(实机核对): ProDtlentitydataAlloc / ProDtlentitydataCurveSet / ProDtlentitydataFontSet / ProDtlentitydataWidthSet
//   / ProDtlentitydataViewSet / ProDtlentityCreate 签名；线型名 CTRLFONT（点画线）是否存在于图纸
json cmd_drw_line(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    if (!has(a, "points") || !a["points"].is_array() || a["points"].size() != 2)
        throw CmdError("BAD_ARGS", "points 须为两个图纸点 [[x,y],[x,y]]");
    Pt p1{a["points"][0][0].get<double>(), a["points"][0][1].get<double>()};
    Pt p2{a["points"][1][0].get<double>(), a["points"][1][1].get<double>()};
    std::string font = has(a, "font") ? arg_str(a, "font") : "SOLIDFONT";
    double width = has(a, "width") ? arg_num(a, "width") : 0.0;
    ProCurvedata curve;
    ProPoint3d e1, e2;
    sheet_mm_to_drw(d, p1, e1);
    sheet_mm_to_drw(d, p2, e2);
    check(ProLinedataInit(e1, e2, &curve), "ProLinedataInit");
    ProDtlentitydata data;
    check(ProDtlentitydataAlloc(d, &data), "ProDtlentitydataAlloc");
    check(ProDtlentitydataCurveSet(data, &curve), "ProDtlentitydataCurveSet");
    ProName fname;
    to_proname(font, fname);
    bool font_ok = ProDtlentitydataFontSet(data, fname) == PRO_TK_NO_ERROR;
    bool width_ok = width <= 0 || ProDtlentitydataWidthSet(data, width) == PRO_TK_NO_ERROR;
    if (has(a, "view") && !arg_str(a, "view").empty())
        ProDtlentitydataViewSet(data, find_view(d, arg_str(a, "view")));
    ProDtlentity ent;
    ProError e = ProDtlentityCreate(d, nullptr, data, &ent);
    ProDtlentitydataFree(data);
    check(e, "ProDtlentityCreate");
    return json{{"font_set", font_ok}, {"width_set", width_ok}};
}

// drw.balloon：未配置重复区域模板时，创建附着到指定实例的序号注释。
json cmd_drw_balloon(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    ProView view = find_view(d, arg_str(a, "view"));
    Pt at = arg_pt2(a, "at");
    Pt pos = arg_pt2(a, "pos");
    std::string item = arg_str(a, "item");
    if (!has(a, "component") || !a["component"].is_array() || a["component"].size() != 1 || !a["component"][0].is_string())
        throw CmdError("BAD_ARGS", "component 须包含一个顶层实例名");
    ProSolid assembly = nullptr;
    check(ProDrawingViewSolidGet(d, view, &assembly), "ProDrawingViewSolidGet(balloon)");
    const auto component = find_component_instance(assembly, a["component"][0].get<std::string>());
    ProSelection sel = pick_edge_at(d, view, at, std::numeric_limits<double>::infinity(), component.id);
    int id;
    try {
        id = create_note(d, {item}, pos, 3.5, sel);
    } catch (...) {
        ProSelectionFree(&sel);
        throw;
    }
    ProSelectionFree(&sel);
    return json{{"id", id}, {"degraded", "note_with_leader"}};
}

json cmd_drw_native_bom_create(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    ProView view = find_view(d, arg_str(a, "view"));
    const auto origin = arg_pt2(a, "origin");
    const auto relative = widen(arg_str(a, "table_directory"));
    if (relative.empty() || relative.size() >= PRO_PATH_SIZE || !has(a, "instances") || !a["instances"].is_array())
        throw CmdError("BAD_ARGS", "Invalid BOM table directory or instance list");

    ProSolid assembly = nullptr;
    check(ProDrawingViewSolidGet(d, view, &assembly), "ProDrawingViewSolidGet(BOM)");
    if (!assembly || model_type_name(reinterpret_cast<ProMdl>(assembly)) != "assembly")
        throw CmdError("BAD_CONTEXT", "A native BOM requires an assembly view");
    std::set<int> targets;
    for (const auto& instance : a["instances"]) {
        if (!instance.is_string() || !targets.insert(find_component_instance(assembly, instance.get<std::string>()).id).second)
            throw CmdError("BAD_ARGS", "BOM balloon instances must be distinct top-level instance names");
    }

    check(ProMdlDisplay(reinterpret_cast<ProMdl>(d)), "ProMdlDisplay(BOM)");
    ProPoint3d position;
    sheet_mm_to_screen(d, view, origin, position);
    ProName filename = L"cadmcp_bom";
    ProPath directory{};
    std::wmemcpy(directory, relative.c_str(), relative.size() + 1);
    ProDwgtable table{};
    check(ProDwgtableByOriginRetrieve(d, filename, directory, 0, position, assembly, nullptr, &table),
          "ProDwgtableByOriginRetrieve(BOM)");
    try {
        check(ProDrawingTablesUpdate(d), "ProDrawingTablesUpdate(BOM)");
        int rows = 0;
        check(ProDwgtableRowsCount(&table, &rows), "ProDwgtableRowsCount(BOM)");
        int region = -1;
        bool found = false;
        for (int row = 1; row <= rows; ++row) {
            ProAssembly owner = nullptr;
            ProMdl member = nullptr;
            auto status = ProDwgtableCellRefmodelGet(&table, 1, row, &owner, &member);
            if (status == PRO_TK_E_NOT_FOUND) continue;
            check(status, "ProDwgtableCellRefmodelGet(BOM)");
            if (!member || owner != reinterpret_cast<ProAssembly>(assembly))
                throw CmdError("BAD_CONTEXT", "The BOM repeat region is not associated with the assembly in the view");
            int current = -1;
            // Unlike the regular table cell calls, ProDwgtableCellRegionGet uses zero-based indices.
            check(ProDwgtableCellRegionGet(d, &table, 0, row - 1, &current), "ProDwgtableCellRegionGet(BOM)");
            current = current == -1 ? 0 : current;
            if (found && current != region) throw CmdError("BAD_CONTEXT", "The BOM template must have a single repeat region");
            region = current;
            found = true;
        }
        if (!found) throw CmdError("BAD_CONTEXT", "The BOM template has no populated repeat region");
        for (int component_id : targets) {
            int* path = nullptr;
            check(ProArrayAlloc(1, sizeof(int), 1, reinterpret_cast<ProArray*>(&path)), "ProArrayAlloc(BOM path)");
            auto owned_path = own_array(path);
            path[0] = component_id;
            check(ProBomballoonByComponentCreate(d, &table, region, view, path), "ProBomballoonByComponentCreate");
        }
        return json{{"id", table.id}};
    } catch (...) {
        ProDwgtableDelete(&table, 0);
        throw;
    }
}

json cmd_drw_native_bom_readback(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    if (!has(a, "table_id") || !a["table_id"].is_number_integer()) throw CmdError("BAD_ARGS", "table_id must be an integer");
    const int id = a["table_id"].get<int>();
    ProDwgtable* tables = nullptr;
    auto status = ProDrawingTablesCollect(d, &tables);
    auto owned_tables = own_array(tables);
    check(status, "ProDrawingTablesCollect(BOM)");
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(tables), &count), "ProArraySizeGet(BOM tables)");
    const auto it = std::find_if(tables, tables + count, [id](const auto& table) { return table.id == id; });
    if (it == tables + count) throw CmdError("PRO_TK_E_NOT_FOUND", "The managed BOM table is missing");
    int nr = 0, nc = 0;
    check(ProDwgtableRowsCount(it, &nr), "ProDwgtableRowsCount(BOM)");
    check(ProDwgtableColumnsCount(it, &nc), "ProDwgtableColumnsCount(BOM)");
    json rows = json::array();
    for (int r = 1; r <= nr; ++r) {
        json cells = json::array();
        for (int c = 1; c <= nc; ++c) cells.push_back(table_cell_text(it, c, r, true));
        ProAssembly assembly = nullptr;
        ProMdl model = nullptr;
        status = ProDwgtableCellRefmodelGet(it, 1, r, &assembly, &model);
        if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDwgtableCellRefmodelGet(BOM)");
        json row{{"cells", std::move(cells)}};
        if (model && assembly) {
            row["model"] = model_name(model);
            row["assembly"] = model_name(reinterpret_cast<ProMdl>(assembly));
        }
        rows.push_back(std::move(row));
    }
    return json{{"id", id}, {"rows", rows}, {"balloons", native_drawing_notes(d, true)}};
}

json cmd_drw_sheet_sizes(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    int sheets = 0;
    check(ProDrawingSheetsCount(d, &sheets), "ProDrawingSheetsCount");
    json sizes = json::array();
    for (int sheet = 1; sheet <= sheets; ++sheet) {
        ProPlotPaperSize paper{};
        double width = 0., height = 0.;
        check(ProDrawingSheetSizeGet(d, sheet, &paper, &width, &height), "ProDrawingSheetSizeGet");
        const double factor = sheet_mm_factor(d, sheet);
        sizes.push_back({width / factor, height / factor});
    }
    return json{{"sheet_sizes_mm", std::move(sizes)}};
}

json cmd_drw_regenerate(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    int sheets = 0, original = 0;
    check(ProDrawingSheetsCount(d, &sheets), "ProDrawingSheetsCount");
    check(ProDrawingCurrentSheetGet(d, &original), "ProDrawingCurrentSheetGet");
    if (sheets < 1 || original < 1 || original > sheets)
        throw CmdError("BAD_CONTEXT", "Drawing has no valid current sheet");
    try {
        for (int sheet = 1; sheet <= sheets; ++sheet) {
            check(ProDrawingCurrentSheetSet(d, sheet), "ProDrawingCurrentSheetSet");
            check(ProDwgSheetRegenerate(d, sheet), "ProDwgSheetRegenerate");
        }
    } catch (...) {
        ProDrawingCurrentSheetSet(d, original);
        throw;
    }
    check(ProDrawingCurrentSheetSet(d, original), "ProDrawingCurrentSheetSet(restore)");
    return json{{"sheet_count", sheets}};
}

// drw.projection：设置或读取保存在图纸中的投影法。
json cmd_drw_projection(const json& a) {
    ProDrawing drawing = find_drawing(arg_str(a, "drawing"));
    ProName option = L"projection_type";
    ProLine value{};
    if (has(a, "projection")) {
        const auto requested = arg_str(a, "projection");
        if (requested != "first_angle" && requested != "third_angle")
            throw CmdError("BAD_INPUT", "projection must be first_angle or third_angle");
        const auto native = widen(requested);
        std::copy(native.begin(), native.end(), value);
        check(ProDrawingSetupOptionSet(drawing, option, value), "ProDrawingSetupOptionSet(projection_type)");
    }
    check(ProDrawingSetupOptionGet(drawing, option, value), "ProDrawingSetupOptionGet(projection_type)");
    return json{{"projection", narrow(value)}};
}

// drw.readback：尺寸数/注释数/表格文字/视图名/符号数
json cmd_drw_readback(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    json out;

    CountCtx dims;
    auto status = ProDrawingDimensionVisit(d, PRO_DIMENSION, count_visit<ProDimension>, nullptr, &dims);
    if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingDimensionVisit");
    out["dims"] = dims.count;

    CountCtx notes;
    CountCtx syms;
    int sheets = 0;
    check(ProDrawingSheetsCount(d, &sheets), "ProDrawingSheetsCount");
    for (int sheet = 1; sheet <= sheets; ++sheet) {
        status = ProDrawingDtlnoteVisit(d, nullptr, sheet, count_visit<ProDtlitem>, nullptr, &notes);
        if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingDtlnoteVisit");
        status = ProDrawingDtlsyminstVisit(d, sheet, count_visit<ProDtlitem>, nullptr, &syms);
        if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingDtlsyminstVisit");
    }
    out["notes"] = notes.count;
    out["symbols"] = syms.count;

    std::vector<std::string> vnames;
    g_readback_drawing = d;
    // TODO(实机核对): ProDrawingViewVisit(drawing, action, filter, data)
    check(ProDrawingViewVisit(d, (ProDrawingViewVisitAction)view_name_visit, nullptr, &vnames),
          "ProDrawingViewVisit");
    out["views"] = vnames;
    if (has(a, "layout_views")) {
        if (sheets != 1) throw CmdError("BAD_CONTEXT", "plate thickness revision requires one drawing sheet");
        ProPlotPaperSize paper{};
        double width = 0., height = 0.;
        check(ProDrawingSheetSizeGet(d, 1, &paper, &width, &height), "ProDrawingSheetSizeGet(plate revision)");
        ProName sheet_size{};
        ProMatrix screen_to_sheet{};
        check(ProDrawingSheetTrfGet(d, 1, sheet_size, screen_to_sheet), "ProDrawingSheetTrfGet(plate revision)");
        const double factor = sheet_mm_factor(d, 1);
        out["sheet_size_mm"] = {width / factor, height / factor};
        json outlines = json::object();
        for (const auto& name : a.at("layout_views").get<std::vector<std::string>>()) {
            auto view = find_view(d, name);
            ProPoint3d outline[2]{}, lo{}, hi{};
            check(ProDrawingViewOutlineGet(d, view, outline), "ProDrawingViewOutlineGet");
            check(ProPntTrfEval(outline[0], screen_to_sheet, lo), "ProPntTrfEval(view outline)");
            check(ProPntTrfEval(outline[1], screen_to_sheet, hi), "ProPntTrfEval(view outline)");
            outlines[name] = {std::min(lo[0], hi[0]) / factor, std::min(lo[1], hi[1]) / factor,
                              std::max(lo[0], hi[0]) / factor, std::max(lo[1], hi[1]) / factor};
        }
        out["view_outlines_mm"] = std::move(outlines);
    }

    json tables = json::array();
    ProDwgtable* tabs = nullptr;
    status = ProDrawingTablesCollect(d, &tabs);
    auto owned_tables = own_array(tabs);
    if (status != PRO_TK_E_NOT_FOUND) check(status, "ProDrawingTablesCollect");
    if (tabs) {
        int nt = 0;
        check(ProArraySizeGet(reinterpret_cast<ProArray>(tabs), &nt), "ProArraySizeGet(tables)");
        for (int i = 0; i < nt; ++i) {
            int nr = 0, nc = 0;
            check(ProDwgtableRowsCount(&tabs[i], &nr), "ProDwgtableRowsCount");
            check(ProDwgtableColumnsCount(&tabs[i], &nc), "ProDwgtableColumnsCount");
            json rows = json::array();
            json displayed_rows = json::array();
            json note_ids = json::array();
            for (int r = 1; r <= nr; ++r) {
                json row = json::array();
                json displayed = json::array();
                for (int c = 1; c <= nc; ++c) {
                    row.push_back(table_cell_text(&tabs[i], c, r));
                    displayed.push_back(table_cell_text(&tabs[i], c, r, true));
                    ProDtlnote note{};
                    if (ProDwgtableCellNoteGet(&tabs[i], c, r, &note) == PRO_TK_NO_ERROR) note_ids.push_back(note.id);
                }
                rows.push_back(row);
                displayed_rows.push_back(displayed);
            }
            tables.push_back(json{{"id", tabs[i].id}, {"rows", rows}, {"displayed_rows", displayed_rows}, {"note_ids", note_ids}});
        }
    }
    out["tables"] = tables;
    return out;
}

json cmd_drw_shaft_view(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    ProSolid model = reinterpret_cast<ProSolid>(find_part(arg_str(a, "model")));
    const auto at = arg_pt2(a, "at");
    const auto name = arg_str(a, "view");
    double scale = arg_num(a, "scale");
    if (!std::isfinite(scale) || scale <= 0) throw CmdError("BAD_ARGS", "invalid shaft view scale");
    int sheet = 0;
    check(ProDrawingCurrentSheetGet(d, &sheet), "ProDrawingCurrentSheetGet");
    ProPoint3d position;
    sheet_position_to_screen(d, sheet, at, position);
    // Creo Y is the shaft axis. Project it to the right and look normal to FRONT.
    ProMatrix orientation{{0, -1, 0, 0}, {1, 0, 0, 0}, {0, 0, 1, 0}, {0, 0, 0, 1}};
    ProView view = nullptr;
    check(ProDrawingGeneralviewCreate(d, model, sheet, PRO_B_FALSE, position, scale, orientation, &view),
          "ProDrawingGeneralviewCreate(shaft)");
    ProName label, section;
    to_proname(name, label);
    to_proname(arg_str(a, "section"), section);
    check(ProDrawingViewNameSet(d, view, label), "ProDrawingViewNameSet(shaft)");
    check(ProDrawingView2DSectionSet(d, view, section, PRO_VIEW_SECTION_AREA_FULL, nullptr, nullptr, nullptr),
          "ProDrawingView2DSectionSet(shaft)");
    return {{"view", name}};
}

json read_shaft_section(ProDrawing d, const std::string& name) {
    ProView view = find_view(d, name);
    int sections = 0;
    check(ProDrawingView2DSectionNumberGet(d, view, &sections), "ProDrawingView2DSectionNumberGet");
    if (sections != 1) return {{"count", sections}};
    ProName label{};
    ProDrawingViewSectionAreaType area;
    ProSelection reference = nullptr;
    ProCurvedata boundary{};
    ProView arrows = nullptr;
    auto status = ProDrawingView2DSectionGet(d, view, 0, label, &area, &reference, &boundary, &arrows);
    if (reference) ProSelectionFree(&reference);
    check(status, "ProDrawingView2DSectionGet(shaft)");
    if (area == PRO_VIEW_SECTION_AREA_LOCAL) ProCurvedataMemoryFree(&boundary);
    if (area != PRO_VIEW_SECTION_AREA_FULL) return {{"name", narrow(label)}, {"count", sections}, {"full", false}};
    ProSolid part = nullptr;
    check(ProDrawingViewSolidGet(d, view, &part), "ProDrawingViewSolidGet(shaft section)");
    ProMdlName long_name{};
    to_proname(narrow(label), long_name);
    ProXsec xsec{};
    to_proname(narrow(label), xsec.xsec_name);
    xsec.solid_owner = part;
    ProXsecType type{};
    check(ProXsecTypeGet(&xsec, &type), "ProXsecTypeGet(shaft)");
    ProXsecMdlname model_section = nullptr;
    check(ProXsecMdlnameAlloc(part, long_name, &model_section), "ProXsecMdlnameAlloc");
    auto free_section = [](auto* p) { ProXsecMdlnameFree(&p); };
    std::unique_ptr<std::remove_pointer_t<ProXsecMdlname>, decltype(free_section)> owned_section(model_section, free_section);
    ProXSectionItem* items = nullptr;
    check(ProXSectionItemsCollect(model_section, view, &items), "ProXSectionItemsCollect(shaft)");
    auto free_items = [](ProXSectionItem* p) { ProXSectionItemsArrFree(&p); };
    std::unique_ptr<ProXSectionItem, decltype(free_items)> owned_items(items, free_items);
    int bodies = 0, hatched = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(items), &bodies), "ProArraySizeGet(xsec items)");
    for (int i = 0; i < bodies; ++i) {
        ProXsecNewXhatchStyle style{};
        auto hatch_status = ProXSectionItemXhatchStyleGet(items[i], view, &style);
        auto old_lines = own_array(style.old_lines);
        auto new_lines = own_array(style.new_lines);
        check(hatch_status, "ProXSectionItemXhatchStyleGet(shaft)");
        if (style.type == PRO_XHATCH) {
            int patterns = 0;
            if (style.old_lines) check(ProArraySizeGet(reinterpret_cast<ProArray>(style.old_lines), &patterns),
                                       "ProArraySizeGet(hatch patterns)");
            if (style.new_lines) check(ProArraySizeGet(reinterpret_cast<ProArray>(style.new_lines), &patterns),
                                       "ProArraySizeGet(hatch patterns)");
            if (patterns > 0) ++hatched;
        }
    }
    ProMatrix transform;
    check(ProDrawingViewTransformGet(d, view, PRO_B_TRUE, transform), "ProDrawingViewTransformGet(shaft)");
    double axis_length = std::hypot(transform[1][0], transform[1][1], transform[1][2]);
    double normal_length = std::hypot(transform[2][0], transform[2][1], transform[2][2]);
    bool horizontal = axis_length > 0 && transform[1][0] / axis_length > 1 - 1e-6;
    bool face_on = normal_length > 0 && std::abs(transform[2][2]) / normal_length > 1 - 1e-6;
    return {{"name", narrow(label)}, {"view", name}, {"count", sections}, {"full", true},
            {"planar", type.cutter == PRO_XSEC_PLANAR}, {"view_normal", face_on}, {"axis_right", horizontal},
            {"cut_bodies", bodies}, {"hatched_bodies", hatched}};
}

json cmd_drw_annotations(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    auto notes = native_drawing_notes(d);
    json texts = json::array();
    for (const auto& note : notes) texts.push_back(note.at("text"));
    const bool include_targets = a.value("include_dimension_targets", false);
    json result{{"dimensions", native_drawing_dimensions(d, include_targets)}, {"note_texts", texts}, {"note_details", notes}};
    ProName option = L"drawing_units";
    ProLine units{};
    if (ProDrawingSetupOptionGet(d, option, units) == PRO_TK_NO_ERROR)
        result["drawing_units"] = narrow(units);
    if (has(a, "section_view")) result["shaft_section"] = read_shaft_section(d, arg_str(a, "section_view"));
    return result;
}

json cmd_drw_annotation_references(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    AnnotationReferences out{d};
    visit_drawing_dimensions(d, read_dimension_references, &out, out.error);
    read_note_references(d, out.items);
    read_datum_references(out);
    read_surface_finish_references(d, out.items);
    return {{"items", std::move(out.items)}};
}

ProError axis_collect(ProAxis axis, ProError /*status*/, ProAppData data) {
    static_cast<std::vector<ProAxis>*>(data)->push_back(axis);
    return PRO_TK_NO_ERROR;
}

// drw.show_axes：在视图中显示零件的基准轴（孔、圆柱的中心线，GB 孔须画中心线）。
// TODO(实机核对): ProAnnotationShow 对 PRO_AXIS 模型项是否有效（Creo 7/9/10）；
//   不行时改用"显示模型注释"对应的 API，或在 drawing setup 打开 show_axes_for_extr_arcs。
json cmd_drw_show_axes(const json& a) {
    ProDrawing d = find_drawing(arg_str(a, "drawing"));
    std::string vname = arg_str(a, "view");
    ProView view = find_view(d, vname);
    ProSolid solid = nullptr;
    check(ProDrawingViewSolidGet(d, view, &solid), "ProDrawingViewSolidGet");
    std::vector<ProAxis> axes;
    // TODO(实机核对): ProSolidAxisVisit(solid, visit, filter, data)
    ProSolidAxisVisit(solid, (ProAxisVisitAction)axis_collect, nullptr, &axes);
    int shown = 0, failed = 0;
    for (ProAxis ax : axes) {
        int id = -1;
        if (ProAxisIdGet(ax, &id) != PRO_TK_NO_ERROR) { ++failed; continue; }
        ProModelitem mi;
        if (ProModelitemInit((ProMdl)solid, id, PRO_AXIS, &mi) != PRO_TK_NO_ERROR) { ++failed; continue; }
        if (ProAnnotationShow((ProAnnotation*)&mi, nullptr, view) == PRO_TK_NO_ERROR) ++shown; else ++failed;
    }
    return json{{"view", vname}, {"axes", (int)axes.size()}, {"shown", shown}, {"failed", failed}};
}

}  // namespace

void register_drawing_cmds() {
    register_cmd("drw.note", cmd_drw_note);
    register_cmd("drw.dim", cmd_drw_dim);
    register_cmd("drw.delete_ordinate", cmd_drw_delete_ordinate);
    register_cmd("drw.delete_plate_pitch", cmd_drw_delete_plate_pitch);
    register_cmd("drw.datum", cmd_drw_datum);
    register_cmd("drw.gtol", cmd_drw_gtol);
    register_cmd("drw.gtol_readback", cmd_drw_gtol_readback);
    register_cmd("drw.surface_finish", cmd_drw_surface_finish);
    register_cmd("drw.table", cmd_drw_table);
    register_cmd("drw.plate_hole_table", cmd_drw_plate_hole_table);
    register_cmd("drw.delete_table", cmd_drw_delete_table);
    register_cmd("drw.section", cmd_drw_section);
    register_cmd("drw.removed_section", cmd_drw_removed_section);
    register_cmd("drw.detail_view", cmd_drw_detail_view);
    register_cmd("drw.line", cmd_drw_line);
    register_cmd("drw.balloon", cmd_drw_balloon);
    register_cmd("drw.native_bom_create", cmd_drw_native_bom_create);
    register_cmd("drw.native_bom_readback", cmd_drw_native_bom_readback);
    register_cmd("drw.sheet_sizes", cmd_drw_sheet_sizes);
    register_cmd("drw.regenerate", cmd_drw_regenerate);
    register_cmd("drw.projection", cmd_drw_projection);
    register_cmd("drw.readback", cmd_drw_readback);
    register_cmd("drw.annotations", cmd_drw_annotations);
    register_cmd("drw.annotation_references", cmd_drw_annotation_references);
    register_cmd("drw.shaft_view", cmd_drw_shaft_view);
    register_cmd("drw.update_note", cmd_drw_update_note);
    register_cmd("drw.show_axes", cmd_drw_show_axes);
}

}  // namespace cadmcp
