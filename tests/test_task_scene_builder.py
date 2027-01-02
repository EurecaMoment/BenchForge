"""Code-authoring API preserves one stable identity for scene and object construction."""
import json

import pytest

from capabilities.scene_authoring.task_scene_builder import SceneProgramBuilder


def test_builder_emits_pbr_scene_and_object_ids_from_one_pass(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    builder = SceneProgramBuilder("small_room", "Small room")
    wood = builder.add_material("oak", "Oak", base_color=[0.42, 0.24, 0.12],
                                roughness=0.76, metallic=0.0)
    floor = builder.add_box("Oak floor", object_id="floor", size=[4, 4, 0.1], xy=[0, 0],
                            appearance={"roughness": 0.76, "metallic": 0.0}, material_id=wood,
                            metadata={"reference_description": "wide warm brown plank floor"})
    table = builder.add_composite(
        "Coffee table", object_id="coffee_table", size=[1.2, 0.7, 0.45], xy=[0, 0],
        support=floor, base_z=0.1, parts=[
            {"shape": "box", "size": [1.2, 0.7, 0.08], "offset": [0, 0, 0.37],
             "material_id": wood},
            {"shape": "cylinder", "size": [0.08, 0.08, 0.37], "offset": [-0.5, -0.25, 0.15],
             "material_id": wood},
        ],
    )
    camera = builder.add_camera(position=[3, -4, 2.2], target=[0, 0, 0.7], camera_id="hero")
    builder.add_light("ceiling", "area", position=[0, 0, 3], size=[2, 2], intensity=1.0)
    path = builder.save()

    program = json.loads(open(path, encoding="utf-8").read())
    assert [row["id"] for row in program["objects"]] == [floor, table]
    assert program["cameras"][0]["id"] == camera
    assert program["objects"][1]["support"] == floor
    assert program["materials"][0]["id"] == wood
    assert "renderer" not in program.get("render_environment", {})


def test_builder_rejects_duplicate_ids_and_invalid_output_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    builder = SceneProgramBuilder("room", "Room")
    builder.add_box("Table", object_id="table", size=[1, 1, 1], xy=[0, 0])
    with pytest.raises(ValueError, match="duplicate scene ID"):
        builder.add_box("Another table", object_id="table", size=[1, 1, 1], xy=[0, 0])
    with pytest.raises(ValueError, match="relative .json"):
        builder.save("../outside.json")


def test_detailed_surface_requirements_are_independent_of_generator():
    from capabilities.scene_authoring.task_scene_builder import requires_detailed_surface

    assert not requires_detailed_surface({'id': 'chair_1', 'label': 'dining chair'})
    assert not requires_detailed_surface({'id': 'seat_1', 'label': 'Armchair'})
    assert not requires_detailed_surface({'id': 'sofa_1', 'label': 'sofa'})
    assert requires_detailed_surface({'id': 'tree_1', 'label': 'courtyard tree'})
    assert not requires_detailed_surface({'id': 'table_1', 'label': 'coffee table'})
    assert not requires_detailed_surface({'id': 'cabinet_1', 'label': 'storage cabinet'})
    assert not requires_detailed_surface({'id': 'side_table', 'label': 'Small round table (east of the armchair)'})
    assert not requires_detailed_surface({'id': 'armchair', 'label': 'Single armchair (facing northeast)'})
