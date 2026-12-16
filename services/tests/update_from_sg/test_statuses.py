""" Flow to AYON: statuses (#274) and comment updates.
"""
from unittest import mock

import utils


class FakeStatus:
    def __init__(self, short_name, name, scope=("folder", "task")):
        self.short_name = short_name
        self.name = name
        self.scope = list(scope)


class FakeStatuses(list):
    def create(self, name, short_name):
        self.append(FakeStatus(short_name, name))


class FakeProject:
    def __init__(self, statuses):
        self.statuses = FakeStatuses(statuses)
        self.folder_types = []
        self.task_types = []


def test_create_statuses_from_flow():
    """ Flow codes match AYON short names ignoring case, and a status name
    shared by two entity types is created once. """
    project = FakeProject([FakeStatus("RDY", "Ready to start")])
    sg_statuses = {
        "Shot": {"rdy": "Ready to start", "fin": "Final"},
        "Task": {"cmpt": "Final", "fin": "Final"},
    }
    with mock.patch.object(
        utils, "get_sg_project_enabled_entities", return_value=[]
    ), mock.patch.object(
        utils, "get_sg_pipeline_steps", return_value=[]
    ), mock.patch.object(
        utils,
        "get_sg_statuses",
        side_effect=lambda sg_session, entity_type: sg_statuses[entity_type],
    ):
        utils.create_sg_entities_in_ay(
            project, mock.MagicMock(), {"id": 1}, ["Shot", "Task"])

    assert [
        (status.short_name, status.name) for status in project.statuses
    ] == [
        ("RDY", "Ready to start"),
        ("fin", "Final"),
        ("cmpt", "Final (from SG)"),
    ]


def test_status_from_flow_code():
    project = FakeProject([FakeStatus("RDY", "Ready to start")])
    folder = mock.MagicMock(entity_type="folder", status=None)
    sg_ay_dict = {
        "type": "folder",
        "label": None,
        "attribs": {},
        "status": "rdy",
    }

    utils.update_ay_entity_custom_attributes(
        folder,
        sg_ay_dict,
        {"status": "status_list"},
        ay_project=project,
    )

    assert folder.status == "Ready to start"
