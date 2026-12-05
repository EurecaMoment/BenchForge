"""Static execution coverage; catalog reads never import dataset generators."""

BUILTINS = {
    f"{task}-T{i:02}" for task in ("C01", "C04", "C44", "P001", "P002") for i in range(1, 4)
} | {"C43-T01", "C43-T03"}


NATIVE_CENTER_COUNT = "native-center-count/v1"


# 报告模板是否有内置程序生成器及证据绑定能力，并明确验证范围。
def supports(template_id):
    if template_id == "C05-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "optical-axis depth ordering for two objects in an accepted camera frame",
            "validation": "replay using the certified camera transform and accepted object centers",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-camera-depth-order/v1",
                "inputs": {"camera": "accepted view identity, convention, layout, depth kind and matrix",
                           "objects": "two accepted entity IDs and current center selectors"},
                "parameters": {"camera": "public frame ID", "A": "accepted entity ID",
                               "B": "distinct accepted entity ID", "epsilon": "depth tolerance in metres"},
            },
        }
    if template_id == "C09-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "compare the longest local geometric extent of two accepted meshes",
            "validation": "replay from accepted settled transforms and flattened USD geometry",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-mesh-size-order/v1",
                "parameters": {"A": "accepted entity ID", "B": "distinct accepted entity ID",
                               "dimension": "longest_local_span", "epsilon": "size tolerance in metres"},
            },
        }
    if template_id == "C11-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "count distinct accepted 3D centers within the stated radius, excluding the anchor",
            "validation": "service replay from accepted native JSON selectors",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": NATIVE_CENTER_COUNT,
                "inputs": {"objects": [{"id": "accepted entity ID selector", "center": "accepted 3D center selector"}]},
                "parameters": {"anchor": "matching native entity ID", "radius": "positive radius in metres"},
            },
        }
    return {
        "program_generator": template_id in BUILTINS,
        "evidence_binding": True,
        "scope": "calibrated synthetic geometry / explicit rules"
        if template_id in BUILTINS
        else "requires task-specific source evidence and oracle; no generic substitute",
        "validation": "adapter tests and generated artifacts; not real-world validity or training transfer",
    }
