"""Native Maya controls for explicit analysis, preview, and commit."""

import traceback

import maya.cmds as cmds

from . import adapter
from . import __version__
from .compat import ensure_supported


WINDOW = "CylinderResampleWindow"
MODES = ("contour", "uniform", "circle", "smooth")
PRESET_COUNTS = (4, 6, 8, 12, 16, 24, 32)
MODE_HINTS = {
    "contour": "保留原轮廓：增段固定全部旧角点；适合带倒角、棱角且不希望移动原顶点的模型。",
    "uniform": "均匀重采样：沿原多边形折线按世界弧长均匀分布；适合原布线疏密不均的模型。",
    "circle": "圆形拟合：每圈独立拟合正圆并按角度重采样，无折线内缩；适合近圆截面（偏差 ≤ 2.5%）。",
    "smooth": "曲线平滑：3D 向心样条平滑采样，兼容椭圆、异形或非共面截面，增减段均无折线内缩。",
}
UV_POLICIES = ("adaptive", "strict")
_SESSION = None
_UPDATING = False


class Session:
    def __init__(self):
        self.snapshot = None
        self.analysis = None
        self.shape_diagnostics = None
        self._constraint_analysis = None
        self._constraint_snapshot = None
        self._constraint_topology = None
        self.source_handle = None
        self.source_baseline = None
        # Retain deleted records: Maya undo can resurrect their objects.
        self.preview_records = []
        self.controls = {}
        self._busy = False

    def message(self, text, error=False):
        if cmds.control(self.controls.get("status", ""), exists=True):
            cmds.scrollField(self.controls["status"], edit=True, text=text)
        if error:
            cmds.warning(text)

    def _set_text(self, key, label):
        name = self.controls.get(key, "")
        if name and cmds.control(name, exists=True):
            cmds.text(name, edit=True, label=label)

    def _update_source_banner(self):
        if not self.snapshot or not self.analysis:
            self._set_text("source_info", "当前模型：未分析")
            self._set_text("shape_info", "边模式下选择一条完整圆周边环并点击“分析选中边环”。")
            if cmds.control(self.controls.get("original", ""), exists=True):
                cmds.button(self.controls["original"], edit=True, label="原段数")
            return
        try:
            shape = adapter.live_shape(self.snapshot)
            mesh_name = shape.split("|")[-2] if "|" in shape else shape
        except Exception:
            mesh_name = self.snapshot.get("transform", "").split("|")[-1] or "未知模型"
        source_count = self.analysis["source_count"]
        ring_count = len(self.analysis["rings"])
        face_count = len(self.analysis["face_ids"])
        self._set_text(
            "source_info",
            "当前模型：{}   |   原段数：{} 段   |   截面：{} 圈   |   面数：{}".format(
                mesh_name, source_count, ring_count, face_count))
        if cmds.control(self.controls.get("original", ""), exists=True):
            cmds.button(self.controls["original"], edit=True, label="原段数 ({})".format(source_count))
        diag = self.shape_diagnostics
        if diag:
            if diag["circle_compatible"]:
                self._set_text(
                    "shape_info",
                    "截面特征：近正圆（圆度偏差 {:.2f}%），适合“圆形拟合”或“曲线平滑”。".format(
                        diag["max_radial_deviation"] * 100.0))
            else:
                self._set_text(
                    "shape_info",
                    "截面特征：非正圆 / 非共面（圆度偏差 {:.1f}%，离面 {:.1f}%），建议“曲线平滑”或“均匀重采样”。".format(
                        diag["max_radial_deviation"] * 100.0, diag["max_plane_deviation"] * 100.0))
        else:
            self._set_text("shape_info", "已分析圆周拓扑；可在下方独立设置目标段数并预览。")

    def _update_mode_hint(self):
        mode = MODES[cmds.radioButtonGrp(self.controls["mode"], query=True, select=True) - 1]
        hint = MODE_HINTS[mode]
        if self.analysis:
            count = cmds.intSliderGrp(self.controls["count"], query=True, value=True)
            source = self.analysis["source_count"]
            if mode == "contour" and count < source:
                hint = "保留原轮廓（当前为减段）：沿原折线弧长采样；若希望减段更圆润无内缩，可选圆形拟合或曲线平滑。"
            elif mode == "circle" and self.shape_diagnostics and not self.shape_diagnostics["circle_compatible"]:
                hint = "圆形拟合：当前模型圆度偏差 {:.1f}% 超出 2.5% 阈值，建议切换“曲线平滑”。".format(
                    self.shape_diagnostics["max_radial_deviation"] * 100.0)
        self._set_text("mode_hint", hint)

    def run(self, action):
        if self._busy or _UPDATING:
            return
        self._busy = True
        try:
            cmds.waitCursor(state=True)
            action()
        except (ValueError, RuntimeError) as exc:
            self.message(str(exc), error=True)
        except Exception as exc:
            traceback.print_exc()
            self.message("操作失败：{}".format(exc), error=True)
        finally:
            cmds.waitCursor(state=False)
            self._busy = False

    @staticmethod
    def _handle_path(handle):
        if handle is None or not handle.isValid() or not handle.isAlive():
            return None
        try:
            return adapter.om.MFnDagNode(handle.object()).fullPathName()
        except RuntimeError:
            return None

    def _active_records(self):
        active = []
        for record in self.preview_records:
            node = self._handle_path(record["handle"])
            attr = node + ".cylinderResamplePreview" if node else None
            if attr and cmds.objExists(attr):
                record["pending"] = bool(cmds.getAttr(attr))
                if record["pending"]:
                    active.append(record)
        return active

    def _preview_record(self):
        active = self._active_records()
        return active[-1] if active else None

    def _restorable_records(self):
        active = self._active_records()
        return [record for record in self.preview_records
                if record in active or (record.get("pending", True)
                                        and not self._handle_path(record["handle"]))]

    def _preview_node(self):
        record = self._preview_record()
        return self._handle_path(record["handle"]) if record else None

    def _source_shape(self, record=None):
        return self._handle_path(record["source_handle"] if record else self.source_handle)

    def _can_set_visibility(self, shape):
        attr = shape + ".visibility" if shape else None
        return bool(attr and cmds.objExists(attr)
                    and cmds.getAttr(attr, settable=True)
                    and not cmds.referenceQuery(shape, isNodeReferenced=True)
                    and not adapter.om.MFnDagNode(adapter._dag(shape)).isInstanced())

    def _set_record_visibility(self, record, visible):
        shape = self._source_shape(record)
        if self._can_set_visibility(shape):
            attr = shape + ".visibility"
            if bool(cmds.getAttr(attr)) != bool(visible):
                cmds.setAttr(attr, visible)

    def _restore_source(self, records=None):
        restored = set()
        for record in reversed(self._restorable_records() if records is None else records):
            shape = self._source_shape(record)
            if shape and shape not in restored:
                self._set_record_visibility(record, record["baseline"])
                restored.add(shape)

    def _delete_preview(self):
        for record in self._restorable_records():
            node = self._handle_path(record["handle"])
            if node:
                cmds.delete(node)
            record["pending"] = False

    def _params(self):
        return (cmds.intSliderGrp(self.controls["count"], query=True, value=True),
                MODES[cmds.radioButtonGrp(self.controls["mode"], query=True, select=True) - 1],
                cmds.checkBox(self.controls["uv"], query=True, value=True),
                cmds.checkBox(self.controls["hard"], query=True, value=True),
                UV_POLICIES[cmds.radioButtonGrp(self.controls["uv_policy"], query=True, select=True) - 1])

    def _summary(self):
        if not self.snapshot:
            return "等待分析"
        count, mode, keep_uv, keep_hard, uv_policy = self._params()
        if (self._constraint_snapshot is not self.snapshot or
                self._constraint_topology is not self.analysis or
                self._constraint_analysis is None or
                (keep_uv and not self._constraint_analysis.uv_analyzed)):
            self._constraint_analysis = adapter.analyze_constraints(
                self.snapshot, self.analysis, include_uvs=keep_uv)
            self._constraint_snapshot, self._constraint_topology = self.snapshot, self.analysis
        constraints = adapter.constraint_summary(self.snapshot, self.analysis, keep_uv, keep_hard,
                                                 constraints=self._constraint_analysis,
                                                 uv_policy=uv_policy, target_count=count)
        shape = adapter.live_shape(self.snapshot)
        details = list(self.snapshot["warnings"])
        if keep_uv:
            details.insert(0, "各 UV 集约束：" + ("；".join(
                "{}：{} 列".format(name, number) for name, number in constraints.get("uv_set_counts", ()))
                or "无"))
        else:
            details.insert(0, "UV 已关闭：不参与段数保护；结果不生成 UV。")
        if constraints.get("ignored_cap_hard_edges", 0):
            details.append("共面端盖冗余硬边：{} 条，不锁定段数。".format(constraints["ignored_cap_hard_edges"]))
        if count < constraints["minimum_count"]:
            details.append("当前目标低于最低段数。")
        if keep_uv and uv_policy == "adaptive":
            details.insert(0, "严格保留全部接缝至少需要 {} 段。".format(constraints["strict_minimum_count"]))
        if constraints.get("transfer_required"):
            details.insert(0, "目标 {} 段将触发 UV 转移，至少 {} 列接缝需要调整。请在预览中检查贴图。".format(
                count, constraints["relaxed_uv_count"]))
        if mode == "circle" and constraints["protected_count"] > 1 and not constraints.get("transfer_required"):
            details.append("圆形拟合：{} 个边界位置固定，等角度分段受各区间可分段数限制。".format(
                constraints["protected_count"]))
        if mode == "circle" and self.shape_diagnostics and not self.shape_diagnostics["circle_compatible"]:
            details.insert(0, "提示：当前模型最大圆度偏差 {:.1f}%（离面 {:.1f}%），超出圆形拟合阈值，建议改用“曲线平滑”。".format(
                self.shape_diagnostics["max_radial_deviation"] * 100.0,
                self.shape_diagnostics["max_plane_deviation"] * 100.0))
        columns_label = "材质与硬边固定列" if constraints.get("transfer_required") else "约束列"
        return "{}\n原圆周：{} 段 → 目标：{} 段    截面：{} 圈    处理面数：{}\n{}：{}    最低目标段数：{}\nUV 接缝：{}    材质边界：{}    硬边：{}（列，可重叠）\n{}".format(
            shape.split("|")[-2] if "|" in shape else shape,
            self.analysis["source_count"], count, len(self.analysis["rings"]),
            len(self.analysis["face_ids"]), columns_label, constraints["protected_count"],
            constraints["minimum_count"], constraints.get("uv_count", 0),
            constraints.get("material_count", 0), constraints.get("hard_count", 0),
            "\n".join(details))

    def _is_active_preview_snapshot(self, snapshot):
        transform = snapshot.get("transform", "")
        attr = transform + ".cylinderResamplePreview" if transform else None
        if attr and cmds.objExists(attr) and bool(cmds.getAttr(attr)):
            return True
        shape = snapshot.get("shape", "")
        for record in self._active_records():
            node = self._handle_path(record["handle"])
            if node and (node == transform or shape == node or shape.startswith(node + "|")):
                return True
        return False

    def read_selection(self):
        snapshot = adapter.selected_edge_loop()
        if self._is_active_preview_snapshot(snapshot):
            raise adapter.ToolError("不能直接分析当前预览模型，请先保留或取消预览，再选择原模型边环。")
        analysis = adapter.analyze(snapshot)
        constraints = adapter.analyze_constraints(snapshot, analysis, include_uvs=self._params()[2])
        inspect_fn = getattr(adapter, "inspect_shapes", None)
        shape_diagnostics = inspect_fn(snapshot, analysis) if callable(inspect_fn) else None
        self.cancel(silent=True)
        self.snapshot, self.analysis = snapshot, analysis
        self.shape_diagnostics = shape_diagnostics
        self._constraint_analysis = constraints
        self._constraint_snapshot, self._constraint_topology = snapshot, analysis
        self.source_handle = snapshot.get("shape_handle") or adapter.om.MObjectHandle(adapter._dag(snapshot["shape"]).node())
        self.source_baseline = bool(cmds.getAttr(adapter.live_shape(snapshot) + ".visibility"))
        for key in ("preview", "region", "original", "half", "double"):
            if key in self.controls:
                cmds.button(self.controls[key], edit=True, enable=True)
        self._update_source_banner()
        self._update_mode_hint()
        self.message(self._summary())

    def highlight(self):
        if self.snapshot:
            adapter.highlight(self.snapshot, self.analysis)

    def set_count(self, factor):
        if self.analysis:
            count = min(4096, max(3, int(round(self.analysis["source_count"] * factor))))
            cmds.intSliderGrp(self.controls["count"], edit=True, value=count)
            self.params_changed()

    def set_exact_count(self, count):
        value = min(4096, max(3, int(count)))
        cmds.intSliderGrp(self.controls["count"], edit=True, value=value)
        self.params_changed()

    def params_changed(self):
        count = cmds.intSliderGrp(self.controls["count"], query=True, value=True)
        cmds.optionVar(intValue=("CylinderResampleCount", int(count)))
        for key, name in (("uv", "CylinderResampleUV"), ("hard", "CylinderResampleHard"),
                          ("beside", "CylinderResampleBeside")):
            cmds.optionVar(intValue=(name, int(cmds.checkBox(self.controls[key], query=True, value=True))))
        cmds.optionVar(intValue=("CylinderResampleMode", cmds.radioButtonGrp(self.controls["mode"], query=True, select=True)))
        policy = self.controls["uv_policy"]
        cmds.radioButtonGrp(policy, edit=True, enable=cmds.checkBox(self.controls["uv"], query=True, value=True))
        cmds.optionVar(intValue=("CylinderResampleUVPolicy", cmds.radioButtonGrp(policy, query=True, select=True)))
        self._update_mode_hint()
        text = self._summary()
        if self._preview_node():
            text += "\n参数已更改，当前预览尚未更新。"
        self.message(text)

    @staticmethod
    def _place_beside(node):
        box = cmds.exactWorldBoundingBox(node)
        cmds.move(max(box[3] - box[0], 0.1) * 1.25, 0, 0, node, relative=True, worldSpace=True)

    def preview(self):
        if not self.snapshot:
            raise adapter.ToolError("请先分析圆周边环。")
        count, mode, keep_uv, keep_hard, uv_policy = self._params()
        with adapter.undo_chunk("CylinderResamplePreview"):
            cached = (self._constraint_analysis
                      if self._constraint_snapshot is self.snapshot
                      and self._constraint_topology is self.analysis else None)
            built = adapter.build_result(self.snapshot, count, mode, keep_uv, keep_hard,
                                         _undo_chunk=False, uv_policy=uv_policy,
                                         _analysis=self.analysis, _constraints=cached)
            self._restore_source()
            self._delete_preview()
            source = self._source_shape()
            if not source:
                cmds.delete(built["node"])
                raise adapter.ToolError("原模型已不存在，请重新分析。")
            record = {"handle": adapter.om.MObjectHandle(adapter._dag(built["node"]).node()),
                      "source_handle": self.source_handle,
                      "baseline": bool(cmds.getAttr(source + ".visibility")),
                      "offset": False, "pending": True}
            self.preview_records.append(record)
            cmds.setAttr(built["node"] + ".cylinderResamplePreview", True)
            if not self._can_set_visibility(source):
                self._place_beside(built["node"])
                record["offset"] = True
                built["warnings"].append("原模型的显示状态受保护，预览已并排放置。")
            self._set_record_visibility(record, False)
        self._preview_controls(True)
        stats = built["result"].get("stats", {})
        ratio = stats.get("spacing_ratio")
        spacing = "\n所选圈最宽 / 最窄边长：{:.3f}".format(ratio) if ratio else ""
        worst = stats.get("worst_spacing_ratio")
        if worst:
            spacing += "\n全部截面最差边长比：{:.3f}（第 {} 圈）".format(
                worst, stats["worst_ring"] + 1)
        if stats.get("spacing_limited_by_constraints"):
            spacing += "\n当前固定边界与目标段数无法同时满足所有截面等角度分布。"
            ring_spacing = stats.get("per_ring_spacing", ())[stats["seed_ring"]]
            allocations = ring_spacing.get("actual_interval_counts", ())
            if allocations:
                spacing += "\n固定区间分段：" + " + ".join(str(number) for number in allocations[:16])
                if len(allocations) > 16:
                    spacing += " ...（共 {} 个区间）".format(len(allocations))
            compatible = stats.get("compatible_counts", ())
            if compatible:
                spacing += "\n已验证兼容段数：" + " / ".join(str(number) for number in compatible) + " 段"
            else:
                spacing += "\n附近未找到所有截面共用的兼容段数，固定边界保护仍生效。"
        self.message("预览：{} → {} 段{}\nUV 集：{}\n{}".format(
            self.analysis["source_count"], count, spacing,
            ", ".join(built["result"]["uv_sets"]) if keep_uv else "关闭", "\n".join(built["warnings"])))

    def compare(self):
        record = self._preview_record()
        if not record:
            return
        original = cmds.checkBox(self.controls["compare"], query=True, value=True)
        with adapter.undo_chunk("CylinderResampleCompare"):
            self._set_record_visibility(record, original)
            cmds.setAttr(self._handle_path(record["handle"]) + ".visibility", not original)

    def keep(self):
        record = self._preview_record()
        if not record:
            raise adapter.ToolError("预览已不存在，请重新生成。")
        node = self._handle_path(record["handle"])
        with adapter.undo_chunk("CylinderResampleKeep"):
            cmds.setAttr(node + ".visibility", True)
            if cmds.checkBox(self.controls["beside"], query=True, value=True) and not record.get("offset"):
                self._place_beside(node)
            self._restore_source([record])
            cmds.setAttr(node + ".cylinderResamplePreview", False)
            cmds.select(node, replace=True)
            record["pending"] = False
        self._preview_controls(False)
        self.message("已保留：{}\n原模型已恢复原显示状态；结果为独立副本。".format(node.split("|")[-1]))

    def _preview_controls(self, enabled):
        for key in ("keep", "cancel"):
            if cmds.control(self.controls.get(key, ""), exists=True):
                cmds.button(self.controls[key], edit=True, enable=enabled)
        if cmds.control(self.controls.get("compare", ""), exists=True):
            cmds.checkBox(self.controls["compare"], edit=True, enable=enabled, value=False)

    def cancel(self, silent=False):
        if self._restorable_records():
            with adapter.undo_chunk("CylinderResampleCancel"):
                self._restore_source()
                self._delete_preview()
        self._preview_controls(False)
        if not silent:
            self.message("预览已取消。")

    def sync_controls(self):
        for record in self.preview_records:
            if self._handle_path(record["handle"]):
                continue
            source = self._source_shape(record)
            # Undoing creation restores visibility; do not claim later user edits.
            if source and bool(cmds.getAttr(source + ".visibility")) == record["baseline"]:
                record["pending"] = False
        node = self._preview_node()
        self._preview_controls(bool(node))
        if node and cmds.control(self.controls.get("compare", ""), exists=True):
            cmds.checkBox(self.controls["compare"], edit=True, value=not bool(cmds.getAttr(node + ".visibility")))

    def scene_changed(self):
        self.preview_records = []
        self.snapshot = self.analysis = self.shape_diagnostics = None
        self.source_handle = self.source_baseline = None
        self._constraint_analysis = self._constraint_snapshot = self._constraint_topology = None
        self._preview_controls(False)
        for key in ("preview", "region", "original", "half", "double"):
            if cmds.control(self.controls.get(key, ""), exists=True):
                cmds.button(self.controls[key], edit=True, enable=False)
        self._update_source_banner()
        self._update_mode_hint()
        self.message("等待分析")

    def close(self):
        try:
            self.cancel(silent=True)
        except RuntimeError:
            pass

    def check_update(self):
        from .update_ui import check
        check(self)

    @staticmethod
    def _preference(name, default):
        return cmds.optionVar(query=name) if cmds.optionVar(exists=name) else default

    def make_window(self):
        year = ensure_supported()
        cmds.window(WINDOW, title="圆柱重分段 {} | Maya {}".format(__version__, year), widthHeight=(490, 780), sizeable=True)
        cmds.scrollLayout(childResizable=True)
        cmds.columnLayout(adjustableColumn=True, rowSpacing=8, columnAttach=("both", 12))
        cmds.separator(height=6, style="none")
        cmds.text(label="圆柱重分段", align="left", font="boldLabelFont")
        cmds.rowLayout(numberOfColumns=2, adjustableColumn=1, columnWidth2=(310, 110), columnAttach2=("both", "both"))
        cmds.button(label="分析选中边环", height=32, annotation="边模式下选择一条完整的圆周边环，然后分析。",
                    command=lambda *_: self.run(self.read_selection))
        self.controls["region"] = cmds.button(label="选中处理范围", height=32, enable=False,
                                              command=lambda *_: self.run(self.highlight))
        cmds.setParent("..")
        self.controls["source_info"] = cmds.text(label="当前模型：未分析", align="left", font="boldLabelFont")
        self.controls["shape_info"] = cmds.text(
            label="边模式下选择一条完整圆周边环并点击“分析选中边环”。",
            align="left", wordWrap=True, font="smallPlainLabelFont")
        cmds.separator(style="in", height=8)
        initial_count = min(4096, max(3, int(self._preference("CylinderResampleCount", 12))))
        self.controls["count"] = cmds.intSliderGrp(label="目标段数", field=True, minValue=3, maxValue=128,
                                                   fieldMinValue=3, fieldMaxValue=4096, value=initial_count,
                                                   columnWidth3=(72, 60, 270), adjustableColumn=3,
                                                   annotation="独立于原模型段数；重新分析其他模型时保持当前目标段数。",
                                                   changeCommand=lambda *_: self.run(self.params_changed))
        cmds.rowLayout(numberOfColumns=3, columnWidth3=(145, 145, 145), adjustableColumn=3)
        for key, label, factor in (("original", "原段数", 1), ("half", "减半", 0.5), ("double", "加倍", 2)):
            self.controls[key] = cmds.button(label=label, enable=False, height=26,
                                              command=lambda *_, f=factor: self.run(lambda: self.set_count(f)))
        cmds.setParent("..")
        preset_form = cmds.formLayout(height=26)
        preset_buttons = []
        for preset in PRESET_COUNTS:
            btn = cmds.button(
                parent=preset_form, label="{} 段".format(preset), height=24,
                command=lambda *_, value=preset: self.run(lambda: self.set_exact_count(value)))
            self.controls["preset_{}".format(preset)] = btn
            preset_buttons.append(btn)
        total_presets = len(preset_buttons)
        attach_form = []
        attach_pos = []
        for idx, btn in enumerate(preset_buttons):
            attach_form.append((btn, "top", 0))
            attach_form.append((btn, "bottom", 0))
            left = int(round(idx * 100.0 / total_presets))
            right = int(round((idx + 1) * 100.0 / total_presets))
            attach_pos.append((btn, "left", 0 if idx == 0 else 2, left))
            attach_pos.append((btn, "right", 0 if idx == total_presets - 1 else 2, right))
        cmds.formLayout(preset_form, edit=True, attachForm=attach_form, attachPosition=attach_pos)
        cmds.setParent("..")
        selected_mode = min(len(MODES), max(1, int(self._preference("CylinderResampleMode", 4))))
        self.controls["mode"] = cmds.radioButtonGrp(numberOfRadioButtons=4,
                                                     labelArray4=("保留原轮廓", "均匀重采样", "圆形拟合", "曲线平滑"),
                                                     select=selected_mode,
                                                     columnWidth4=(108, 108, 108, 108),
                                                     annotation="选择重采样几何方式；切换时下方会显示适用场景说明。",
                                                     changeCommand=lambda *_: self.run(self.params_changed))
        self.controls["mode_hint"] = cmds.text(label=MODE_HINTS[MODES[selected_mode - 1]],
                                               align="left", wordWrap=True, font="smallPlainLabelFont")
        keep_uv = bool(self._preference("CylinderResampleUV", 1))
        self.controls["uv"] = cmds.checkBox(label="保留 UV", value=keep_uv,
                                             annotation="保留所有 UV 集。关闭后结果无 UV，材质边界和硬边独立控制。",
                                             changeCommand=lambda *_: self.run(self.params_changed))
        self.controls["uv_policy"] = cmds.radioButtonGrp(
            numberOfRadioButtons=2, labelArray2=("自适应转移", "严格保留接缝"),
            select=min(2, max(1, int(self._preference("CylinderResampleUVPolicy", 1)))),
            enable=keep_uv, columnWidth2=(145, 145),
            annotation="自适应转移在段数足够时保留全部接缝。段数不足时按源 UV 岛取样，局部贴图可能改变。",
            changeCommand=lambda *_: self.run(self.params_changed))
        self.controls["hard"] = cmds.checkBox(label="保留硬边", value=bool(self._preference("CylinderResampleHard", 1)),
                                               annotation="保留边的软硬状态；纵向硬边会占用目标段数。锁定法线会重新计算。",
                                               changeCommand=lambda *_: self.run(self.params_changed))
        self.controls["preview"] = cmds.button(label="生成 / 更新预览", height=36, enable=False,
                                                command=lambda *_: self.run(self.preview))
        self.controls["compare"] = cmds.checkBox(label="查看原模型", value=False, enable=False,
                                                  changeCommand=lambda *_: self.run(self.compare))
        self.controls["beside"] = cmds.checkBox(label="保留时并排放置", value=bool(self._preference("CylinderResampleBeside", 1)),
                                                 changeCommand=lambda *_: self.run(self.params_changed))
        self.controls["status"] = cmds.scrollField(editable=False, wordWrap=True, height=150, text="等待分析",
                                                   font="smallPlainLabelFont")
        cmds.rowLayout(numberOfColumns=2, adjustableColumn=1, columnWidth2=(300, 110), columnAttach2=("both", "both"))
        self.controls["keep"] = cmds.button(label="保留结果副本", height=32, enable=False,
                                            command=lambda *_: self.run(self.keep))
        self.controls["cancel"] = cmds.button(label="取消预览", height=32, enable=False,
                                              command=lambda *_: self.run(self.cancel))
        cmds.setParent("..")
        cmds.separator(height=4, style="none")
        self.controls["update"] = cmds.button(label="检查 GitHub 更新", height=28,
                                              annotation="仅安装正式发布版本；校验下载内容并保留旧版备份。",
                                              command=lambda *_: self.run(self.check_update))
        cmds.scriptJob(uiDeleted=(WINDOW, self.close), runOnce=True)
        for event in ("Undo", "Redo"):
            cmds.scriptJob(event=(event, self.sync_controls), parent=WINDOW)
        for event in ("SceneOpened", "NewSceneOpened"):
            cmds.scriptJob(event=(event, self.scene_changed), parent=WINDOW)
        cmds.showWindow(WINDOW)
        return WINDOW


def show():
    global _SESSION
    if _UPDATING:
        cmds.warning("插件正在更新，请稍候。")
        return WINDOW
    ensure_supported()
    if cmds.window(WINDOW, exists=True):
        cmds.deleteUI(WINDOW)
    records = _SESSION.preview_records if _SESSION else []
    if _SESSION:
        _SESSION.cancel(silent=True)
    _SESSION = Session()
    _SESSION.preview_records = records
    return _SESSION.make_window()
