// 装配命令（docs/CREO_TOOLKIT.md §3.4）：asm.new / asm.add_component / asm.interference。
//
// 坐标约定同 cmd_model.cpp：协议给 IR 坐标（Z 向上），Creo 坐标 = Q·p，Q: (x, y, z) → (x, z, −y)。
// 元件位姿 T（IR，列向量 p_asm = T·p_comp）→ Creo：T_creo = Q·T·Qᵀ，再转成 ProMatrix（行向量约定：
// 前三行为元件 X/Y/Z 轴在装配中的方向，第 4 行为原点）。
//
// 放置：给了 csys 时建"坐标系重合"约束（PRO_ASM_CSYS），失败或未给时按 transform 固定放置（PRO_ASM_FIX）。
// 服务端在进程内记住"装配名 / 实例 id → 元件特征 id"，供后续元件以 target 引用（单线程，无需加锁）。
// 未能在本机编译核对的 TOOLKIT 签名、枚举名标 TODO(实机核对)。
#include <array>
#include <cmath>
#include <cwchar>
#include <map>
#include <memory>
#include <string>
#include <vector>

extern "C" {
#include <ProArray.h>
#include <ProAsmcomp.h>
#include <ProAsmcomppath.h>
#include <ProCsys.h>
#include <ProFeature.h>
#include <ProFit.h>
#include <ProGeomitem.h>
#include <ProModelitem.h>
#include <ProSelection.h>
#include <ProSolid.h>
#include <ProUtil.h>
}

#include "util.h"

namespace cadmcp {
namespace {

using M4 = std::array<std::array<double, 4>, 4>;

// 装配名 → (实例 id → 元件特征 id)
std::map<std::string, std::map<std::string, int>> g_instances;

M4 arg_mat4(const json& a, const char* key) {
    if (!has(a, key) || !a[key].is_array() || a[key].size() != 4)
        throw CmdError("BAD_ARGS", std::string(key) + " 应为 4×4 数组");
    M4 m{};
    for (int i = 0; i < 4; ++i) {
        const json& r = a[key][i];
        if (!r.is_array() || r.size() != 4) throw CmdError("BAD_ARGS", std::string(key) + " 每行应有 4 个数");
        for (int j = 0; j < 4; ++j) m[i][j] = r[j].get<double>();
    }
    return m;
}

// T_creo = Q·T·Qᵀ；Q 的行：Creo x = IR x，Creo y = IR z，Creo z = −IR y
M4 ir_to_creo(const M4& t) {
    static const double Q[3][3] = {{1, 0, 0}, {0, 0, 1}, {0, -1, 0}};
    M4 out{};
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) {
            double s = 0;
            for (int k = 0; k < 3; ++k)
                for (int l = 0; l < 3; ++l) s += Q[i][k] * t[k][l] * Q[j][l];
            out[i][j] = s;
        }
        double s = 0;
        for (int k = 0; k < 3; ++k) s += Q[i][k] * t[k][3];
        out[i][3] = s;
    }
    out[3][3] = 1;
    return out;
}

// 列向量矩阵（mm）→ ProMatrix（行向量，模型单位）
void to_promatrix(const M4& c, double k, ProMatrix out) {
    for (int i = 0; i < 3; ++i) {
        for (int j = 0; j < 3; ++j) out[i][j] = c[j][i];  // 第 i 行 = 元件第 i 轴在装配中的方向
        out[i][3] = 0;
    }
    for (int j = 0; j < 3; ++j) out[3][j] = c[j][3] * k;
    out[3][3] = 1;
}

std::string base_name(const std::string& path) {
    size_t sl = path.find_last_of("/\\");
    std::string fn = sl == std::string::npos ? path : path.substr(sl + 1);
    size_t dot = fn.find('.');
    return dot == std::string::npos ? fn : fn.substr(0, dot);
}

ProMdl load_component(const std::string& file) {
    std::wstring w = widen(file);
    if (w.size() > PRO_PATH_SIZE - 1) throw CmdError("BAD_ARGS", "路径过长");
    ProPath path;
    std::wmemcpy(path, w.c_str(), w.size() + 1);
    ProMdl m = nullptr;
    ProError e = ProMdlFiletypeLoad(path, PRO_MDLFILE_UNUSED, PRO_B_FALSE, &m);
    if (e == PRO_TK_E_FOUND) return find_model(base_name(file));
    check(e, "ProMdlFiletypeLoad");
    return m;
}

ProSolid find_asm(const std::string& name) {
    ProMdl m = find_model(name);
    if (model_type_name(m) != "assembly") throw CmdError("BAD_ARGS", "不是装配: " + name);
    return reinterpret_cast<ProSolid>(m);
}

// 在实体（零件或装配顶层）中按名字找坐标系，返回其 ProGeomitem
bool find_csys(ProSolid s, const std::string& name, ProModelitem* out) {
    ProName pn;
    to_proname(name, pn);
    if (ProModelitemByNameInit(reinterpret_cast<ProMdl>(s), PRO_CSYS, pn, out) == PRO_TK_NO_ERROR) return true;
    ProFeature feature;
    if (!find_feature(s, name, &feature)) return false;
    auto visit = [](ProGeomitem* item, ProError status, ProAppData data) -> ProError {
        if (status != PRO_TK_NO_ERROR) return status;
        *static_cast<ProModelitem*>(data) = *item;
        return PRO_TK_E_FOUND;
    };
    return ProFeatureGeomitemVisit(&feature, PRO_CSYS, static_cast<ProGeomitemAction>(+visit), nullptr, out) == PRO_TK_E_FOUND;
}

// 坐标系重合约束：元件坐标系 ref ↔ 目标（装配本身或已放元件）的坐标系 target_ref
bool constrain_csys(ProSolid asm_s, ProAsmcomp* comp, ProMdl comp_mdl, const json& c) {
    std::string ref = arg_str(c, "ref"), target_ref = arg_str(c, "target_ref");
    ProModelitem comp_cs, tgt_cs;
    if (!find_csys(reinterpret_cast<ProSolid>(comp_mdl), ref, &comp_cs)) return false;

    // 目标：null = 装配顶层；否则为已放元件，经元件路径选取其坐标系
    ProAsmcomppath tgt_path{};
    ProIdTable ids{};
    int depth = 0;
    ProSolid tgt_owner = asm_s;
    if (has(c, "target")) {
        auto& inst = g_instances[model_name(reinterpret_cast<ProMdl>(asm_s))];
        auto it = inst.find(arg_str(c, "target"));
        if (it == inst.end()) return false;
        ids[0] = it->second;
        depth = 1;
        ProAsmcomp tc;
        tc.owner = asm_s;
        tc.type = PRO_FEATURE;
        tc.id = it->second;
        ProMdl tm;
        // TODO(实机核对): ProAsmcompMdlGet(ProAsmcomp*, ProMdl*)
        if (ProAsmcompMdlGet(&tc, &tm) != PRO_TK_NO_ERROR) return false;
        tgt_owner = reinterpret_cast<ProSolid>(tm);
    }
    if (!find_csys(tgt_owner, target_ref, &tgt_cs)) return false;
    check(ProAsmcomppathInit(asm_s, ids, depth, &tgt_path), "ProAsmcomppathInit");
    ProAsmcomppath owner_path{};
    check(ProAsmcomppathInit(asm_s, ids, 0, &owner_path), "ProAsmcomppathInit(owner)");

    ProSelection comp_sel, tgt_sel;
    check(ProSelectionAlloc(NULL, &comp_cs, &comp_sel), "ProSelectionAlloc(comp csys)");
    check(ProSelectionAlloc(&tgt_path, &tgt_cs, &tgt_sel), "ProSelectionAlloc(target csys)");

    ProAsmcompconstraint cst;
    check(ProAsmcompconstraintAlloc(&cst), "ProAsmcompconstraintAlloc");
    // TODO(实机核对): 枚举名 PRO_ASM_CSYS；参照设置 ProAsmcompconstraintAsmreferenceSet / CompreferenceSet 的 attr 参数
    ProAsmcompconstraintTypeSet(cst, PRO_ASM_CSYS);
    ProAsmcompconstraintAsmreferenceSet(cst, tgt_sel, PRO_DATUM_SIDE_YELLOW);
    ProAsmcompconstraintCompreferenceSet(cst, comp_sel, PRO_DATUM_SIDE_YELLOW);
    ProAsmcompconstraint* arr = NULL;
    ProArrayAlloc(0, sizeof(ProAsmcompconstraint), 1, reinterpret_cast<ProArray*>(&arr));
    ProArrayObjectAdd(reinterpret_cast<ProArray*>(&arr), PRO_VALUE_UNUSED, 1, &cst);
    ProError e = ProAsmcompConstraintsSet(depth ? &owner_path : nullptr, comp, arr);
    ProArrayFree(reinterpret_cast<ProArray*>(&arr));
    ProSelectionFree(&comp_sel);
    ProSelectionFree(&tgt_sel);
    if (e != PRO_TK_NO_ERROR) return false;
    // TODO(实机核对): ProAsmcompRegenerate(ProAsmcomp*, ProBoolean)；约束未满足时返回错误 → 退回固定放置
    return ProAsmcompRegenerate(comp, PRO_B_FALSE) == PRO_TK_NO_ERROR;
}

void fix_in_place(ProAsmcomp* comp) {
    ProAsmcompconstraint cst;
    check(ProAsmcompconstraintAlloc(&cst), "ProAsmcompconstraintAlloc");
    // TODO(实机核对): 固定约束枚举名 PRO_ASM_FIX（Creo 中为"固定"，保持 ProAsmcompAssemble 给的初始位姿）
    ProAsmcompconstraintTypeSet(cst, PRO_ASM_FIX);
    ProAsmcompconstraint* arr = NULL;
    ProArrayAlloc(0, sizeof(ProAsmcompconstraint), 1, reinterpret_cast<ProArray*>(&arr));
    ProArrayObjectAdd(reinterpret_cast<ProArray*>(&arr), PRO_VALUE_UNUSED, 1, &cst);
    ProError e = ProAsmcompConstraintsSet(NULL, comp, arr);
    ProArrayFree(reinterpret_cast<ProArray*>(&arr));
    check(e, "ProAsmcompConstraintsSet(FIX)");
}

// ---------------- 命令 ----------------
json cmd_asm_new(const json& a) {
    std::string name = arg_str(a, "name");
    std::string start = has(a, "start_asm") ? arg_str(a, "start_asm") : std::string();
    ProMdlName pn;
    to_proname(name, pn);
    ProMdl m = nullptr;
    if (start.empty()) {
        ProSolid s = nullptr;
        // 空白装配没有默认基准与 ASM_DEF_CSYS，需要坐标系约束时指定 start_asm。
        check(ProSolidMdlnameCreate(pn, PRO_MDLFILE_ASSEMBLY, &s), "ProSolidMdlnameCreate(assembly)");
        m = reinterpret_cast<ProMdl>(s);
    } else {
        ProMdl src = start.find_first_of("/\\") != std::string::npos ? load_component(start) : find_model(start);
        check(ProMdlnameCopy(src, pn, &m), "ProMdlnameCopy");
    }
    ProMdlDisplay(m);
    g_instances[model_name(m)].clear();
    return json{{"name", model_name(m)}};
}

json cmd_asm_add_component(const json& a) {
    ProSolid asm_s = find_asm(arg_str(a, "asm"));
    std::string inst = arg_str(a, "name");
    ProMdl cm = load_component(arg_str(a, "file"));
    double k = model_mm_factor(reinterpret_cast<ProMdl>(asm_s));
    ProMatrix init;
    to_promatrix(ir_to_creo(arg_mat4(a, "transform")), k, init);
    ProAsmcomp comp;
    // TODO(实机核对): ProAsmcompAssemble(ProAssembly, ProSolid, ProMatrix init_pos, ProAsmcomp*)
    check(ProAsmcompAssemble(reinterpret_cast<ProAssembly>(asm_s), reinterpret_cast<ProSolid>(cm), init, &comp),
          "ProAsmcompAssemble");
    record_component_instance(&comp, inst);
    std::string placement = "fixed";
    const bool required = has(a, "csys") && a["csys"].is_object() && a["csys"].value("required", false);
    if (has(a, "csys") && a["csys"].is_object() && constrain_csys(asm_s, &comp, cm, a["csys"])) {
        placement = "csys";
    } else {
        if (required)
            throw CmdError("PRO_TK_GENERAL_ERROR", "Could not attach " + inst + " to its editable assembly coordinate system");
        fix_in_place(&comp);
    }
    if (required) {
        ProAsmcomppath path{};
        ProIdTable ids{};
        ids[0] = comp.id;
        ProMatrix solved;
        check(ProAsmcomppathInit(asm_s, ids, 1, &path), "ProAsmcomppathInit(placement)");
        check(ProAsmcomppathTrfGet(&path, PRO_B_TRUE, solved), "ProAsmcomppathTrfGet(placement)");
        for (int i = 0; i < 4; ++i)
            for (int j = 0; j < 3; ++j)
                if (!std::isfinite(solved[i][j]) || std::fabs(solved[i][j] - init[i][j]) > (i == 3 ? 0.01 * k : 1e-5))
                    throw CmdError("PRO_TK_GENERAL_ERROR", "Solved coordinate system placement differs from the requested pose of " + inst);
    }
    g_instances[model_name(reinterpret_cast<ProMdl>(asm_s))][inst] = comp.id;
    return json{{"id", comp.id}, {"placement", placement}};
}

std::string instance_of(const std::string& asm_name, int comp_id) {
    for (const auto& kv : g_instances[asm_name])
        if (kv.second == comp_id) return kv.first;
    return "#" + std::to_string(comp_id);
}

json placement_constraints(ProAsmcomp* feature, ProSolid owner, bool include_coordinate_targets) {
    ProAsmcomppath owner_path{};
    if (include_coordinate_targets) {
        ProIdTable ids{};
        check(ProAsmcomppathInit(owner, ids, 0, &owner_path), "ProAsmcomppathInit(owner)");
    }
    ProAsmcompconstraint* constraints = nullptr;
    auto status = ProAsmcompConstraintsWithComppathGet(feature, include_coordinate_targets ? &owner_path : nullptr, &constraints);
    if (include_coordinate_targets && status == PRO_TK_BAD_INPUTS) {
        if (constraints) ProAsmcompconstraintArrayFree(constraints);
        constraints = nullptr;
        status = ProAsmcompConstraintsWithComppathGet(feature, nullptr, &constraints);
    }
    std::unique_ptr<ProAsmcompconstraint, decltype(&ProAsmcompconstraintArrayFree)> owned(constraints, &ProAsmcompconstraintArrayFree);
    json result = json::array();
    if (status == PRO_TK_E_NOT_FOUND) return result;
    check(status, "ProAsmcompConstraintsWithComppathGet");
    if (!constraints) return result;
    int count = 0;
    check(ProArraySizeGet(reinterpret_cast<ProArray>(constraints), &count), "ProArraySizeGet(constraints)");
    for (int i = 0; i < count; ++i) {
        ProAsmcompConstrType type;
        int attributes = 0;
        check(ProAsmcompconstraintTypeGet(constraints[i], &type), "ProAsmcompconstraintTypeGet");
        check(ProAsmcompconstraintAttributesGet(constraints[i], &attributes), "ProAsmcompconstraintAttributesGet");
        json row{{"type", static_cast<int>(type)}, {"attributes", attributes}};
        if (type == PRO_ASM_MATE_OFF || type == PRO_ASM_ALIGN_OFF) {
            double offset = 0.0;
            check(ProAsmcompconstraintOffsetGet(constraints[i], &offset), "ProAsmcompconstraintOffsetGet");
            row["offset"] = offset;
        }
        if (type == PRO_ASM_CSYS && include_coordinate_targets) {
            ProDatumside side;
            ProSelection selection = nullptr;
            ProAsmcomppath target{};
            ProModelitem datum{};
            if (ProAsmcompconstraintAsmreferenceGet(constraints[i], &selection, &side) == PRO_TK_NO_ERROR && selection
                    && ProSelectionModelitemGet(selection, &datum) == PRO_TK_NO_ERROR && datum.type == PRO_CSYS) {
                const bool has_path = ProSelectionAsmcomppathGet(selection, &target) == PRO_TK_NO_ERROR && target.owner == owner;
                const bool assembly_datum = datum.owner == reinterpret_cast<ProMdl>(owner);
                if (has_path || assembly_datum) {
                    row["target_path"] = json::array();
                    if (has_path)
                        for (int j = 0; j < target.table_num; ++j) row["target_path"].push_back(target.comp_id_table[j]);
                    row["target_datum"] = datum.id;
                    ProFeature datum_feature{};
                    if (ProGeomitemFeatureGet(&datum, &datum_feature) == PRO_TK_NO_ERROR)
                        row["target_feature_id"] = datum_feature.id;
                }
            }
        }
        result.push_back(row);
    }
    return result;
}

json cmd_asm_occurrences(const json& a) {
    ProSolid solid = find_asm(arg_str(a, "asm"));
    const bool include_constraints = a.value("include_constraints", false);
    const bool include_coordinate_targets = a.value("include_coordinate_targets", false);
    const double units_per_mm = model_mm_factor(reinterpret_cast<ProMdl>(solid));
    json features = json::array(), occurrences = json::array();
    for (auto feature : list_features(solid)) {
        ProFeattype type;
        ProFeatStatus status;
        check(ProFeatureTypeGet(&feature, &type), "ProFeatureTypeGet");
        check(ProFeatureStatusGet(&feature, &status), "ProFeatureStatusGet");
        if (status == PRO_FEAT_UNREGENERATED)
            throw CmdError("PRO_TK_GENERAL_ERROR", "Unregenerated assembly feature " + std::to_string(feature.id));
        features.push_back({{"id", feature.id}, {"name", feature_name(&feature)},
                            {"type", static_cast<int>(type)}, {"status", static_cast<int>(status)}});
        if (type != PRO_FEAT_COMPONENT || status != PRO_FEAT_ACTIVE) continue;
        ProMdl model = nullptr;
        check(ProAsmcompMdlGet(&feature, &model), "ProAsmcompMdlGet");
        ProIdTable ids{};
        ids[0] = feature.id;
        ProAsmcomppath path{};
        ProMatrix transform;
        check(ProAsmcomppathInit(solid, ids, 1, &path), "ProAsmcomppathInit");
        check(ProAsmcomppathTrfGet(&path, PRO_B_TRUE, transform), "ProAsmcomppathTrfGet");
        M4 result{};
        for (int i = 0; i < 4; ++i)
            for (int j = 0; j < 4; ++j)
                result[i][j] = (i == 3 && j < 3) ? transform[i][j] / units_per_mm : transform[i][j];
        json occurrence{{"id", feature.id}, {"instance", component_instance(&feature)},
                        {"model", model_name(model)}, {"transform", result}};
        if (include_constraints) occurrence["constraints"] = placement_constraints(&feature, solid, include_coordinate_targets);
        occurrences.push_back(occurrence);
    }
    return json{{"features", features}, {"occurrences", occurrences}};
}

json cmd_asm_move_fixed(const json& a) {
    ProSolid solid = find_asm(arg_str(a, "asm"));
    const int id = a.at("id").get<int>();
    ProMatrix target;
    to_promatrix(ir_to_creo(arg_mat4(a, "transform")), model_mm_factor(reinterpret_cast<ProMdl>(solid)), target);
    for (auto feature : list_features(solid)) {
        if (feature.id != id) continue;
        ProFeattype feature_type;
        ProFeatStatus feature_status;
        check(ProFeatureTypeGet(&feature, &feature_type), "ProFeatureTypeGet");
        check(ProFeatureStatusGet(&feature, &feature_status), "ProFeatureStatusGet");
        if (feature_type != PRO_FEAT_COMPONENT || feature_status != PRO_FEAT_ACTIVE || component_instance(&feature).empty()) break;

        ProAsmcompconstraint* constraints = nullptr;
        auto result = ProAsmcompConstraintsWithComppathGet(&feature, nullptr, &constraints);
        std::unique_ptr<ProAsmcompconstraint, decltype(&ProAsmcompconstraintArrayFree)> owned(constraints, &ProAsmcompconstraintArrayFree);
        check(result, "ProAsmcompConstraintsWithComppathGet");
        int count = 0;
        if (constraints) check(ProArraySizeGet(reinterpret_cast<ProArray>(constraints), &count), "ProArraySizeGet");
        ProAsmcompConstrType type = PRO_ASM_UNDEF;
        if (count == 1) check(ProAsmcompconstraintTypeGet(constraints[0], &type), "ProAsmcompconstraintTypeGet");
        if (type != PRO_ASM_FIX) throw CmdError("BAD_CONTEXT", "Component must have exactly one FIX constraint");

        check(ProAsmcompConstrRemove(&feature, 0), "ProAsmcompConstrRemove(FIX)");
        check(ProAsmcompPositionSet(nullptr, &feature, target), "ProAsmcompPositionSet");
        check(ProAsmcompRegenerate(&feature, PRO_B_FALSE), "ProAsmcompRegenerate(packaged)");
        check(ProAsmcompConstraintsSet(nullptr, &feature, constraints), "ProAsmcompConstraintsSet(FIX)");
        return json{{"id", id}};
    }
    throw CmdError("BAD_CONTEXT", "No active managed component with ID " + std::to_string(id));
}

json cmd_asm_offset_csys(const json& a) {
    ProSolid solid = find_asm(arg_str(a, "asm"));
    const std::string name = arg_str(a, "name");
    const std::string prefix = "CADMCP_OC_";
    if (name.rfind(prefix, 0) != 0 || name.size() == prefix.size() || name.find_first_not_of("0123456789", prefix.size()) != std::string::npos)
        throw CmdError("BAD_ARGS", "Expected a managed assembly placement datum name");
    const int expected_id = a.value("id", -1);
    const M4 frame = arg_mat4(a, "frame");
    const int id = write_assembly_offset_csys(solid, name, {frame[0][3], frame[1][3], frame[2][3]},
                                             {frame[0][0], frame[1][0], frame[2][0]}, {frame[0][1], frame[1][1], frame[2][1]}, expected_id);
    return json{{"id", id}};
}

json cmd_asm_interference(const json& a) {
    std::string name = arg_str(a, "asm");
    ProSolid asm_s = find_asm(name);
    ProInterferenceInfo* info = NULL;
    ProError status = ProFitGlobalinterferenceCompute(reinterpret_cast<ProAssembly>(asm_s), PRO_FIT_PART,
                                                      PRO_B_FALSE, PRO_B_FALSE, PRO_B_FALSE, &info);
    std::unique_ptr<ProInterferenceInfo, decltype(&ProInterferenceInfoProarrayFree)>
        owned(info, ProInterferenceInfoProarrayFree);
    check(status, "ProFitGlobalinterferenceCompute");
    json pairs = json::array();
    int n = 0;
    if (info) check(ProArraySizeGet(info, &n), "ProArraySizeGet(interference)");
    double k = model_mm_factor(reinterpret_cast<ProMdl>(asm_s));
    for (int i = 0; i < n; ++i) {
        double vol = 0;
        check(ProFitInterferencevolumeCompute(info[i].interf_data, &vol), "ProFitInterferencevolumeCompute");
        ProAsmcomppath p1{}, p2{};
        check(ProSelectionAsmcomppathGet(info[i].part_1, &p1), "ProSelectionAsmcomppathGet(first)");
        check(ProSelectionAsmcomppathGet(info[i].part_2, &p2), "ProSelectionAsmcomppathGet(second)");
        if (p1.table_num <= 0 || p2.table_num <= 0)
            throw CmdError("PRO_TK_BAD_CONTEXT", "Cannot identify the interfering assembly occurrences");
        std::string a1 = instance_of(name, p1.comp_id_table[0]);
        std::string a2 = instance_of(name, p2.comp_id_table[0]);
        const std::vector<int> path1(p1.comp_id_table, p1.comp_id_table + p1.table_num);
        const std::vector<int> path2(p2.comp_id_table, p2.comp_id_table + p2.table_num);
        pairs.push_back({{"components", {a1, a2}}, {"component_paths", {path1, path2}}, {"volume_mm3", vol / (k * k * k)}});
    }
    return json{{"pairs", pairs}};
}

}  // namespace

void register_assembly_cmds() {
    register_cmd("asm.new", cmd_asm_new);
    register_cmd("asm.add_component", cmd_asm_add_component);
    register_cmd("asm.occurrences", cmd_asm_occurrences);
    register_cmd("asm.move_fixed", cmd_asm_move_fixed);
    register_cmd("asm.offset_csys", cmd_asm_offset_csys);
    register_cmd("asm.interference", cmd_asm_interference);
}

}  // namespace cadmcp
