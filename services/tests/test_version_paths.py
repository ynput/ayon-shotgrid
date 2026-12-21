""" Test Flow Version updates from AYON Version events.

AYON stores the Flow id as a string attribute, the Flow API only accepts
an integer entity id.
"""
from unittest import mock

import constants
import utils


def _get_entity_hub(sg_id):
    version = mock.Mock()
    version.attribs = {
        constants.SHOTGRID_ID_ATTRIB: sg_id,
        constants.SHOTGRID_TYPE_ATTRIB: "Version",
    }
    entity_hub = mock.Mock()
    entity_hub.project_name = "test_project"
    entity_hub.get_version_by_id.return_value = version
    return entity_hub


def test_update_movie_paths_casts_sg_id():
    """ A Version reloaded from AYON has its Flow id as a string. """
    sg_session = mock.Mock()
    payload = {
        "versionId": "ay_version_id",
        "sg_path_to_movie": "/path/to/movie.mov",
        "sg_path_to_frames": "/path/to/frames.####.exr",
    }

    utils.update_movie_paths(sg_session, _get_entity_hub("123"), payload)

    sg_session.update.assert_called_once_with(
        "Version",
        123,
        {
            "sg_path_to_movie": "/path/to/movie.mov",
            "sg_path_to_frames": "/path/to/frames.####.exr",
        },
    )


def test_upload_reviewable_casts_sg_id():
    """ The reviewable is uploaded to the Flow Version with an int id. """
    sg_session = mock.Mock()
    response = mock.Mock()
    response.content = b"thumbnail"
    response.data = {
        "reviewables": [{"filename": "review.mp4", "fileId": "file_id"}]
    }

    def _download(project_name, file_id, filepath, chunk_size):
        with open(filepath, "wb") as stream:
            stream.write(b"data")

    with mock.patch("ayon_api.get", return_value=response), mock.patch(
        "ayon_api.download_project_file", side_effect=_download
    ):
        utils.upload_ay_reviewable_to_sg(
            sg_session, _get_entity_hub("123"), "ay_version_id"
        )

    args, kwargs = sg_session.upload.call_args
    assert args[:2] == ("Version", 123)
    assert kwargs["field_name"] == "sg_uploaded_movie"
    thumbnail_args = sg_session.upload_thumbnail.call_args[0]
    assert thumbnail_args[:2] == ("Version", 123)
