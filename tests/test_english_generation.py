"""Exercise public question rendering and frozen answer vocabularies."""

import json
import re
from string import Formatter

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.adapters import BUILTINS, generate
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.legacy_answers import _LABELS
from capabilities.dataset_authoring.question_writing import builtin_spec, question_text
from capabilities.task_catalog.registry import _formal_templates, contract_reference


def test_registered_prompts_and_generated_items(tmp_path):
    templates = _formal_templates()
    for key, template in templates.items():
        prompt = template["prompt_template"]
        assert not re.search(rf"[{chr(13312)}-{chr(40959)}]", prompt), key
        fields = {field for _, field, _, _ in Formatter().parse(prompt) if field}
        assert fields == {p["name"] for p in template["parameters"]}, key
    for key in sorted(BUILTINS):
        sample = generate(key, 32, tmp_path / key)
        spec = builtin_spec(templates[key], sample)
        rendered = question_text(spec)
        assert not re.search(rf"[{chr(13312)}-{chr(40959)}{historic.semicolon}]", rendered + json.dumps(sample["oracle"], ensure_ascii=False)), key
        assert "{" not in rendered
        if key == "C43-T03":
            assert sample["parameters"]["segments"] in spec["stem"]
            assert spec["stem"].endswith("meters?")


def test_axis_and_rotation_bindings_match_the_native_programs():
    templates = _formal_templates()
    for key, field, expected in [
        ("C16-T01", "frame", "world XYZ"),
        ("C20-T01", "axes", "right, up, back"),
        ("C45-T01", "direction", "clockwise or counterclockwise"),
        ("P003-T01", "frame", "world XYZ"),
    ]:
        parameter = next(p for p in templates[key]["parameters"] if p["name"] == field)
        assert parameter["domain_or_binding"] == expected


def test_historical_labels_are_template_scoped():
    for key, aliases in _LABELS.items():
        template = _formal_templates()[key]
        for old, new in aliases.items():
            for expected, response in ((old, new), (new, old)):
                assert score({"answer": {"label": expected}}, {"label": response}, template)["success"], key
    template = _formal_templates()["P001-T01"]
    assert not score({"answer": {"label": historic.left}}, {"label": "left"}, template)["success"]


def test_frozen_template_replays_without_rewriting_the_receipt():
    template = {**_formal_templates()["C05-T01"], "prompt_template": historic.compare}
    gold = {**contract_reference(template["id"], template=template), "answer": {"label": historic.same}}
    assert score(gold, {"label": "Same"}, template)["success"]
    assert gold["answer"] == {"label": historic.same}
