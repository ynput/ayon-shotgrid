"""
A AYON Events listener to push changes to Shotgrid.

This service will continually run and query the AYON Events Server in order to
enroll the events of topic `entity.folder` and `entity.task` when any of the
two are `created`, `renamed` or `deleted`.
"""
import sys
import time
from datetime import timedelta
import socket
import traceback

import arrow

import ayon_api
import shotgun_api3

from ayon_shotgrid_hub import AyonShotgridHub
from constants import (
    COMMENTS_SYNC_TIMEOUT,
    SHOTGRID_COMMENTS_TOPIC,
    COMMENTS_SYNC_INTERVAL
)

from utils import get_logger
from service_base import (
    CONNECTION_ERRORS,
    EVENT_RETRY_DELAY,
    ErrorBackoff,
    ServiceConfig,
    set_event_failed,
)


class ShotgridTransmitter:
    log = get_logger(__file__)
    _sg: shotgun_api3.Shotgun = None

    def __init__(self):
        """ Ensure both AYON and Shotgrid connections are available.

        Set up common needed attributes and handle shotgrid connection
        closure via signal handlers.

        Args:
            func (Callable, None): In case we want to override the default
                function we cast to the processed events.
        """
        self.log.info("Initializing the Shotgrid Transmitter.")

        self._cached_hubs = {}
        try:
            self.config = ServiceConfig.from_server()
        except Exception:
            self.log.error("Unable to get Addon settings from the server.")
            raise

        self.sg_url = self.config.sg_url
        self.sg_project_code_field = self.config.sg_project_code_field
        self.sg_script_name = self.config.sg_script_name
        self.sg_polling_frequency = self.config.polling_frequency

    def get_sg_connection(self):
        """Ensure we can talk to AYON and Shotgrid.

        Start connections to the APIs and catch any possible error, we abort if
        this steps fails for any reason.
        """

        if self._sg is None:
            try:
                self._sg = self.config.create_sg_session()
            except Exception:
                self.log.error("Unable to create Shotgrid Session.")
                raise
            return self._sg

        try:
            self._sg.connect()

        except Exception:
            self.log.error("Unable to connect to Shotgrid.")
            raise

        return self._sg

    def start_processing(self):
        """ Main loop querying AYON for `entity.*` events.

        We enroll to events that `created`, `deleted` and `renamed`
        on AYON `entity` to replicate the event in Shotgrid.
        """
        events_we_care = [
            "entity.task.created",
            "entity.task.deleted",
            "entity.task.renamed",
            "entity.task.create",
            "entity.task.assignees_changed",
            "entity.task.attrib_changed",
            "entity.task.label_changed",
            "entity.task.status_changed",
            "entity.task.tags_changed",
            "entity.folder.created",
            "entity.folder.deleted",
            "entity.folder.renamed",
            "entity.folder.attrib_changed",
            "entity.folder.label_changed",
            "entity.folder.status_changed",
            "entity.folder.tags_changed",
            "entity.version.created",
            "entity.version.status_changed",
            "entity_list.created",
            "entity_list.changed",
            "entity_list.deleted",
            "reviewable.created",
            "flow.version.mediapath"
        ]

        backoff = ErrorBackoff()
        last_comments_sync = None
        while True:
            now = time.monotonic()
            if (
                last_comments_sync is None
                or now - last_comments_sync > COMMENTS_SYNC_INTERVAL
            ):
                last_comments_sync = now
                try:
                    self._sync_comments()
                except CONNECTION_ERRORS as exc:
                    self.log.error(
                        f"Unable to sync comments to Shotgrid ({exc})."
                    )
                except Exception:
                    self.log.error(
                        "Unable to sync comments to Shotgrid.", exc_info=True
                    )

            event = None
            project_name = None
            try:
                # enrolling only events which were not created by any
                # of service users so loopback is avoided
                event = ayon_api.enroll_event_job(
                    events_we_care,
                    "shotgrid.push",
                    socket.gethostname(),
                    ignore_sender_types=["shotgrid"],
                    description=(
                        "Handle AYON entity changes and "
                        "sync them to Shotgrid."
                    ),
                    max_retries=2
                )

                if not event:
                    backoff.reset()
                    time.sleep(self.sg_polling_frequency)
                    continue

                source_event = ayon_api.get_event(event["dependsOn"])

                project_name = source_event["project"]

                if project_name not in self._get_sync_project_names():
                    # This should never happen since we only fetch events of
                    # projects we have shotgridPush enabled; but just in case
                    # The event happens when after we deleted a project in
                    # AYON.
                    self.log.info(
                        f"Project {project_name} does not exist in AYON "
                        "or does not have the `shotgridPush` attribute set, "
                        f"ignoring event {event}."
                    )
                    ayon_api.update_event(
                        event["id"],
                        project_name=project_name,
                        status="finished"
                    )
                    continue

                hub = self._get_hub(project_name)
                hub.react_to_ayon_event(source_event)

                self.log.info("Event has been processed... setting to finished!")
                ayon_api.update_event(
                    event["id"],
                    project_name=project_name,
                    status="finished"
                )
                backoff.reset()

            except Exception:
                self.log.error("Error processing event.", exc_info=True)
                if event:
                    set_event_failed(
                        event["id"],
                        "An error occurred while processing the event.",
                        traceback.format_exc(),
                        project_name=project_name,
                    )
                    time.sleep(EVENT_RETRY_DELAY)
                else:
                    # Nothing enrolled: AYON is unreachable, wait longer
                    # after each attempt.
                    backoff.wait()

    def _get_sync_project_names(self):
        """Get project names that are enabled for SG sync."""
        ayon_projects = ayon_api.get_projects(fields=["name", "attrib"])

        project_names = []
        for project in ayon_projects:
            if project["attrib"].get("shotgridPush"):
                project_names.append(project["name"])

        return project_names

    def _get_hub(self, project_name):
        hub = self._cached_hubs.get(project_name)

        if not hub:
            ay_project = ayon_api.get_project(project_name)
            project_code = ay_project["code"]

            settings = ayon_api.get_service_addon_settings(project_name)
            sett_custom_attribs_map = (settings["compatibility_settings"]
                                               ["custom_attribs_map"])
            custom_attribs_map = (
                self._prepare_custom_attribs_map(sett_custom_attribs_map)
            )
            custom_attribs_types = (
                self._prepare_custom_attribs_types(sett_custom_attribs_map)
            )
            sg_enabled_entities = (
                settings["compatibility_settings"]["shotgrid_enabled_entities"]
            )

            hub = AyonShotgridHub(
                self.get_sg_connection(),
                project_name,
                project_code,
                sg_project_code_field=self.sg_project_code_field,
                custom_attribs_map=custom_attribs_map,
                custom_attribs_types=custom_attribs_types,
                sg_enabled_entities=sg_enabled_entities,
            )

            # Do not cache the hub object
            # if the SG project does not exist (yet?).
            # This is to force refresh on next event.
            if hub.sg_project is not None:
                self._cached_hubs[project_name] = hub

        return hub

    def _sync_comments(self):
        """Checks if no other syncing is runnin or when last successful ran."""
        any_in_progress = self._cleanup_in_progress_comment_events()
        if any_in_progress:
            return

        hubs_for_comment_syncing, failed_projects = (
            self._hubs_for_comment_syncing()
        )
        if not hubs_for_comment_syncing and not failed_projects:
            return

        now = arrow.utcnow()
        activities_after_date = None

        last_finished_event = self._get_last_finished_event()
        if last_finished_event is not None:
            created_at = arrow.get(
                last_finished_event["createdAt"]
            ).to("local")
            delta = now - created_at
            if delta.total_seconds() < COMMENTS_SYNC_INTERVAL:
                return
            activities_after_date = created_at

        if activities_after_date is None:
            activities_after_date = now - timedelta(days=5)

        response = ayon_api.dispatch_event(
            SHOTGRID_COMMENTS_TOPIC,
            description=(
                "Synchronizing comments from AYON to SG."
            ),
            summary=None,
            payload={},
            # Finished only once every project synced: the next run starts
            # from the last finished run, also after a crash.
            finished=False,
            store=True,
        )
        if isinstance(response, str):
            event_id = response
        else:
            event_id = response["id"]

        synced_comments = 0
        for hub in hubs_for_comment_syncing:
            # One project failing (Flow project removed, permissions...)
            # must not stop comment sync for the other projects.
            try:
                synced_comments += hub.sync_comments(activities_after_date)
            except CONNECTION_ERRORS as exc:
                failed_projects.append(hub.project_name)
                self.log.warning(
                    f"Failed to sync comments of project {hub.project_name} "
                    f"({exc})."
                )
            except Exception:
                failed_projects.append(hub.project_name)
                self.log.warning(
                    f"Failed to sync comments of project {hub.project_name}.",
                    exc_info=True,
                )

        if failed_projects:
            description = (
                "Failed to synchronize comments from AYON to SG for "
                f"projects: {', '.join(failed_projects)}."
            )
        else:
            description = "Synchronized comments from AYON to SG."

        ayon_api.update_event(
            event_id,
            description=description,
            status="failed" if failed_projects else "finished",
            payload={"synced_comments": synced_comments},
        )

    def _hubs_for_comment_syncing(
        self,
    ) -> tuple[list[AyonShotgridHub], list[str]]:
        """Hubs of projects with Notes sync enabled.

        Returns:
            tuple[list[AyonShotgridHub], list[str]]: The hubs, and the names
                of projects whose hub could not be created.
        """
        hubs_for_comment_syncing = []
        failed_projects = []
        for project_name in self._get_sync_project_names():
            try:
                hub = self._get_hub(project_name)
            except CONNECTION_ERRORS as exc:
                failed_projects.append(project_name)
                self.log.warning(
                    f"Unable to prepare comment sync of {project_name} "
                    f"({exc})."
                )
                continue
            except Exception:
                failed_projects.append(project_name)
                self.log.warning(
                    f"Unable to prepare comment sync of {project_name}.",
                    exc_info=True,
                )
                continue
            if "Note" in hub.sg_enabled_entities:
                hubs_for_comment_syncing.append(hub)

        return hubs_for_comment_syncing, failed_projects

    def _cleanup_in_progress_comment_events(self) -> bool:
        """Clean stuck or hard failed synchronizations"""
        # Runs are created pending, an interrupted run stays pending.
        in_progress_events = list(ayon_api.get_events(
            topics={SHOTGRID_COMMENTS_TOPIC},
            statuses={"pending", "in_progress"},
            fields={"id", "createdAt"}
        ))

        any_in_progress = False
        now = arrow.utcnow()
        for event in in_progress_events:
            created_at = arrow.get(event["createdAt"]).to("local")
            delta = now - created_at
            if delta.total_seconds() < COMMENTS_SYNC_TIMEOUT:
                any_in_progress = True
            else:
                ayon_api.update_event(
                    event["id"],
                    status="failed",
                )
        return any_in_progress

    def _get_last_finished_event(self):
        """Finds last successful run of comments synching to SG."""
        finished_events = list(ayon_api.get_events(
            topics={SHOTGRID_COMMENTS_TOPIC},
            statuses={"finished"},
            limit=1,
            order=ayon_api.SortOrder.descending,
        ))
        for event in finished_events:
            return event
        return None

    def _prepare_custom_attribs_map(
        self,
        custom_attribs_map: dict[str, str]
    ) -> dict[str, str]:
        """Returns dict of synced AYON attributes to SG attribute."""
        custom_attribs = {
            attr["ayon"]: attr["sg"]
            for attr in custom_attribs_map
            if attr["sg"]
        }
        custom_attribs.update({
            "status": "status_list",
            "tags": "tags",
            "assignees": "task_assignees"
        })

        return custom_attribs

    def _prepare_custom_attribs_types(
        self,
        custom_attribs_map: dict[str, str]
    ) -> dict[str, tuple[str, str]]:
        """Returns dict of tuples with data types of synced attributes."""
        return {
            attr["sg"]: (attr["type"], attr["scope"])
            for attr in custom_attribs_map
            if attr["sg"]
        }


def service_main():
    ayon_api.init_service()
    ayon_api.set_sender_type("shotgrid")

    shotgrid_transmitter = ShotgridTransmitter()
    sys.exit(shotgrid_transmitter.start_processing())
