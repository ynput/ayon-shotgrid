""" AYON comments to Flow Notes.
"""
import copy
import datetime
from unittest import mock

import pytest

import constants
from ayon_shotgrid_hub import AyonShotgridHub


ACTIVITY_ID = "activity_1"
FOLDER_ID = "folder_1"


@pytest.fixture
def comment_hub(mockgun_project):
    mg, sg_project = mockgun_project
    hub = AyonShotgridHub(mg, "test_project", "test")
    hub._sg_project = sg_project
    sg_shot = mg.create("Shot", {"project": sg_project, "code": "sh010"})
    return hub, mg, sg_shot


class FakeActivities:
    """Stands in for the AYON activities of one project."""

    def __init__(self, activities):
        self.activities = activities
        self.updates = []
        self.sent_keys = set()

    def get_activities(self, *args, **kwargs):
        return copy.deepcopy(self.activities)

    def update_activity(self, project_name, activity_id, data=None, **kw):
        self.updates.append(activity_id)
        self.sent_keys.update(data or {})
        for activity in self.activities:
            if activity["activityId"] == activity_id:
                # the server merges the sent keys into the comment data
                activity["activityData"].update(copy.deepcopy(data))


def _comment(body, data=None, activity_id=ACTIVITY_ID):
    return {
        "activityId": activity_id,
        "activityType": "comment",
        "body": body,
        "entityId": FOLDER_ID,
        "entityType": "folder",
        "author": {"name": "jane"},
        "activityData": data or {},
    }


def _sync(hub, mg, fake, entity_dicts):
    """Run one comment sync cycle, return the Flow writes it made."""
    with mock.patch(
        "ayon_api.get_activities", side_effect=fake.get_activities
    ), mock.patch(
        "ayon_api.update_activity", side_effect=fake.update_activity
    ), mock.patch.object(
        hub, "_get_entity_dicts_for_activities", return_value=entity_dicts
    ), mock.patch(
        "ayon_shotgrid_hub.get_sg_user_id",
        side_effect=lambda name: {"jane": -1, "bob": 42}.get(name, -1),
    ), mock.patch.object(
        mg, "update", wraps=mg.update
    ) as sg_update, mock.patch.object(
        mg, "create", wraps=mg.create
    ) as sg_create, mock.patch.object(
        mg, "delete", wraps=mg.delete
    ) as sg_delete:
        synced = hub.sync_comments(datetime.datetime(2026, 12, 1))
    writes = sg_update.mock_calls + sg_create.mock_calls + sg_delete.mock_calls
    return synced, writes


def _folder(sg_shot):
    return {
        FOLDER_ID: {
            "id": FOLDER_ID,
            "attrib": {
                constants.SHOTGRID_ID_ATTRIB: str(sg_shot["id"]),
                constants.SHOTGRID_TYPE_ATTRIB: "Shot",
            },
        }
    }


def test_mentions_become_plain_names(comment_hub):
    hub, _, _ = comment_hub
    content = (
        "[@Bob](user:bob) and [@Jane](user:jane), see "
        "[the brief](https://example.com/brief) [@Bob](user:bob)"
    )
    with mock.patch(
        "ayon_shotgrid_hub.get_sg_user_id",
        side_effect=lambda name: {"jane": -1, "bob": 42}[name],
    ):
        addressings_to, cleaned = hub._get_addressings_to(content, {})

    # jane is not synced to Flow (-1), bob only once
    assert addressings_to == [{"type": "HumanUser", "id": 42}]
    assert cleaned == (
        "@Bob and @Jane, see [the brief](https://example.com/brief) @Bob"
    )


def test_comment_sync_does_not_repeat(comment_hub):
    """ #173: a synced comment is not pushed again, and the Note keeps the
    cleaned text. """
    hub, mg, sg_shot = comment_hub
    entity_dicts = _folder(sg_shot)
    fake = FakeActivities([_comment("[@Bob](user:bob) please check")])

    synced, writes = _sync(hub, mg, fake, entity_dicts)
    assert synced == 1
    # only the keys owned by the sync are sent, the rest is not overwritten
    assert fake.sent_keys == {"sg_note_id", "sg_synced"}
    note = mg.find_one(
        "Note", [], ["content", "addressings_to", constants.CUST_FIELD_CODE_ID])
    assert note["content"] == "@Bob please check"
    assert note[constants.CUST_FIELD_CODE_ID] == ACTIVITY_ID
    assert [user["id"] for user in note["addressings_to"]] == [42]

    # The sync updated the comment data, so AYON reports it changed again.
    fake.updates.clear()
    synced, writes = _sync(hub, mg, fake, entity_dicts)
    assert (synced, writes, fake.updates) == (0, [], [])

    # An edit in AYON is pushed once.
    fake.activities[0]["body"] = "[@Bob](user:bob) please check v2"
    synced, writes = _sync(hub, mg, fake, entity_dicts)
    assert synced == 1
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "@Bob please check v2"

    fake.updates.clear()
    synced, writes = _sync(hub, mg, fake, entity_dicts)
    assert (synced, writes, fake.updates) == (0, [], [])


def test_comment_from_flow_is_not_pushed_back(comment_hub):
    """ A comment made from a Note keeps the Note as it is. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "looks good",
        constants.CUST_FIELD_CODE_ID: ACTIVITY_ID,
    })
    body = "[Bob Smith](user:bob) looks good"
    fake = FakeActivities([_comment(body, {
        "sg_note_id": note["id"],
        "sg_synced": {"body": body, "files": {}},
    })])

    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [])


def test_comment_linked_before_sync_state(comment_hub):
    """ Comments synced by older versions are taken as they are. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "looks good",
        constants.CUST_FIELD_CODE_ID: ACTIVITY_ID,
    })
    fake = FakeActivities([_comment(
        "[Bob Smith](user:bob) looks good", {"sg_note_id": note["id"]})])

    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [ACTIVITY_ID])
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "looks good"

    fake.updates.clear()
    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [])


def test_comment_linked_to_other_note(comment_hub):
    """ Never overwrite a Note that belongs to another comment (older
    versions stored Reply ids as Note ids). """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "someone else's note",
        constants.CUST_FIELD_CODE_ID: "other_activity",
    })
    fake = FakeActivities([_comment("my comment", {
        "sg_note_id": note["id"],
        "sg_synced": {"body": "older text", "files": {}},
    })])

    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes) == (0, [])
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "someone else's note"


def test_comment_from_reply_skipped(comment_hub):
    hub, mg, sg_shot = comment_hub
    fake = FakeActivities([_comment("> quote\n\nreply", {
        "sg_note_id": 12, "sg_note_type": "Reply"
    })])

    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes) == (0, [])


def test_removed_attachment_only(comment_hub):
    """ Only the Attachment of a file removed in AYON is removed from the
    Note: not files AYON never had (a failed download), not a Flow-only
    Attachment with the same name. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "see files",
        constants.CUST_FIELD_CODE_ID: ACTIVITY_ID,
    })
    attachments = [
        {"type": "Attachment", "id": 1, "name": "a.png"},
        {"type": "Attachment", "id": 2, "name": "b.png"},
        {"type": "Attachment", "id": 3, "name": "never_in_ayon.png"},
        {"type": "Attachment", "id": 4, "name": "b.png"},
    ]
    fake = FakeActivities([_comment("see files", {
        "sg_note_id": note["id"],
        "files": [{"id": "file_a", "filename": "a.png"}],
        "sg_synced": {
            "body": "see files",
            "files": {"file_a": 1, "file_b": 2},
        },
    })])

    real_find_one = mg.find_one

    def find_one(entity_type, *args, **kwargs):
        sg_note = real_find_one(entity_type, *args, **kwargs)
        if entity_type == "Note" and sg_note:
            sg_note["attachments"] = attachments
        return sg_note

    with mock.patch.object(mg, "find_one", side_effect=find_one), \
         mock.patch.object(mg, "delete") as sg_delete:
        _sync(hub, mg, fake, _folder(sg_shot))

    sg_delete.assert_called_once_with("Attachment", 2)


def test_failing_comment_does_not_stop_others(comment_hub):
    """ The other comments are synced, then the run reports the failure so
    the failed comment is tried again. """
    hub, mg, sg_shot = comment_hub
    fake = FakeActivities([
        _comment("broken", activity_id="broken"),
        _comment("fine", activity_id="fine"),
    ])
    real_create = hub._create_sg_note

    def create_note(project_name, entity_dict, activity, *args, **kwargs):
        if activity["activityId"] == "broken":
            raise RuntimeError("Flow rejected the Note")
        return real_create(
            project_name, entity_dict, activity, *args, **kwargs)

    with mock.patch.object(hub, "_create_sg_note", side_effect=create_note):
        with pytest.raises(RuntimeError, match="1 of 2 comments"):
            _sync(hub, mg, fake, _folder(sg_shot))

    assert [note["content"] for note in mg.find("Note", [], ["content"])] == [
        "fine"
    ]


def test_legacy_link_to_unowned_note(comment_hub):
    """ An old link to a Note that does not name the comment as its own
    (a Reply id stored as Note id) is never written through. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "unrelated note",
    })
    fake = FakeActivities([
        _comment("> quote\n\nreply", {"sg_note_id": note["id"]})
    ])

    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [])

    fake.activities[0]["body"] = "> quote\n\nedited reply"
    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [])
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "unrelated note"


def test_invalid_note_id(comment_hub):
    hub, mg, sg_shot = comment_hub
    fake = FakeActivities([
        _comment("bad link", {"sg_note_id": "not a number"}, "bad"),
        _comment("new comment", activity_id="new"),
    ])

    synced, _ = _sync(hub, mg, fake, _folder(sg_shot))
    assert synced == 1


def test_failed_upload_retried(comment_hub, tmp_path):
    """ Files are recorded once uploaded, a failed upload is retried on
    the next run without creating another Note. """
    hub, mg, sg_shot = comment_hub
    # two files can share a name (annotations of different frames)
    files = [
        {"id": "file_a", "filename": "frame_1/preview.png"},
        {"id": "file_b", "filename": "frame_2/preview.png"},
    ]
    fake = FakeActivities([_comment("see files", {"files": files})])

    def download(project_name, file_id, filepath, **kwargs):
        with open(filepath, "w") as stream:
            stream.write(file_id)

    uploads = []
    attachment_ids = {"file_a": 101, "file_b": 102}

    def upload(entity_type, entity_id, path, **kwargs):
        with open(path) as stream:
            file_id = stream.read()
        if file_id == "file_b" and "failed" not in uploads:
            uploads.append("failed")
            raise ConnectionError("Flow upload failed")
        uploads.append(file_id)
        return attachment_ids[file_id]

    with mock.patch(
        "ayon_api.download_project_file", side_effect=download
    ), mock.patch.object(mg, "upload", side_effect=upload, create=True):
        with pytest.raises(RuntimeError):
            _sync(hub, mg, fake, _folder(sg_shot))
        assert fake.activities[0]["activityData"]["sg_synced"] == {
            "body": "see files", "files": {"file_a": 101}
        }

        synced, _ = _sync(hub, mg, fake, _folder(sg_shot))
        assert synced == 1

        synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
        assert (synced, writes) == (0, [])

    assert uploads == ["file_a", "failed", "file_b"]
    assert len(mg.find("Note", [])) == 1
    assert fake.activities[0]["activityData"]["sg_synced"]["files"] == {
        "file_a": 101, "file_b": 102
    }


def test_note_created_before_failed_link(comment_hub):
    """ A Note created by a run that failed before linking it is reused,
    not created again. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "please check",
        constants.CUST_FIELD_CODE_ID: ACTIVITY_ID,
    })
    fake = FakeActivities([_comment("please check")])

    synced, _ = _sync(hub, mg, fake, _folder(sg_shot))
    assert synced == 1
    assert len(mg.find("Note", [])) == 1
    assert fake.activities[0]["activityData"]["sg_note_id"] == note["id"]

    # The Note already has the text: nothing is pushed, the state is set.
    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes) == (0, [])

    fake.updates.clear()
    synced, writes = _sync(hub, mg, fake, _folder(sg_shot))
    assert (synced, writes, fake.updates) == (0, [], [])


def test_note_created_before_failed_link_then_edited(comment_hub):
    """ The comment was edited before the retry: the reused Note gets the
    new text. """
    hub, mg, sg_shot = comment_hub
    note = mg.create("Note", {
        "project": hub.sg_project,
        "content": "please check",
        constants.CUST_FIELD_CODE_ID: ACTIVITY_ID,
    })
    fake = FakeActivities([_comment("please check v2")])

    _sync(hub, mg, fake, _folder(sg_shot))
    synced, _ = _sync(hub, mg, fake, _folder(sg_shot))
    assert synced == 1
    note = mg.find_one("Note", [["id", "is", note["id"]]], ["content"])
    assert note["content"] == "please check v2"


def test_comment_on_unsynced_entity(comment_hub):
    """ A comment on an entity with no Flow counterpart is skipped. """
    hub, mg, _ = comment_hub
    fake = FakeActivities([_comment("on a product")])

    synced, writes = _sync(hub, mg, fake, {})
    assert (synced, writes) == (0, [])
