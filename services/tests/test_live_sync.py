""" Sync checks against a live AYON server, with Flow mocked by mockgun.
"""
import datetime
import importlib
import os
import sys
import uuid
from unittest import mock

import pytest

import ayon_api
from ayon_api.entity_hub import EntityHub

from pytest_ayon.plugin import empty_project  # noqa: F401

from ayon_shotgrid_hub import AyonShotgridHub
import constants

from . import helpers


_services_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_transmitter_path = os.path.join(_services_dir, "transmitter")
if _transmitter_path not in sys.path:
    sys.path.insert(0, _transmitter_path)
transmitter = importlib.import_module("transmitter.transmitter")

live_only = pytest.mark.skipif(
    helpers.IS_GITHUB_ACTIONS, reason="Needs a live AYON server."
)


def _linked_shot(project_info, mg):
    """A Flow project with a shot, and the AYON folder linked to it."""
    sg_project = mg.create("Project", {
        "code": project_info.project_code,
        "name": project_info.project_name,
        "sg_ayon_auto_sync": True,
    })
    sg_shot = mg.create("Shot", {"project": sg_project, "code": "sh010"})

    entity_hub = EntityHub(project_info.project_name)
    folder = entity_hub.add_new_folder(
        folder_type="Shot",
        name="sh010",
        attribs={
            constants.SHOTGRID_ID_ATTRIB: str(sg_shot["id"]),
            constants.SHOTGRID_TYPE_ATTRIB: "Shot",
        },
    )
    entity_hub.commit_changes()

    hub = AyonShotgridHub(
        mg,
        project_info.project_name,
        project_info.project_code,
        sg_project_code_field="code",
        sg_enabled_entities=helpers.ENABLED_ENTITIES.keys(),
    )
    return hub, sg_shot, folder.id


class SyncWrites:
    """Counts the writes one comment sync cycle makes on both sides."""

    def __init__(self, mg):
        self._mg = mg
        self.flow = []
        self.ayon = []

    def __enter__(self):
        real_update_activity = ayon_api.update_activity

        def update_activity(*args, **kwargs):
            self.ayon.append(args)
            return real_update_activity(*args, **kwargs)

        self._patches = [
            mock.patch.object(
                self._mg, name, wraps=getattr(self._mg, name))
            for name in ("create", "update", "delete")
        ]
        self._patches.append(
            mock.patch("ayon_api.update_activity", side_effect=update_activity)
        )
        self._mocks = [patch.start() for patch in self._patches]
        return self

    def __exit__(self, *args):
        for patch in self._patches:
            patch.stop()
        for flow_mock in self._mocks[:3]:
            self.flow.extend(flow_mock.mock_calls)


@live_only
def test_comment_sync_cycles(empty_project, mockgun_project):  # noqa: F811
    """ #173: the second sync cycle writes nothing, on either side. """
    mg, _ = mockgun_project
    project_name = empty_project.project_name
    hub, sg_shot, folder_id = _linked_shot(empty_project, mg)
    since = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(minutes=5)
    )
    activity_id = ayon_api.create_activity(
        project_name,
        folder_id,
        "folder",
        "comment",
        body="[Admin](user:admin) please check [the brief](https://x.y/z)",
    )

    with SyncWrites(mg) as writes:
        assert hub.sync_comments(since) == 1
    assert len(writes.flow) == 1
    note = mg.find_one(
        "Note", [], ["content", "note_links", constants.CUST_FIELD_CODE_ID])
    assert note["content"] == "Admin please check [the brief](https://x.y/z)"
    assert note["note_links"] == [{"type": "Shot", "id": sg_shot["id"]}]
    assert note[constants.CUST_FIELD_CODE_ID] == activity_id

    activity = ayon_api.get_activity_by_id(project_name, activity_id)
    assert activity["activityData"]["sg_note_id"] == note["id"]
    assert activity["activityData"]["sg_synced"]["body"] == activity["body"]

    with SyncWrites(mg) as writes:
        assert hub.sync_comments(since) == 0
    assert (writes.flow, writes.ayon) == ([], [])

    ayon_api.update_activity(
        project_name, activity_id, body="[Admin](user:admin) v2 please")
    with SyncWrites(mg) as writes:
        assert hub.sync_comments(since) == 1
    assert len(writes.flow) == 1
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "Admin v2 please"

    with SyncWrites(mg) as writes:
        assert hub.sync_comments(since) == 0
    assert (writes.flow, writes.ayon) == ([], [])


@live_only
def test_transmitter_sees_renames(empty_project, mockgun_project):  # noqa: F811
    """ A cached hub sends the current name after two renames. """
    mg, _ = mockgun_project
    project_name = empty_project.project_name
    hub, sg_shot, folder_id = _linked_shot(empty_project, mg)

    trans = transmitter.ShotgridTransmitter.__new__(
        transmitter.ShotgridTransmitter)
    trans._cached_hubs = {project_name: (hub, transmitter.time.monotonic())}

    for new_name in ("sh020", "sh030"):
        ayon_api.update_folder(project_name, folder_id, name=new_name)
        trans._get_hub(project_name).react_to_ayon_event({
            "topic": "entity.folder.renamed",
            "project": project_name,
            "payload": {"newValue": new_name},
            "summary": {"entityId": folder_id, "parentId": None},
            "user": "admin",
        })
        sg_code = mg.find_one(
            "Shot", [["id", "is", sg_shot["id"]]], ["code"])["code"]
        assert sg_code == new_name


@live_only
def test_create_project_missing_in_ayon(mockgun_project):
    """ A Flow project without AYON project is created in AYON. """
    mg, _ = mockgun_project
    project_name = f"flowsync_{uuid.uuid4().hex[:8]}"
    mg.create("Project", {"name": project_name, "code": "fsm"})

    hub = AyonShotgridHub(mg, project_name, "fsm", sg_project_code_field="code")
    assert hub.entity_hub is None
    assert hub.sg_project is not None

    try:
        with mock.patch.object(hub, "create_sg_attributes"):
            hub.create_project()
        assert ayon_api.get_project(project_name)["code"] == "fsm"
    finally:
        if ayon_api.get_project(project_name):
            ayon_api.delete_project(project_name)


@live_only
def test_create_project_missing_in_flow(empty_project, mockgun_project):  # noqa: F811
    """ An AYON project without Flow project is created in Flow. """
    mg, _ = mockgun_project
    project_name = empty_project.project_name

    hub = AyonShotgridHub(
        mg,
        project_name,
        empty_project.project_code,
        sg_project_code_field="code",
    )
    assert hub.entity_hub is not None
    assert hub.sg_project is None

    with mock.patch.object(hub, "create_sg_attributes"):
        hub.create_project()

    sg_project = mg.find_one("Project", [["name", "is", project_name]])
    assert sg_project
    project = ayon_api.get_project(project_name)
    assert project["attrib"][constants.SHOTGRID_ID_ATTRIB] == str(
        sg_project["id"])


@live_only
def test_comment_attachment_live(empty_project, mockgun_project, tmp_path):  # noqa: F811
    """ A real AYON comment file reaches the Note, its Attachment id is
    recorded, and removing the file in AYON removes that Attachment. """
    mg, _ = mockgun_project
    project_name = empty_project.project_name
    hub, _, folder_id = _linked_shot(empty_project, mg)
    since = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(minutes=5)
    )
    image = tmp_path / "preview.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    response = ayon_api.upload_file(
        f"projects/{project_name}/files",
        str(image),
        request_type=ayon_api.RequestTypes.post,
        headers={"Content-Type": "image/png", "x-file-name": "preview.png"},
    )
    file_id = response.json()["id"]
    activity_id = ayon_api.create_activity(
        project_name, folder_id, "folder", "comment",
        body="see attached", file_ids=[file_id],
    )

    uploaded = []

    def upload(entity_type, entity_id, path, **kwargs):
        with open(path, "rb") as stream:
            uploaded.append(stream.read())
        return 777

    with mock.patch.object(mg, "upload", side_effect=upload, create=True):
        assert hub.sync_comments(since) == 1
        # the downloaded AYON file is what got uploaded
        assert uploaded == [image.read_bytes()]
        activity = ayon_api.get_activity_by_id(project_name, activity_id)
        assert activity["activityData"]["sg_synced"]["files"] == {
            file_id: 777
        }

        with SyncWrites(mg) as writes:
            assert hub.sync_comments(since) == 0
        assert (writes.flow, writes.ayon) == ([], [])

    ayon_api.update_activity(project_name, activity_id, file_ids=[])
    real_find_one = mg.find_one

    def find_one(entity_type, *args, **kwargs):
        entity = real_find_one(entity_type, *args, **kwargs)
        if entity_type == "Note" and entity:
            entity["attachments"] = [
                {"type": "Attachment", "id": 777, "name": "preview.png"},
                {"type": "Attachment", "id": 778, "name": "preview.png"},
            ]
        return entity

    with mock.patch.object(mg, "find_one", side_effect=find_one), \
         mock.patch.object(mg, "delete") as sg_delete:
        hub.sync_comments(since)

    sg_delete.assert_called_once_with("Attachment", 777)
    activity = ayon_api.get_activity_by_id(project_name, activity_id)
    assert activity["activityData"]["sg_synced"]["files"] == {}
