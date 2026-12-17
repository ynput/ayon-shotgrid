"""
A Shotgrid Events listener leecher for AYON.

This service will continually run and query the EventLogEntry table from
Shotgrid and converts them to AYON events, and can be configured from the AYON
Addon settings page.
"""
import sys
import json
import time
import signal
import socket
from typing import Any
from pprint import pformat

from utils import (
    get_logger,
    get_event_hash,
)
from service_base import (
    CONNECTION_ERRORS,
    ErrorBackoff,
    ServiceConfig,
    get_custom_attribs_map,
)

from constants import (
    SG_EVENT_TYPES,
    SG_EVENT_QUERY_FIELDS,
    SHOTGRID_ID_ATTRIB,
)

import ayon_api

# A Flow event that keeps failing to dispatch is skipped after this many
# attempts, so it cannot stall the leecher.
MAX_DISPATCH_ATTEMPTS = 5

# TODO: remove hash in future since it is only used as backward compatibility
LAST_EVENT_QUERY = """query LastShotgridEvent($eventTopic: String!) {
  events(last: 20, topics: [$eventTopic]) {
    edges {
      node {
        hash
        summary
      }
    }
  }
}
"""


class ShotgridListener:
    log = get_logger(__file__)

    def __init__(self):
        """Ensure both AYON and Shotgrid connections are available.

        Set up common needed attributes and handle shotgrid connection
        closure via signal handlers.

        """
        self.log.info("Initializing the Shotgrid Listener.")

        try:
            self.config = ServiceConfig.from_server()
        except Exception:
            self.log.error("Unable to get Addon settings from the server.")
            raise

        self.settings = self.config.settings
        self.sg_url = self.config.sg_url
        self.sg_script_name = self.config.sg_script_name
        self.sg_project_code_field = self.config.sg_project_code_field
        self.sg_enabled_entities = self.config.sg_enabled_entities
        self.shotgrid_polling_frequency = self.config.polling_frequency
        # Mapped custom fields only, without status, tags and assignees.
        self.custom_sg_attribs = set(
            get_custom_attribs_map(
                self.settings, include_builtins=False
            ).values()
        )

        try:
            self.sg_session = self.config.create_sg_session()
        except Exception:
            self.log.error("Unable to connect to Shotgrid Instance:")
            raise

        self.sg_current_api_user = self.sg_session.find_one(
            "ApiUser",
            [["firstname", "is", self.sg_script_name]]
        )

        self.last_event_id = None
        # Flow event that failed to dispatch, and how many times in a row.
        self._failed_event_id = None
        self._failed_event_attempts = 0

        signal.signal(signal.SIGINT, self._signal_teardown_handler)
        signal.signal(signal.SIGTERM, self._signal_teardown_handler)

    def _signal_teardown_handler(self, signalnum, frame):
        self.log.warning("Process stop requested. Terminating process.")
        self.sg_session.close()
        self.log.warning("Termination finished.")
        sys.exit(0)

    def _build_shotgrid_filters(self, sg_projects):
        """Build SG filters for Events query.

        We want to filter out all the Events in the SG database that do not
        meet our needs:
            1) Events of Projects with "AYON Auto Sync" enabled.
            2) Events on entities and type for entities we track.

        Further we need to handle Replies differently as they don't have
        a project field, but inherit the project from their parent Note.

        Args:
            sg_projects (list): List of Shotgrid Project IDs.

        Returns:
            filters (list): Filter to apply to the SG query.
        """
        filters = []

        if not sg_projects:
            return []

        # Get supported event types first
        sg_event_types = self._get_supported_event_types()
        if not sg_event_types:
            return []

        # Split Reply events from other events
        reply_events = [et for et in sg_event_types if et.startswith("Shotgun_Reply_")]
        other_events = [et for et in sg_event_types if not et.startswith("Shotgun_Reply_")]

        project_filter = ["project", "in", sg_projects]

        if reply_events and other_events:
            filters.append({
                "filter_operator": "any",
                "filters": [
                    # Regular events with project filter
                    {
                        "filter_operator": "all",
                        "filters": [
                            project_filter,
                            ["event_type", "in", other_events]
                        ]
                    },
                    # Reply events without project filter (they inherit from parent)
                    ["event_type", "in", reply_events]
                ]
            })
        elif reply_events:
            # Only Reply events
            filters.append(["event_type", "in", reply_events])
        elif other_events:
            # Only regular events
            filters.append(project_filter)
            filters.append(["event_type", "in", other_events])

        return filters

    def _get_supported_event_types(self) -> list[str]:
        sg_event_types = []
        for entity_type in self.sg_enabled_entities:
            if entity_type == "Reply":
                sg_event_types.extend(
                    event_name.format(entity_type) for event_name in SG_EVENT_TYPES
                    if not event_name.endswith("Retirement")
                )
            else:
                sg_event_types.extend(
                    event_name.format(entity_type) for event_name in SG_EVENT_TYPES
                )
        return sg_event_types

    def _find_last_event_id(self):
        """Find the last event ID processed by AYON.

        Info:
            This function queries the AYON GraphQL API to get the last event
            processed by AYON. If none is found we return None. Originally we
            had iterated all the events in the database to find the last one
            but this was not efficient in cases where huge amounts of events
            were present in the database.

        Returns:
            last_event_id (int): The last known Event id.
        """
        response = ayon_api.query_graphql(
            LAST_EVENT_QUERY,
            {"eventTopic": "shotgrid.event"},
        )
        if response.errors:
            # Raise so the loop retries: treating it as "no history" would
            # start from the latest Flow event and skip the backlog.
            raise RuntimeError(
                f"Unable to query the last leeched event: {response.errors}"
            )
        data = response.data["data"]
        for node in data["events"]["edges"]:
            summary = node["node"]["summary"]
            summary_data = json.loads(summary)

            if summary_data.get("sg_event_id"):
                return summary_data["sg_event_id"]

            # return it old way
            # TODO: remove hash in future since it is only used
            #       as backward compatibility
            try:
                return int(node["node"]["hash"])
            except ValueError:
                # if hash is not an integer this can happen if project sync
                # is using old topic `shotgrid.event`
                pass

        return None

    def _get_last_event_processed(self, sg_filters):
        """Find the Event ID for the last SG processed event.

        First attempt to find it via AYON, if none is found we get the last
        matching event from Shotgrid. Without any matching event, start from
        the latest event on the Flow site, so old history is not leeched.

        Returns:
            last_event_id (int): The last known Event id.
        """
        last_event_id = self._find_last_event_id()
        if last_event_id:
            sg_last_event = self.sg_session.find_one(
                "EventLogEntry",
                filters=[],
                fields=["id"],
                order=[{"column": "id", "direction": "desc"}],
            )

            # AYON stores the source SG event id in each shotgrid.event,
            # this way the leecher only queries new events each time. If the
            # latest event registered in AYON does not exist in SG, the
            # instance probably changed.
            if sg_last_event and last_event_id > sg_last_event["id"]:
                self.log.warning(
                    f"Last event id {last_event_id} registered in AYON is "
                    f"higher than the latest event {sg_last_event['id']} "
                    "on the Flow instance.\n\n"
                    "If the instance changed, you need to remove the "
                    "previous 'shotgrid.event' events (and their "
                    "'shotgrid.proc' children) in AYON, then restart "
                    "the leecher."
                )
            return last_event_id

        for filters in (sg_filters, []):
            last_event = self.sg_session.find_one(
                "EventLogEntry",
                filters=filters,
                fields=["id"],
                order=[{"column": "id", "direction": "desc"}],
            )
            if last_event:
                return last_event["id"]
        return 0

    @staticmethod
    def _get_syncing_projects():
        """Get shotgrid project IDs defined from current AYON projects.
        """
        syncing_sg_ids = set()
        for ay_project in ayon_api.get_projects(fields={"name", "attrib"}):
            syncing_id = ay_project["attrib"].get(SHOTGRID_ID_ATTRIB)
            if syncing_id:
                syncing_sg_ids.add(str(syncing_id))

        return syncing_sg_ids

    def _get_syncing_sg_projects(self):
        """Flow projects with "AYON Auto Sync" enabled that exist in AYON."""
        sg_projects = self.sg_session.find(
            "Project",
            filters=[["sg_ayon_auto_sync", "is", True]],
            fields=["name", self.sg_project_code_field],
        )
        ayon_sg_ids = self._get_syncing_projects()
        return [
            sg_project
            for sg_project in sg_projects
            if str(sg_project["id"]) in ayon_sg_ids
        ]

    def start_listening(self):
        """Main loop querying the Shotgrid database for new events

        Since Shotgrid does not have an event hub per se, we need to query
        the "EventLogEntry table and send these as AYON events for processing.

        We try to continue from the last Event processed by the leecher, if
        none is found we start at the moment in time.

        Errors (Flow or AYON unreachable) are logged and the iteration is
        retried with an increasing delay, the service keeps running.
        """
        self.log.info("Start listening for Shotgrid Events...")

        backoff = ErrorBackoff()
        while True:
            try:
                found_events = self._leech_events()
            except CONNECTION_ERRORS as exc:
                self.log.error(
                    f"Unable to reach Flow or AYON ({exc}), retrying in "
                    f"{backoff.delay:.0f} seconds."
                )
                backoff.wait()
                continue
            except Exception:
                self.log.error(
                    "Unable to leech Flow events, retrying in "
                    f"{backoff.delay:.0f} seconds.",
                    exc_info=True,
                )
                backoff.wait()
                continue

            backoff.reset()
            if not found_events:
                self.log.debug(
                    "Leecher waiting "
                    f"{self.shotgrid_polling_frequency} seconds..."
                )
                time.sleep(self.shotgrid_polling_frequency)

    def _leech_events(self) -> bool:
        """Query new Flow events and dispatch them to AYON.

        The last event id only moves past an event once it was dispatched or
        deliberately ignored, so an AYON outage does not lose Flow changes.

        Returns:
            bool: Whether any Flow events were found.
        """
        # Ensure we only fetch the event from the syncing projects.
        # - project has to exists in Flow instance and AYON server
        # - sg_project in Flow must define sg_ayon_auto_sync field
        sg_projects = self._get_syncing_sg_projects()
        sg_filters = self._build_shotgrid_filters(sg_projects)
        if not sg_filters:
            self.log.debug("No projects with AYON Auto Sync found.")
            return False

        if self.last_event_id is None:
            self.last_event_id = self._get_last_event_processed(sg_filters)

        self.log.debug(f"Last Event ID: {self.last_event_id}")
        sg_filters.append(["id", "greater_than", self.last_event_id])
        self.log.debug(f"Shotgrid filters: {sg_filters}")

        events = self.sg_session.find(
            "EventLogEntry",
            sg_filters,
            SG_EVENT_QUERY_FIELDS,
            order=[{"column": "id", "direction": "asc"}],
            limit=50,
        )
        if not events:
            return False

        self.log.debug(f"Found {len(events)} events in Shotgrid.")

        sg_projects_by_id = {
            sg_project["id"]: sg_project
            for sg_project in sg_projects
        }
        supported_event_types = self._get_supported_event_types()

        for event in events:
            if not event:
                continue

            if self._should_ignore_event(event, supported_event_types):
                self.log.info(f"Ignoring event: {event['id']}")
                self.log.debug(f"event payload: {pformat(event)}")
            else:
                self._dispatch_event(event, sg_projects_by_id)

            self.last_event_id = event["id"]

        return True

    def _should_ignore_event(self, event, supported_event_types) -> bool:
        """Whether a Flow event is not worth sending to AYON."""
        attribute_name = event.get("attribute_name") or ""
        if (
            event["event_type"].endswith("_Change")
            and attribute_name.replace("sg_", "") not in self.custom_sg_attribs
        ):
            # events related to custom attributes changes
            # check if event was caused by api user
            if self._is_api_user_event(event):
                return True

            # check meta if in_create is True and ignore
            # those events as they are not useful for us
            # we are interested only in changes in entities
            # not in creation events
            return bool((event.get("meta") or {}).get("in_create"))

        if event["event_type"] in supported_event_types:
            # events related to changes in entities we track
            # check if event was caused by api user
            return self._is_api_user_event(event)

        return True

    def _dispatch_event(self, event, sg_projects_by_id):
        """Send one Flow event to AYON.

        Raises:
            Exception: When dispatching failed and should be retried. After
                MAX_DISPATCH_ATTEMPTS failures of the same event it is
                logged and skipped instead, so it cannot stall the leecher.
        """
        try:
            self.send_shotgrid_event_to_ayon(event, sg_projects_by_id)

        except ayon_api.exceptions.HTTPRequestError as exc:
            status_code = getattr(
                getattr(exc, "response", None), "status_code", None)
            if status_code == 409:
                self.log.debug(
                    f"Flow event {event['id']} is already in AYON."
                )
                return
            if status_code is not None and status_code >= 500:
                # AYON is failing, retry without counting it against the
                # event.
                raise
            self._handle_dispatch_error(event)

        except CONNECTION_ERRORS:
            # AYON is unreachable, retry without counting it against the
            # event.
            raise

        except Exception:
            self._handle_dispatch_error(event)

        self._failed_event_id = None
        self._failed_event_attempts = 0

    def _handle_dispatch_error(self, event):
        if self._failed_event_id == event["id"]:
            self._failed_event_attempts += 1
        else:
            self._failed_event_id = event["id"]
            self._failed_event_attempts = 1

        if self._failed_event_attempts < MAX_DISPATCH_ATTEMPTS:
            raise

        self.log.error(
            f"Skipping Flow event {event['id']} after "
            f"{self._failed_event_attempts} failed attempts.",
            exc_info=True,
        )

    def _is_api_user_event(self, event: dict[str, Any]) -> bool:
        """Check if the event was caused by our API user.

        Args:
            event (dict): The Shotgrid Event data.

        Returns:
            bool: True if the event was caused by our API user.
        """
        # Ignore events that are coming from ourselves.
        # Other ApiUser generated events are OK.
        user = event.get("user") or {}
        if (
            self.sg_current_api_user
            and user.get("type") == "ApiUser"
            and user.get("id") == self.sg_current_api_user["id"]
        ):
            self.log.debug(
                "Ignore event from the AYON<->SG service ApiUser. "
            )
            return True
        return False

    def _get_reply_project(self, reply_id) -> dict[str, Any]:
        """Replies have no project, it comes from their parent Note."""
        reply = self.sg_session.find_one(
            "Reply", [["id", "is", reply_id]], ["entity"]
        )
        note_ref = (reply or {}).get("entity") or {}
        if not note_ref.get("id"):
            return {}

        note = self.sg_session.find_one(
            "Note", [["id", "is", note_ref["id"]]], ["project"]
        )
        return (note or {}).get("project") or {}

    def send_shotgrid_event_to_ayon(
        self, payload: dict[str, Any], sg_projects_by_id: dict[str, Any]
    ):
        """Send the Shotgrid event as an AYON event.

        Events of projects that are not synced (a Reply on a Note of another
        project, an entity removed meanwhile) are skipped.

        Args:
            payload (dict): The Event data.
            sg_projects_by_id (dict): Synced Flow projects by id.
        """
        payload_id = payload["id"]
        payload_type = payload["event_type"]
        user_name = (payload.get("user") or {}).get("name") or "Undefined"
        description = (
            f"Leeched '{payload_type}' event  with ID '{payload_id}' "
            f"by '{user_name}'"
        )

        payload_meta = payload.get("meta") or {}
        self.log.debug(f"{payload_meta = }")
        entity_type = payload_meta.get("entity_type")
        if entity_type == "Project":
            project = payload.get("entity") or {}
        elif entity_type == "Reply":
            if payload_meta.get("attribute_name") == "retirement_date":
                self.log.warning(
                    "Deleting Replies in AYON is not yet supported.")
                return
            project = self._get_reply_project(payload_meta.get("entity_id"))
        else:
            project = payload.get("project") or {}

        sg_project = sg_projects_by_id.get(project.get("id"))
        if not sg_project:
            self.log.debug(
                f"Ignoring event {payload_id}, its project "
                f"{project.get('id')} is not synced with AYON."
            )
            return

        project_name = project.get("name") or sg_project.get("name")

        # fix non serializable datetime
        if not isinstance(payload["created_at"], str):
            payload["created_at"] = payload["created_at"].isoformat()

        new_event_hash = get_event_hash("shotgrid.event", payload["id"])

        ayon_api.dispatch_event(
            "shotgrid.event",
            sender=socket.gethostname(),
            event_hash=new_event_hash,
            project_name=project_name,
            username=user_name,
            description=description,
            summary={
                "sg_event_id": payload_id,
            },
            payload={
                "message": json.dumps(payload, indent=2),
                "action": "shotgrid-event",
                "user_name": user_name,
                "project_name": project_name,
                "project_code": sg_project.get(self.sg_project_code_field),
                "project_code_field": self.sg_project_code_field,
                "sg_payload": payload,
            },
        )

        self.log.debug(f"Dispatched AYON event with payload:{payload}")


def service_main():
    ayon_api.init_service()
    shotgrid_listener = ShotgridListener()
    sys.exit(shotgrid_listener.start_listening())
