"""
A Shotgrid Events listener processor for AYON.

This service will continually run and query the AYON Events Server in orther to
entroll the events of topic `shotgrid.leech` to perform processing of Shotgrid
related events.
"""
import os
import sys
from pprint import pformat
import time
import types
import socket
import importlib.machinery
import traceback

import ayon_api
import shotgun_api3

import validate
from utils import get_logger
from service_base import (
    EVENT_RETRY_DELAY,
    ErrorBackoff,
    ServiceConfig,
    set_event_failed,
)


class ShotgridProcessor:
    _sg: shotgun_api3.Shotgun = None
    _RETRIGGERED_TOPIC = "shotgrid.event.retriggered"
    log = get_logger(__file__)

    def __init__(self):
        """A class to process AYON events of `shotgrid.event` topic.

        These events contain an "action" key in the payload, which is
        used to match to any handler that has REGISTER_EVENT_TYPE attribute.

        For example, the `handlers/project_sync.py` will be triggered whenever
        an event has the action "create-project", since it has the following
        constant declared `REGISTER_EVENT_TYPE = ["create-project"]`.

        New handlers can be added to the `handlers` directory and as long as they
        have `REGISTER_EVENT_TYPE` declared, if an event with said action is pending,
        it will be triggered, this directory is traversed upon initialization.

        In order for this service to work, the settings for the Addon have to be
        populated in 'AYON > Studio Settings > Shotgrid'.
        """
        self.log.info("Initializing the Shotgrid Processor.")

        self.handlers_map = None

        try:
            self.config = ServiceConfig.from_server()
            self.settings = self.config.settings
            self.sg_url = self.config.sg_url
            self.sg_project_code_field = self.config.sg_project_code_field
            self.sg_script_name = self.config.sg_script_name
            self.sg_polling_frequency = self.config.polling_frequency

            sg_connection = self.get_sg_connection()

            self.custom_attribs_map = self.config.custom_attribs_map
            self.custom_attribs_types = self.config.custom_attribs_types
            self.sg_enabled_entities = self.config.sg_enabled_entities

        except Exception:
            self.log.error("Unable to get Addon settings from the server.")
            self.log.error(traceback.format_exc())
            raise

        # Validation
        try:
            validate.validate_projects_sync(
                sg_connection,
                self.sg_enabled_entities,
                log=self.log
            )
            validate.validate_custom_attribs_map(
                sg_connection,
                self.settings["compatibility_settings"]["custom_attribs_map"],
                log=self.log,
            )

        except ValueError as error:
            self.log.error(
                "The sync service cannot start properly due to invalid "
                "configuration. Adjust it and restart the services."
            )
            self.log.error(error)
            raise SystemExit from error

        self.handlers_map = self._get_handlers()
        if not self.handlers_map:
            self.log.error("No handlers found for the processor, aborting.")

    def _get_handlers(self):
        """ Import the handlers found in the `handlers` directory.

        Scan the `handlers` directory and build a dictionary with
        each `REGISTER_EVENT_TYPE` found in importable Python files,
        wich get stored as a list, since several handlers could be
        triggered by the same event type.
        """
        handlers_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "handlers"
        )
        handlers_dict = {}

        for root, handlers_directories, handler_files in os.walk(handlers_dir):
            for handler in handler_files:
                if handler.endswith(".py") and not handler.startswith((".", "_")):
                    module_name = str(handler.replace(".py", ""))
                    module_obj = types.ModuleType(module_name)

                    module_loader = importlib.machinery.SourceFileLoader(
                        module_name,
                        os.path.join(root, handler)
                    )
                    module_loader.exec_module(module_obj)
                    register_event_types = module_obj.REGISTER_EVENT_TYPE

                    for event_type in register_event_types:
                        handlers_dict.setdefault(
                            event_type, []
                        ).append(module_obj)

        return handlers_dict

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
        """Enroll AYON events of topic `shotgrid.event`

        We query AYON Events in search of unfinished `shotgrid.event` events,
        these events must an `action` key in their `payload` in order to be
        processed, that `action` is the one used to match with a `handler`'s
        `REGISTER_EVENT_TYPE` attribute.

        For example, an event that has `{"action": "create-project"}` payload,
        will trigger the `handlers/project_sync.py` since that one has the
        attribute REGISTER_EVENT_TYPE = ["create-project"]
        """
        backoff = ErrorBackoff()
        while True:
            event = None
            try:
                event = ayon_api.enroll_event_job(
                    "shotgrid.event*",
                    "shotgrid.proc",
                    socket.gethostname(),
                    description="Enrolling to any `shotgrid.event` Event...",
                    max_retries=2,
                    sequential=True,
                )

                if not event:
                    backoff.reset()
                    time.sleep(self.sg_polling_frequency)
                    continue

                backoff.reset()
                if event["status"] == "in_progress":
                    # A job returned to this host is left over from an
                    # interrupted processor. Fail it so enrollment counts
                    # the next attempt against the existing retry limit.
                    ayon_api.update_event(
                        event["id"],
                        status="failed",
                        description="Processor interrupted while processing this event.",
                    )
                    continue

                if not self._process_event(event):
                    # Give a short Flow or AYON hiccup time to pass before
                    # the server offers the failed event again.
                    time.sleep(EVENT_RETRY_DELAY)

            except Exception:
                self.log.error("Unable to process events.", exc_info=True)
                if event:
                    set_event_failed(
                        event["id"],
                        "An error occurred while processing the event.",
                        traceback.format_exc(),
                    )
                    time.sleep(EVENT_RETRY_DELAY)
                else:
                    # Nothing enrolled: AYON is unreachable, wait longer
                    # after each attempt.
                    backoff.wait()

    def _process_event(self, event) -> bool:
        """Run the handlers registered for an enrolled event.

        Returns:
            bool: Whether all handlers succeeded.
        """
        # Get source event because it is having payload to process
        source_event = ayon_api.get_event(event["dependsOn"])
        payload = source_event["payload"]
        summary = source_event["summary"]

        if source_sg_event_id := summary.get("sg_event_id"):
            event_id_text = (
                f". Shotgrid Event ID: {source_sg_event_id}."
            )
        else:
            event_id_text = "."

        if not payload:
            # TODO: maybe remove this - unrealistic scenario
            ayon_api.update_event(
                event["id"],
                description=(
                    f"Unable to process the event{event_id_text} > "
                    f"<{source_event['id']}> since it has no "
                    "Shotgrid Payload!"
                ),
                status="finished"
            )
            return True

        failed = False
        for handler in self.handlers_map.get(payload["action"], []):
            # If theres any handler "subscribed" to this event type..
            try:
                self.log.info(f"Running the Handler {handler}")
                ayon_api.update_event(
                    event["id"],
                    description=(
                        "Processing event with Handler "
                        f"{payload['action']}..."
                    ),
                    status="in_progress",
                )
                self.log.debug(
                    f"processing event {pformat(payload)}")
                handler.process_event(
                    self,
                    payload,
                )
            except Exception:
                failed = True
                self.log.error(
                    f"Unable to process handler {handler.__name__}",
                    exc_info=True
                )
                set_event_failed(
                    event["id"],
                    f"An error occurred while processing{event_id_text}",
                    traceback.format_exc(),
                )

        if failed:
            return False

        self.log.info(
            "Event has been processed... setting to finished!")

        ayon_api.update_event(
            event["id"],
            description=f"Event processed successfully{event_id_text}",
            status="finished",
        )
        return True


def service_main():
    ayon_api.init_service()
    ayon_api.set_sender_type("shotgrid")

    shotgrid_processor = ShotgridProcessor()
    sys.exit(shotgrid_processor.start_processing())
