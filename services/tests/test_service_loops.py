""" Tests for the leecher, processor and transmitter loops.

The services run forever, so the tests stop them with an exception that
their error handling does not catch.
"""
import datetime
import importlib
import os
import sys
from unittest import mock

import pytest
from ayon_api.exceptions import HTTPRequestError

import service_base


_services_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _service_name in ("leecher", "processor", "transmitter"):
    _service_path = os.path.join(_services_dir, _service_name)
    if _service_path not in sys.path:
        sys.path.insert(0, _service_path)

listener = importlib.import_module("leecher.listener")
processor = importlib.import_module("processor.processor")
transmitter = importlib.import_module("transmitter.transmitter")


class StopLoop(BaseException):
    """Ends a service loop in tests, not caught by `except Exception`."""


@pytest.fixture(autouse=True)
def no_sleep():
    with mock.patch.object(service_base.time, "sleep"), \
         mock.patch.object(listener.time, "sleep"), \
         mock.patch.object(processor.time, "sleep"), \
         mock.patch.object(transmitter.time, "sleep"):
        yield


# --- leecher -----------------------------------------------------------------

SG_PROJECT = {"type": "Project", "id": 1, "name": "test", "code": "tst"}


def make_listener():
    leecher = listener.ShotgridListener.__new__(listener.ShotgridListener)
    leecher.sg_session = mock.MagicMock()
    leecher.sg_project_code_field = "code"
    leecher.sg_enabled_entities = ["Shot"]
    leecher.custom_sg_attribs = set()
    leecher.sg_current_api_user = {"type": "ApiUser", "id": 7}
    leecher.shotgrid_polling_frequency = 10
    leecher.last_event_id = 100
    leecher._failed_event_id = None
    leecher._failed_event_attempts = 0
    leecher._get_syncing_sg_projects = lambda: [SG_PROJECT]
    return leecher


def make_sg_event(event_id, user=None, project=SG_PROJECT):
    return {
        "id": event_id,
        "type": "EventLogEntry",
        "event_type": "Shotgun_Shot_New",
        "attribute_name": None,
        "meta": {"type": "new_entity", "entity_type": "Shot"},
        "entity": {"type": "Shot", "id": event_id},
        "project": project,
        # system events have no user
        "user": user,
        "session_uuid": None,
        "created_at": datetime.datetime(2026, 12, 7, 12, 0),
    }


def test_leecher_keeps_failed_event():
    """ A Flow event that could not reach AYON is fetched again. """
    leecher = make_listener()
    leecher.sg_session.find.return_value = [
        make_sg_event(101), make_sg_event(102)
    ]
    with mock.patch.object(
        listener.ayon_api,
        "dispatch_event",
        side_effect=[None, ConnectionError("AYON restarting")],
    ):
        with pytest.raises(ConnectionError):
            leecher._leech_events()

    assert leecher.last_event_id == 101

    leecher.sg_session.find.return_value = [make_sg_event(102)]
    with mock.patch.object(listener.ayon_api, "dispatch_event") as dispatch:
        assert leecher._leech_events()

    assert dispatch.call_args.kwargs["summary"] == {"sg_event_id": 102}
    assert leecher.last_event_id == 102


def test_leecher_skips_event_already_in_ayon():
    leecher = make_listener()
    leecher.sg_session.find.return_value = [make_sg_event(101)]
    conflict = HTTPRequestError(
        "Event with the same hash already exists",
        mock.Mock(status_code=409),
    )
    with mock.patch.object(
        listener.ayon_api, "dispatch_event", side_effect=conflict
    ):
        assert leecher._leech_events()

    assert leecher.last_event_id == 101


def test_leecher_skips_event_failing_permanently():
    """ An event that never dispatches cannot stall the leecher. """
    leecher = make_listener()
    leecher.sg_session.find.return_value = [make_sg_event(101)]
    with mock.patch.object(
        listener.ayon_api,
        "dispatch_event",
        side_effect=ValueError("broken payload"),
    ) as dispatch:
        for _ in range(listener.MAX_DISPATCH_ATTEMPTS - 1):
            with pytest.raises(ValueError):
                leecher._leech_events()
            assert leecher.last_event_id == 100

        assert leecher._leech_events()

    assert dispatch.call_count == listener.MAX_DISPATCH_ATTEMPTS
    assert leecher.last_event_id == 101


def test_leecher_outage_never_skips_event():
    """ Connection errors and AYON server errors are retried without
    counting toward the skip limit. """
    leecher = make_listener()
    leecher.sg_session.find.return_value = [make_sg_event(101)]
    server_error = HTTPRequestError(
        "Service unavailable", mock.Mock(status_code=503))
    errors = (
        [ConnectionError("AYON restarting")] * listener.MAX_DISPATCH_ATTEMPTS
        + [server_error] * listener.MAX_DISPATCH_ATTEMPTS
    )
    with mock.patch.object(
        listener.ayon_api, "dispatch_event", side_effect=errors
    ):
        for error in errors:
            with pytest.raises(type(error)):
                leecher._leech_events()
            assert leecher.last_event_id == 100

    with mock.patch.object(listener.ayon_api, "dispatch_event"):
        assert leecher._leech_events()
    assert leecher.last_event_id == 101


def test_leecher_ignores_own_events():
    leecher = make_listener()
    leecher.sg_session.find.return_value = [
        make_sg_event(101, user={"type": "ApiUser", "id": 7}),
    ]
    with mock.patch.object(listener.ayon_api, "dispatch_event") as dispatch:
        assert leecher._leech_events()

    dispatch.assert_not_called()
    assert leecher.last_event_id == 101


def test_leecher_skips_reply_of_other_project():
    leecher = make_listener()
    other_project = {"type": "Project", "id": 999, "name": "other"}
    leecher.sg_session.find_one.side_effect = [
        {"type": "Reply", "id": 3, "entity": {"type": "Note", "id": 5}},
        {"type": "Note", "id": 5, "project": other_project},
    ]
    event = make_sg_event(101, project=None)
    event["event_type"] = "Shotgun_Reply_New"
    event["meta"] = {
        "type": "new_entity", "entity_type": "Reply", "entity_id": 3
    }
    with mock.patch.object(listener.ayon_api, "dispatch_event") as dispatch:
        leecher.send_shotgrid_event_to_ayon(event, {1: SG_PROJECT})

    dispatch.assert_not_called()


def test_leecher_survives_errors():
    leecher = make_listener()
    with mock.patch.object(
        leecher,
        "_leech_events",
        side_effect=[ConnectionError("Flow down"), False, StopLoop()],
    ) as leech:
        with pytest.raises(StopLoop):
            leecher.start_listening()

    assert leech.call_count == 3


# --- processor ---------------------------------------------------------------

def make_processor(handler=None):
    proc = processor.ShotgridProcessor.__new__(processor.ShotgridProcessor)
    proc.sg_polling_frequency = 10
    proc.handlers_map = {"shotgrid-event": [handler or mock.MagicMock()]}
    return proc


def test_processor_marks_event_failed_before_handler():
    """ An error before the handler runs fails the job, it does not stay
    pending and block the queue. """
    proc = make_processor()
    with mock.patch.object(
        processor.ayon_api,
        "enroll_event_job",
        side_effect=[{"id": "job_1", "dependsOn": "source"}, StopLoop()],
    ), mock.patch.object(
        processor.ayon_api,
        "get_event",
        side_effect=ConnectionError("AYON restarting"),
    ), mock.patch.object(processor, "set_event_failed") as set_failed:
        with pytest.raises(StopLoop):
            proc.start_processing()

    set_failed.assert_called_once()
    assert set_failed.call_args.args[0] == "job_1"


def test_processor_failed_handler():
    handler = mock.MagicMock(__name__="handler")
    handler.process_event.side_effect = RuntimeError("Flow hiccup")
    proc = make_processor(handler)
    source_event = {
        "id": "source",
        "payload": {"action": "shotgrid-event"},
        "summary": {"sg_event_id": 101},
    }
    with mock.patch.object(
        processor.ayon_api,
        "enroll_event_job",
        side_effect=[{"id": "job_1", "dependsOn": "source"}, StopLoop()],
    ), mock.patch.object(
        processor.ayon_api, "get_event", return_value=source_event
    ), mock.patch.object(
        processor.ayon_api, "update_event"
    ) as update_event, mock.patch.object(
        processor, "set_event_failed"
    ) as set_failed, mock.patch.object(
        service_base.ErrorBackoff, "wait"
    ) as backoff_wait, mock.patch.object(
        processor.time, "sleep"
    ) as sleep:
        with pytest.raises(StopLoop):
            proc.start_processing()

    set_failed.assert_called_once()
    # a failed event pauses briefly, the error backoff is for outages
    sleep.assert_called_once_with(service_base.EVENT_RETRY_DELAY)
    backoff_wait.assert_not_called()
    statuses = [call.kwargs.get("status") for call in update_event.mock_calls]
    assert "finished" not in statuses


# --- transmitter -------------------------------------------------------------

def make_transmitter():
    trans = transmitter.ShotgridTransmitter.__new__(
        transmitter.ShotgridTransmitter)
    trans.sg_polling_frequency = 10
    trans._cached_hubs = {}
    trans._sync_comments = mock.MagicMock()
    return trans


def test_transmitter_enroll_error_on_first_loop():
    """ No event was enrolled yet, nothing must be marked failed. """
    trans = make_transmitter()
    with mock.patch.object(
        transmitter.ayon_api,
        "enroll_event_job",
        side_effect=[ConnectionError("AYON restarting"), StopLoop()],
    ), mock.patch.object(transmitter, "set_event_failed") as set_failed:
        with pytest.raises(StopLoop):
            trans.start_processing()

    set_failed.assert_not_called()


def test_transmitter_error_fails_current_event_only():
    trans = make_transmitter()
    hub = mock.MagicMock()
    trans._get_hub = mock.MagicMock(return_value=hub)
    trans._get_sync_project_names = mock.MagicMock(return_value=["test"])
    hub.react_to_ayon_event.side_effect = [None, RuntimeError("bad event")]
    enrolled = [
        {"id": "job_1", "dependsOn": "source_1"},
        {"id": "job_2", "dependsOn": "source_2"},
        None,
        ConnectionError("AYON restarting"),
        StopLoop(),
    ]
    with mock.patch.object(
        transmitter.ayon_api, "enroll_event_job", side_effect=enrolled
    ), mock.patch.object(
        transmitter.ayon_api,
        "get_event",
        return_value={"project": "test", "topic": "entity.folder.created"},
    ), mock.patch.object(
        transmitter.ayon_api, "update_event"
    ) as update_event, mock.patch.object(
        transmitter, "set_event_failed"
    ) as set_failed:
        with pytest.raises(StopLoop):
            trans.start_processing()

    finished = [
        call.args[0]
        for call in update_event.mock_calls
        if call.kwargs.get("status") == "finished"
    ]
    assert finished == ["job_1"]
    assert [call.args[0] for call in set_failed.mock_calls] == ["job_2"]


def test_transmitter_comment_sync_interval():
    """ Comment sync runs once per interval, not on every loop. """
    trans = make_transmitter()
    trans._sync_comments.side_effect = RuntimeError("comment sync broken")
    with mock.patch.object(
        transmitter.ayon_api,
        "enroll_event_job",
        side_effect=[None, None, None, StopLoop()],
    ), mock.patch.object(transmitter.time, "monotonic", return_value=1000):
        with pytest.raises(StopLoop):
            trans.start_processing()

    trans._sync_comments.assert_called_once()


def test_transmitter_comment_sync_per_project():
    trans = make_transmitter()
    del trans._sync_comments
    broken_hub = mock.MagicMock(project_name="broken")
    broken_hub.sync_comments.side_effect = RuntimeError("Flow project gone")
    ok_hub = mock.MagicMock(project_name="ok")
    ok_hub.sync_comments.return_value = 2
    trans._cleanup_in_progress_comment_events = mock.MagicMock(
        return_value=False)
    trans._hubs_for_comment_syncing = mock.MagicMock(
        return_value=([broken_hub, ok_hub], []))
    trans._get_last_finished_event = mock.MagicMock(return_value=None)

    with mock.patch.object(
        transmitter.ayon_api, "dispatch_event", return_value={"id": "sync"}
    ) as dispatch_event, mock.patch.object(
        transmitter.ayon_api, "update_event"
    ) as update_event:
        trans._sync_comments()

    # a run is only finished once every project synced
    assert dispatch_event.call_args.kwargs["finished"] is False
    ok_hub.sync_comments.assert_called_once()
    assert update_event.call_args.kwargs["status"] == "failed"
    assert update_event.call_args.kwargs["payload"] == {"synced_comments": 2}


def test_transmitter_comment_sync_hub_failure():
    """ A project whose hub cannot be created does not stop the others. """
    trans = make_transmitter()
    ok_hub = mock.MagicMock(sg_enabled_entities=["Note"])
    trans._get_sync_project_names = mock.MagicMock(
        return_value=["broken", "ok"])
    trans._get_hub = mock.MagicMock(
        side_effect=[RuntimeError("no Flow project access"), ok_hub])

    assert trans._hubs_for_comment_syncing() == ([ok_hub], ["broken"])


def test_leecher_retries_cursor_query():
    """ An AYON query error must not reset the cursor to the latest Flow
    event, the backlog would be skipped. """
    leecher = make_listener()
    leecher.last_event_id = None
    with mock.patch.object(
        listener.ayon_api,
        "query_graphql",
        return_value=mock.Mock(errors=["server error"]),
    ):
        with pytest.raises(RuntimeError):
            leecher._leech_events()

    assert leecher.last_event_id is None
    leecher.sg_session.find_one.assert_not_called()


def test_transmitter_hub_cache():
    """ Cached hubs get fresh AYON entities and expire. """
    trans = make_transmitter()
    trans.sg_project_code_field = "code"
    trans.get_sg_connection = mock.MagicMock()
    settings = {
        "compatibility_settings": {
            "custom_attribs_map": [],
            "shotgrid_enabled_entities": ["Shot"],
        }
    }
    with mock.patch.object(
        transmitter, "AyonShotgridHub"
    ) as hub_cls, mock.patch.object(
        transmitter.ayon_api, "get_project", return_value={"code": "tst"}
    ), mock.patch.object(
        transmitter.ayon_api,
        "get_service_addon_settings",
        return_value=settings,
    ), mock.patch.object(transmitter.time, "monotonic") as monotonic:
        monotonic.return_value = 1000
        hub = trans._get_hub("test")
        monotonic.return_value = 1100
        assert trans._get_hub("test") is hub
        hub.reset_entity_hub.assert_called_once()

        monotonic.return_value = 1000 + transmitter.HUB_CACHE_TTL + 1
        trans._get_hub("test")

    assert hub_cls.call_count == 2


def test_transmitter_expires_interrupted_comment_runs():
    """ A comment sync run interrupted by a crash stays pending: a recent
    one blocks a parallel run, an old one is marked failed. """
    trans = make_transmitter()
    now = datetime.datetime.now(datetime.timezone.utc)
    old = now - datetime.timedelta(hours=1)
    with mock.patch.object(
        transmitter.ayon_api,
        "get_events",
        return_value=[
            {"id": "recent", "createdAt": now.isoformat()},
            {"id": "old", "createdAt": old.isoformat()},
        ],
    ) as get_events, mock.patch.object(
        transmitter.ayon_api, "update_event"
    ) as update_event:
        assert trans._cleanup_in_progress_comment_events()

    assert "pending" in get_events.call_args.kwargs["statuses"]
    update_event.assert_called_once_with("old", status="failed")
