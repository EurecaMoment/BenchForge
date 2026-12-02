"""Static execution coverage; catalog reads never import dataset generators."""

BUILTINS = {
    f"{task}-T{i:02}" for task in ("C01", "C04", "C44", "P001", "P002") for i in range(1, 4)
} | {"C43-T01", "C43-T03"}


NATIVE_CENTER_COUNT = "native-center-count/v1"


# 报告模板是否有内置程序生成器及证据绑定能力，并明确验证范围。
def supports(template_id):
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
