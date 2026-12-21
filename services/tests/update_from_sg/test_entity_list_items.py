""" Flow playlist to AYON entity list: item sync.

Adding or removing versions in a Flow playlist should only add or remove
the matching AYON list items. Items that stay must not be recreated, so
their id and data (for example a review section) are kept.
"""
from unittest import mock

from ayon_shotgrid_hub import update_from_shotgrid


PROJECT = "test_project"
LIST_ID = "list1"
ENDPOINT = f"/projects/{PROJECT}/lists/{LIST_ID}/items"


def _item(item_id, entity_id):
    return {
        "id": item_id,
        "entityId": entity_id,
        "data": {"section": "s1"},
    }


def _sync(current_items, version_ids):
    with mock.patch.object(
        update_from_shotgrid.ayon_api,
        "get_entity_list_rest",
        return_value={"items": current_items},
    ), mock.patch.object(
        update_from_shotgrid.ayon_api, "raw_patch"
    ) as raw_patch:
        update_from_shotgrid.sync_ay_entity_list_items(
            PROJECT, LIST_ID, version_ids
        )
    return raw_patch


def test_add_version_keeps_existing_items():
    raw_patch = _sync(
        [_item("i1", "v1"), _item("i2", "v2")],
        ["v1", "v2", "v3"],
    )
    raw_patch.assert_called_once_with(
        ENDPOINT,
        json={"items": [{"entityId": "v3"}], "mode": "merge"},
    )


def test_remove_version_only_removes_its_item():
    raw_patch = _sync(
        [_item("i1", "v1"), _item("i2", "v2")],
        ["v2"],
    )
    raw_patch.assert_called_once_with(
        ENDPOINT,
        json={"items": [{"id": "i1"}], "mode": "delete"},
    )


def test_empty_playlist_removes_all_items():
    raw_patch = _sync(
        [_item("i1", "v1"), _item("i2", "v2")],
        [],
    )
    raw_patch.assert_called_once_with(
        ENDPOINT,
        json={"items": [{"id": "i1"}, {"id": "i2"}], "mode": "delete"},
    )


def test_no_change_makes_no_request():
    raw_patch = _sync(
        [_item("i1", "v1"), _item("i2", "v2")],
        ["v2", "v1"],
    )
    raw_patch.assert_not_called()


def test_add_and_remove_in_one_change():
    raw_patch = _sync(
        [_item("i1", "v1"), _item("i2", "v2")],
        ["v2", "v4", "v3", "v4"],
    )
    assert raw_patch.call_args_list == [
        mock.call(
            ENDPOINT,
            json={"items": [{"id": "i1"}], "mode": "delete"},
        ),
        mock.call(
            ENDPOINT,
            json={
                "items": [{"entityId": "v4"}, {"entityId": "v3"}],
                "mode": "merge",
            },
        ),
    ]
