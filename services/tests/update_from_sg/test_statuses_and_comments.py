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


def _ayon_comment(body, files):
    return {
        "activityId": "activity_1",
        "body": body,
        "activityData": {
            "origin": {"id": "folder_1"},
            "sg_note_id": 5,
            "files": files,
        },
    }


def test_update_comment_from_note_unchanged():
    """ A Note event with nothing new does not rewrite the AYON comment. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "[Bob Smith](user:bob) looks good",
        [{"id": "file_1", "filename": "a.png"}],
    )
    sg_note = {
        "id": 5,
        "content": "looks good",
        "attachments": [{"type": "Attachment", "id": 9, "name": "a.png"}],
    }
    with mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "[Bob Smith](user:bob) looks good",
        )

    update.assert_not_called()


def test_update_comment_from_note_keeps_mentions():
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment("[Bob Smith](user:bob) looks good", [])
    sg_note = {"id": 5, "content": "looks great", "attachments": []}
    with mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "[Bob Smith](user:bob) looks great",
        )

    kwargs = update.call_args.kwargs
    assert kwargs["body"] == "[Bob Smith](user:bob) looks great"
    assert kwargs["data"] == {
        "sg_synced": {
            "body": "[Bob Smith](user:bob) looks great",
            "files": {},
        }
    }


def test_update_comment_records_attachment_ids():
    """ The sync state keeps the Flow Attachment id of each AYON file, so
    the transmitter can later remove exactly that Attachment. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "looks good", [{"id": "file_1", "filename": "a.png"}])
    sg_note = {
        "id": 5,
        "content": "looks good",
        "attachments": [
            {"type": "Attachment", "id": 9, "name": "a.png"},
            {"type": "Attachment", "id": 10, "name": "b.png"},
        ],
    }
    with mock.patch.object(
        utils, "_handle_attachment", return_value="file_2"
    ), mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "looks good",
        )

    kwargs = update.call_args.kwargs
    assert kwargs["file_ids"] == ["file_1", "file_2"]
    assert kwargs["data"]["sg_synced"]["files"] == {
        "file_1": 9, "file_2": 10
    }


def test_update_comment_keeps_recorded_attachment_id():
    """ A Flow-only Attachment with the same name, listed first, does not
    take over the recorded Attachment of an AYON file. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "looks good", [{"id": "file_1", "filename": "x.png"}])
    comment["activityData"]["sg_synced"] = {
        "body": "looks good", "files": {"file_1": 10}
    }
    sg_note = {
        "id": 5,
        "content": "looks good, new version",
        "attachments": [
            {"type": "Attachment", "id": 20, "name": "x.png"},
            {"type": "Attachment", "id": 10, "name": "x.png"},
        ],
    }
    with mock.patch.object(
        utils, "_handle_attachment", return_value="file_2"
    ) as handle_attachment, mock.patch.object(
        utils.ayon_api, "update_activity"
    ) as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "looks good, new version",
        )

    # the Flow-only Attachment is the new file
    assert handle_attachment.call_args.args[1]["id"] == 20
    assert update.call_args.kwargs["data"]["sg_synced"]["files"] == {
        "file_1": 10, "file_2": 20
    }


def test_update_comment_ambiguous_name_records_no_id():
    """ Without a recorded id, a file matching several Attachments of the
    same name gets no Attachment id. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "looks good", [{"id": "file_1", "filename": "x.png"}])
    sg_note = {
        "id": 5,
        "content": "looks good, new version",
        "attachments": [
            {"type": "Attachment", "id": 20, "name": "x.png"},
            {"type": "Attachment", "id": 10, "name": "x.png"},
        ],
    }
    with mock.patch.object(
        utils, "_handle_attachment", return_value="file_2"
    ), mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "looks good, new version",
        )

    files = update.call_args.kwargs["data"]["sg_synced"]["files"]
    assert files["file_1"] is None


def test_update_comment_recorded_attachment_removed():
    """ A file whose recorded Attachment was removed in Flow is dropped,
    not matched to another Attachment with the same name. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "looks good", [{"id": "file_1", "filename": "x.png"}])
    comment["activityData"]["sg_synced"] = {
        "body": "looks good", "files": {"file_1": 10}
    }
    sg_note = {
        "id": 5,
        "content": "looks good",
        "attachments": [{"type": "Attachment", "id": 20, "name": "x.png"}],
    }
    with mock.patch.object(
        utils, "_handle_attachment", return_value="file_2"
    ), mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "looks good",
        )

    kwargs = update.call_args.kwargs
    assert kwargs["file_ids"] == ["file_2"]
    assert kwargs["data"]["sg_synced"]["files"] == {"file_2": 20}


def test_update_comment_from_own_note_keeps_mentions():
    """ A Note made from an AYON comment shows mentions as plain names.
    A change of that Note in Flow (closed, attachment) does not rewrite the
    comment with a second mention. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment("[Bob](user:bob) please check", [])
    sg_note = {"id": 5, "content": "Bob please check", "attachments": []}
    with mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            # what handle_comment builds from the Note's addressings_to
            "[Bob Smith](user:bob) Bob please check",
        )

    update.assert_not_called()


def test_update_comment_unknown_attachment_stays_unknown():
    """ A file recorded without an Attachment id does not take one by name
    later, after the other same-named Attachment was claimed. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment(
        "looks good",
        [
            {"id": "file_1", "filename": "x.png"},
            {"id": "file_2", "filename": "x.png"},
        ],
    )
    comment["activityData"]["sg_synced"] = {
        "body": "looks good", "files": {"file_1": None, "file_2": 10}
    }
    sg_note = {
        "id": 5,
        "content": "looks good, edited",
        "attachments": [
            {"type": "Attachment", "id": 20, "name": "x.png"},
            {"type": "Attachment", "id": 10, "name": "x.png"},
        ],
    }
    with mock.patch.object(
        utils, "_handle_attachment"
    ) as handle_attachment, mock.patch.object(
        utils.ayon_api, "update_activity"
    ) as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "looks good, edited",
        )

    handle_attachment.assert_not_called()
    assert update.call_args.kwargs["data"]["sg_synced"]["files"] == {
        "file_1": None, "file_2": 10
    }


def test_update_comment_from_own_note_adds_new_recipient():
    """ A user added to the Note's recipients in Flow is mentioned in the
    comment, the existing text and mentions stay. """
    parent = mock.MagicMock(id="folder_1")
    comment = _ayon_comment("[Bob](user:bob) please check", [])
    sg_note = {"id": 5, "content": "Bob please check", "attachments": []}
    with mock.patch.object(utils.ayon_api, "update_activity") as update:
        utils._update_comment(
            mock.MagicMock(),
            "test_project",
            parent,
            "folder",
            comment,
            sg_note,
            "[Bob Smith](user:bob) [Ann Lee](user:ann) Bob please check",
        )

    assert update.call_args.kwargs["body"] == (
        "[Ann Lee](user:ann) [Bob](user:bob) please check"
    )
