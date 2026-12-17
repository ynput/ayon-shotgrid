""" Base class to test Shotgrid implementation via Mockgun.
"""
from unittest import mock

import pytest

import constants
from ayon_shotgrid_hub import AyonShotgridHub


def test_hub_initialization(hub_and_project):
    """ Example test to validate the hub object was created correctly. """
    hub = hub_and_project["hub"]
    assert hub.sg_enabled_entities == ("Episode", "Sequence", "Shot", "Asset")


def test_project_entity_attributes(hub_and_project):
    """ Validate attributes of the mocked FolderEntity. """
    entity = hub_and_project["project_entity"]
    assert entity.attribs[constants.SHOTGRID_TYPE_ATTRIB] == "Project"


def test_hub_raises_when_ayon_unreachable(mockgun_project):
    """ An AYON outage is not a missing project, the event is retried. """
    mg, _ = mockgun_project
    with mock.patch("ayon_api.get", return_value=mock.Mock(status_code=500)):
        with pytest.raises(ValueError):
            AyonShotgridHub(mg, "test_project", "test")
