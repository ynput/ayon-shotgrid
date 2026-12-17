""" AYON to Flow event cases: names, tags, statuses, asset categories.
"""
from unittest import mock

import pytest
from ayon_api.entity_hub import EntityHub, FolderEntity, TaskEntity

import constants
import utils
from ayon_shotgrid_hub import AyonShotgridHub


class MockStatus:
    def __init__(self, short_name, name):
        self.short_name = short_name
        self.name = name


def _event(topic, new_value, entity_id="entity_id"):
    return {
        "topic": topic,
        "project": "test_project",
        "payload": {"newValue": new_value, "oldValue": None},
        "summary": {"entityId": entity_id, "parentId": None},
        "user": "admin",
    }


def _register(entity_hub, *entities):
    """Make entities resolvable as parents in the mocked entity hub."""
    if not hasattr(entity_hub, "_entities_by_id"):
        entity_hub._entities_by_id = {}
    for entity in entities:
        entity_hub._entities_by_id[entity.id] = entity


@pytest.fixture
def sg_shot_entity(hub_and_project):
    """A Flow shot named 'SH 010' and its AYON folder 'SH_010'."""
    mg = hub_and_project["mg"]
    sg_shot = mg.create("Shot", {
        "project": hub_and_project["project"],
        "code": "SH 010",
        "sg_status_list": "ip",
    })
    shot_entity = FolderEntity(
        "SH_010",
        "Shot",
        parent_id=None,
        label="SH 010",
        entity_hub=hub_and_project["entity_hub"],
        attribs={
            constants.SHOTGRID_ID_ATTRIB: str(sg_shot["id"]),
            constants.SHOTGRID_TYPE_ATTRIB: "Shot",
        },
    )
    return sg_shot, shot_entity


def _react(hub_and_project, entity, event):
    with mock.patch.object(
        EntityHub, "get_or_query_entity_by_id", return_value=entity
    ):
        hub_and_project["hub"].react_to_ayon_event(event)


def _sg_shot(hub_and_project, fields):
    return hub_and_project["mg"].find_one(
        "Shot", [["project", "is", hub_and_project["project"]]], fields)


def test_status_change_keeps_flow_name(hub_and_project, sg_shot_entity):
    """ A status change must not replace the Flow name with the AYON name. """
    _, shot_entity = sg_shot_entity
    _react(
        hub_and_project,
        shot_entity,
        _event("entity.folder.status_changed", "Final"),
    )

    sg_shot = _sg_shot(hub_and_project, ["code", "sg_status_list"])
    assert sg_shot["code"] == "SH 010"
    assert sg_shot["sg_status_list"] == "fin"


def test_rename_sends_name(hub_and_project, sg_shot_entity):
    _, shot_entity = sg_shot_entity
    shot_entity.name = "SH_020"
    _react(
        hub_and_project,
        shot_entity,
        _event("entity.folder.renamed", "SH_020"),
    )

    assert _sg_shot(hub_and_project, ["code"])["code"] == "SH_020"


def test_label_removed_uses_name(hub_and_project, sg_shot_entity):
    _, shot_entity = sg_shot_entity
    _react(
        hub_and_project,
        shot_entity,
        _event("entity.folder.label_changed", None),
    )

    assert _sg_shot(hub_and_project, ["code"])["code"] == "SH_010"


def test_status_short_name_case(hub_and_project, sg_shot_entity):
    """ AYON 'FIN' and Flow 'fin' are the same status (#274). """
    _, shot_entity = sg_shot_entity
    entity_hub = hub_and_project["entity_hub"]
    project_entity = type(entity_hub._project_entity)()
    project_entity.statuses = [MockStatus("FIN", "Final")]
    entity_hub._project_entity = project_entity

    _react(
        hub_and_project,
        shot_entity,
        _event("entity.folder.status_changed", "Final"),
    )

    assert _sg_shot(hub_and_project, ["sg_status_list"]) == {
        "type": "Shot", "id": 1, "sg_status_list": "fin"
    }


def test_existing_tag_with_capitals(hub_and_project, sg_shot_entity):
    mg = hub_and_project["mg"]
    hero_tag = mg.create("Tag", {"name": "Hero"})
    _, shot_entity = sg_shot_entity

    _react(
        hub_and_project,
        shot_entity,
        _event("entity.folder.tags_changed", ["Hero"]),
    )

    sg_shot = _sg_shot(hub_and_project, ["tags"])
    assert [tag["id"] for tag in sg_shot["tags"]] == [hero_tag["id"]]
    assert len(mg.find("Tag", [])) == 1


def test_attrib_change_with_unmapped_first_key(
    hub_and_project, sg_shot_entity
):
    """ Mapped attributes are synced even after an unmapped one. """
    _, shot_entity = sg_shot_entity
    hub_and_project["hub"].custom_attribs_map["resolutionWidth"] = (
        "resolution_width"
    )
    # no child folders or tasks inherit the attribute
    with mock.patch("ayon_api.get_tasks", return_value=[]), \
         mock.patch("ayon_api.get_folders", return_value=[]):
        _react(
            hub_and_project,
            shot_entity,
            _event(
                "entity.folder.attrib_changed",
                {"fps": 25.0, "resolutionWidth": 2048},
            ),
        )

    sg_shot = _sg_shot(hub_and_project, ["sg_resolution_width"])
    assert sg_shot["sg_resolution_width"] == 2048


def test_task_attrib_reset_to_inherit(hub_and_project):
    mg = hub_and_project["mg"]
    project = hub_and_project["project"]
    sg_shot = mg.create("Shot", {"project": project, "code": "sh010"})
    step = mg.create("Step", {"code": "edit", "entity_type": "Shot"})
    sg_task = mg.create("Task", {
        "project": project,
        "entity": sg_shot,
        "step": step,
        "content": "edit",
        "sg_resolution_width": 1000,
    })
    task_entity = TaskEntity(
        "edit",
        "edit",
        folder_id="folder_id",
        entity_hub=hub_and_project["entity_hub"],
        attribs={
            constants.SHOTGRID_ID_ATTRIB: str(sg_task["id"]),
            constants.SHOTGRID_TYPE_ATTRIB: "Task",
        },
    )
    hub_and_project["hub"].custom_attribs_map["resolutionWidth"] = (
        "resolution_width"
    )

    with mock.patch(
        "ayon_api.get_task_by_id",
        return_value={"attrib": {"resolutionWidth": 1920}},
    ) as get_task, mock.patch(
        "ayon_api.get_folder_by_id"
    ) as get_folder:
        _react(
            hub_and_project,
            task_entity,
            _event("entity.task.attrib_changed", {"resolutionWidth": None}),
        )

    get_task.assert_called_once()
    get_folder.assert_not_called()
    sg_task = mg.find_one(
        "Task", [["id", "is", sg_task["id"]]], ["sg_resolution_width"])
    assert sg_task["sg_resolution_width"] == 1920


@pytest.mark.parametrize(
    "name, label, expected",
    [
        ("matte_painting", "Matte Painting", "Matte Painting"),
        ("matte_painting", "matte painting", "Matte Painting"),
        # the AYON UI fills the label with the folder name
        ("character", "character", "Character"),
        ("fx", "FX", "FX"),
        ("prop", None, "Prop"),
        ("PROP", "", "Prop"),
        ("creature", "Creature", None),
    ],
)
def test_create_asset_under_asset_category(
    hub_and_project, name, label, expected
):
    """ #250: an Asset in an AssetCategory folder is created in Flow with the
    category as its asset type, whatever the case of its label or name. """
    entity_hub = hub_and_project["entity_hub"]
    project_entity = hub_and_project["project_entity"]
    category = FolderEntity(
        name,
        "AssetCategory",
        parent_id=project_entity.id,
        label=label,
        entity_hub=entity_hub,
        attribs={
            constants.SHOTGRID_ID_ATTRIB: name,
            constants.SHOTGRID_TYPE_ATTRIB: "AssetCategory",
        },
    )
    asset = FolderEntity(
        "sky", "Asset", parent_id=category.id, entity_hub=entity_hub)
    _register(entity_hub, project_entity, category, asset)

    with mock.patch.object(
        utils, "get_sg_entity_parent_field", return_value="project"
    ):
        _react(
            hub_and_project,
            asset,
            _event("entity.folder.created", None, entity_id=asset.id),
        )

    sg_asset = hub_and_project["mg"].find_one(
        "Asset",
        [["project", "is", hub_and_project["project"]]],
        ["code", "sg_asset_type", constants.CUST_FIELD_CODE_ID],
    )
    assert sg_asset["code"] == "sky"
    assert sg_asset["sg_asset_type"] == expected
    assert asset.attribs[constants.SHOTGRID_ID_ATTRIB] == sg_asset["id"]


def test_create_asset_category(hub_and_project):
    """ An AssetCategory has no Flow entity, it only gets its Flow link. """
    entity_hub = hub_and_project["entity_hub"]
    project_entity = hub_and_project["project_entity"]
    category = FolderEntity(
        "Character",
        "AssetCategory",
        parent_id=project_entity.id,
        entity_hub=entity_hub,
    )
    _register(entity_hub, project_entity, category)

    with mock.patch.object(
        hub_and_project["mg"], "create"
    ) as sg_create, mock.patch.object(
        utils, "get_sg_entity_parent_field", return_value="project"
    ):
        _react(
            hub_and_project,
            category,
            _event("entity.folder.created", None, entity_id=category.id),
        )

    sg_create.assert_not_called()
    assert category.attribs[constants.SHOTGRID_ID_ATTRIB] == "character"
    assert category.attribs[constants.SHOTGRID_TYPE_ATTRIB] == "AssetCategory"


@pytest.mark.parametrize(
    "topic, new_value",
    [
        ("entity.folder.label_changed", "Characters"),
        ("entity.folder.status_changed", "Final"),
    ],
)
def test_update_asset_category(hub_and_project, topic, new_value):
    """ An AssetCategory has no Flow entity, its changes are not pushed. """
    category = FolderEntity(
        "character",
        "AssetCategory",
        parent_id=None,
        entity_hub=hub_and_project["entity_hub"],
        attribs={
            constants.SHOTGRID_ID_ATTRIB: "character",
            constants.SHOTGRID_TYPE_ATTRIB: "AssetCategory",
        },
    )

    with mock.patch.object(hub_and_project["mg"], "update") as sg_update:
        _react(hub_and_project, category, _event(topic, new_value))

    sg_update.assert_not_called()


def test_create_asset_at_project_root(hub_and_project):
    """ An Asset right under the project gets no asset type. """
    entity_hub = hub_and_project["entity_hub"]
    asset = FolderEntity(
        "sky", "Asset", parent_id=None, entity_hub=entity_hub)
    project_entity = mock.MagicMock(entity_type="project")
    project_entity.attribs = hub_and_project["project_entity"].attribs
    project_entity.parent = None

    with mock.patch.object(
        utils, "get_sg_entity_parent_field", return_value="project"
    ), mock.patch.object(
        FolderEntity, "parent", new_callable=mock.PropertyMock,
        return_value=project_entity,
    ):
        _react(
            hub_and_project,
            asset,
            _event("entity.folder.created", None, entity_id=asset.id),
        )

    sg_asset = hub_and_project["mg"].find_one(
        "Asset",
        [["project", "is", hub_and_project["project"]]],
        ["sg_asset_type"],
    )
    assert sg_asset["sg_asset_type"] is None


def test_remove_asset_category(hub_and_project):
    """ AssetCategory folders have no Flow entity, deleting one is a no-op. """
    event = _event("entity.folder.deleted", None)
    event["payload"] = {
        "entityData": {
            "id": "category_id",
            "name": "character",
            "path": "/character",
            "folderType": "AssetCategory",
            "attrib": {
                constants.SHOTGRID_ID_ATTRIB: "character",
                constants.SHOTGRID_TYPE_ATTRIB: "AssetCategory",
            },
        }
    }
    with mock.patch.object(
        hub_and_project["mg"], "delete"
    ) as sg_delete:
        hub_and_project["hub"].react_to_ayon_event(event)

    sg_delete.assert_not_called()


def test_custom_attribs_map_per_hub(mockgun_project):
    """ Hubs of different projects keep their own attribute mappings. """
    mg, _ = mockgun_project
    hub_a = AyonShotgridHub(
        mg, "project_a", "a", custom_attribs_map={"fps": "sg_fps"})
    hub_b = AyonShotgridHub(mg, "project_b", "b")

    assert "fps" in hub_a.custom_attribs_map
    assert "fps" not in hub_b.custom_attribs_map
    assert hub_b.custom_attribs_map["status"] == "status_list"


def test_hub_raises_when_ayon_unreachable(mockgun_project):
    """ Only a missing project is "not found"; an outage must fail the event
    so it is retried, not be reported as processed. """
    mg, _ = mockgun_project
    with mock.patch("ayon_shotgrid_hub.EntityHub") as entity_hub_cls:
        type(entity_hub_cls.return_value).project_entity = mock.PropertyMock(
            side_effect=ConnectionError("AYON is restarting"))
        with pytest.raises(ConnectionError):
            AyonShotgridHub(mg, "test_project", "test")


def test_failed_flow_update_fails_event(hub_and_project, sg_shot_entity):
    """ A Flow write error fails the event so it is retried. """
    _, shot_entity = sg_shot_entity
    with mock.patch.object(
        hub_and_project["mg"],
        "update",
        side_effect=ConnectionError("Flow unreachable"),
    ):
        with pytest.raises(ConnectionError):
            _react(
                hub_and_project,
                shot_entity,
                _event("entity.folder.status_changed", "Final"),
            )


def test_failed_inherited_update_fails_event(hub_and_project, sg_shot_entity):
    """ Children inheriting a changed attribute must not stay stale. """
    _, shot_entity = sg_shot_entity
    hub_and_project["hub"].custom_attribs_map["resolutionWidth"] = (
        "resolution_width"
    )
    with mock.patch(
        "ayon_shotgrid_hub.update_from_ayon._update_sg_inherited_children",
        side_effect=ConnectionError("Flow unreachable"),
    ):
        with pytest.raises(ConnectionError):
            _react(
                hub_and_project,
                shot_entity,
                _event(
                    "entity.folder.attrib_changed", {"resolutionWidth": 2048}
                ),
            )
