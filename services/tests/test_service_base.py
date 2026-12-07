""" Tests for the settings and error handling shared by the services.
"""
from unittest import mock

import pytest

import service_base


SETTINGS = {
    "shotgrid_server": "https://studio.shotgrid.autodesk.com",
    "shotgrid_project_code_field": "code",
    "shotgrid_no_ssl_validation": False,
    "service_settings": {
        "script_key": "flow_key",
        "script_name": "ayon_sync",
        "polling_frequency": "not a number",
    },
    "compatibility_settings": {
        "shotgrid_enabled_entities": ["Shot", "Task"],
        "custom_attribs_map": [
            {
                "ayon": "fps",
                "sg": "sg_fps",
                "type": "float",
                "scope": ["Shot"],
            },
            {"ayon": "clipIn", "sg": "", "type": "integer", "scope": []},
        ],
    },
}


def test_custom_attribs_map():
    assert service_base.get_custom_attribs_map(SETTINGS) == {
        "fps": "sg_fps",
        "status": "status_list",
        "tags": "tags",
        "assignees": "task_assignees",
    }
    assert service_base.get_custom_attribs_map(
        SETTINGS, include_builtins=False
    ) == {"fps": "sg_fps"}
    assert service_base.get_custom_attribs_types(SETTINGS) == {
        "sg_fps": ("float", ["Shot"]),
    }


def test_config_from_server():
    with mock.patch.object(
        service_base.ayon_api,
        "get_service_addon_settings",
        return_value=SETTINGS,
    ), mock.patch.object(
        service_base.ayon_api,
        "get_secret",
        return_value={"value": "secret"},
    ):
        config = service_base.ServiceConfig.from_server()

    assert config.sg_api_key == "secret"
    assert config.sg_script_name == "ayon_sync"
    # an invalid polling frequency falls back to the default
    assert config.polling_frequency == 10
    assert config.sg_enabled_entities == ["Shot", "Task"]
    assert config.ssl_validation is True


def test_config_without_secret():
    with mock.patch.object(
        service_base.ayon_api,
        "get_service_addon_settings",
        return_value=SETTINGS,
    ), mock.patch.object(
        service_base.ayon_api, "get_secret", return_value=[]
    ):
        with pytest.raises(ValueError, match="API Key not found"):
            service_base.ServiceConfig.from_server()


def test_error_backoff():
    backoff = service_base.ErrorBackoff(initial=1, maximum=4)
    with mock.patch.object(service_base.time, "sleep") as sleep:
        for _ in range(4):
            backoff.wait()
        backoff.reset()
        backoff.wait()

    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4, 4, 1]


def test_set_event_failed_never_raises():
    with mock.patch.object(
        service_base.ayon_api,
        "update_event",
        side_effect=ConnectionError("AYON is down"),
    ) as update_event:
        service_base.set_event_failed("event_id", "failed", "traceback")

    update_event.assert_called_once()
