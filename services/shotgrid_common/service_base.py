"""Utilities, Flow session and error handling shared by the services.
"""
import dataclasses
import time
from typing import Any, Dict, List, Optional, Tuple

import ayon_api
import requests
import shotgun_api3

import validate
from utils import get_logger


log = get_logger(__file__)

DEFAULT_POLLING_FREQUENCY = 10

# Pause after an event failed, before the server offers the next one. Event
# failures do not grow the error backoff: one bad event must not slow down
# the events after it.
EVENT_RETRY_DELAY = 2

CONNECTION_ERRORS = (
    ConnectionError,
    TimeoutError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    ayon_api.exceptions.ServerError,
)

# AYON entity fields synced next to the custom attributes from settings.
BUILTIN_ATTRIBS_MAP = {
    "status": "status_list",
    "tags": "tags",
    "assignees": "task_assignees",
}


def get_custom_attribs_map(
    settings: Dict[str, Any],
    include_builtins: bool = True,
) -> Dict[str, str]:
    """Map AYON attribute names to Flow field names from addon settings.

    Args:
        settings (dict): The addon settings.
        include_builtins (bool): Add status, tags and assignees.

    Returns:
        dict[str, str]: AYON attribute name to Flow field name.
    """
    attribs_map = {
        attr["ayon"]: attr["sg"]
        for attr in settings["compatibility_settings"]["custom_attribs_map"]
        if attr["sg"]
    }
    if include_builtins:
        attribs_map.update(BUILTIN_ATTRIBS_MAP)
    return attribs_map


def get_custom_attribs_types(
    settings: Dict[str, Any],
) -> Dict[str, Tuple[str, List[str]]]:
    """Map Flow field names to their data type and entity scope."""
    return {
        attr["sg"]: (attr["type"], attr["scope"])
        for attr in settings["compatibility_settings"]["custom_attribs_map"]
        if attr["sg"]
    }


@dataclasses.dataclass
class ServiceConfig:
    """Addon settings and Flow credentials a service needs to run."""

    settings: Dict[str, Any]
    sg_url: str
    sg_script_name: str
    sg_api_key: str
    sg_project_code_field: str
    polling_frequency: int

    @classmethod
    def from_server(
        cls, project_name: Optional[str] = None
    ) -> "ServiceConfig":
        """Read the addon settings and the Flow script key from AYON.

        Raises:
            ValueError: When the Flow URL, script name or key is missing.
        """
        settings = ayon_api.get_service_addon_settings(project_name)
        service_settings = settings["service_settings"]

        shotgrid_secret = ayon_api.get_secret(service_settings["script_key"])

        # A list is returned when the secret name is empty.
        if isinstance(shotgrid_secret, list):
            raise ValueError(
                "Shotgrid API Key not found. Make sure to set it in the "
                "Addon System settings. "
                "`ayon+settings://shotgrid/service_settings/script_key`"
            )

        sg_api_key = shotgrid_secret.get("value")
        if not sg_api_key:
            raise ValueError(
                "Shotgrid API Key not found. Make sure to set it in the "
                "Addon System settings."
            )

        sg_script_name = service_settings["script_name"]
        if not sg_script_name:
            raise ValueError(
                "Shotgrid Script Name not found. Make sure to set it in "
                "the Addon System settings."
            )

        sg_url = settings["shotgrid_server"]
        if not sg_url:
            raise ValueError(
                "Shotgrid URL is missing in settings, check "
                "'AYON > Studio Settings > Shotgrid'"
            )

        try:
            polling_frequency = int(service_settings["polling_frequency"])
        except (KeyError, TypeError, ValueError):
            polling_frequency = DEFAULT_POLLING_FREQUENCY

        return cls(
            settings=settings,
            sg_url=sg_url,
            sg_script_name=sg_script_name,
            sg_api_key=sg_api_key,
            sg_project_code_field=settings["shotgrid_project_code_field"],
            polling_frequency=polling_frequency,
        )

    @property
    def ssl_validation(self) -> bool:
        return not self.settings.get("shotgrid_no_ssl_validation", False)

    @property
    def sg_enabled_entities(self) -> List[str]:
        return (
            self.settings["compatibility_settings"]
            ["shotgrid_enabled_entities"]
        )

    @property
    def custom_attribs_map(self) -> Dict[str, str]:
        return get_custom_attribs_map(self.settings)

    @property
    def custom_attribs_types(self) -> Dict[str, Tuple[str, List[str]]]:
        return get_custom_attribs_types(self.settings)

    def create_sg_session(self) -> shotgun_api3.Shotgun:
        """Open a connected Flow session with the script credentials."""
        if not self.ssl_validation:
            # The session reads the flag from the `shotgun` module.
            shotgun_api3.shotgun.NO_SSL_VALIDATION = True
            log.info("SSL validation is disabled.")

        validate.validate_sg_url(self.sg_url, verify=self.ssl_validation)
        sg_session = shotgun_api3.Shotgun(
            self.sg_url,
            script_name=self.sg_script_name,
            api_key=self.sg_api_key,
        )
        sg_session.connect()
        return sg_session


class ErrorBackoff:
    """Wait longer after each consecutive error, up to a limit.

    Keeps a service from hammering AYON or Flow while one of them is down,
    and from flooding the logs with the same traceback.
    """

    def __init__(self, initial: float = 2.0, maximum: float = 60.0):
        self._initial = initial
        self._maximum = maximum
        self._delay = initial

    @property
    def delay(self) -> float:
        return self._delay

    def wait(self):
        time.sleep(self._delay)
        self._delay = min(self._delay * 2, self._maximum)

    def reset(self):
        self._delay = self._initial


def set_event_failed(
    event_id: str,
    description: str,
    message: str,
    project_name: Optional[str] = None,
):
    """Mark an enrolled AYON event as failed, without raising.

    The event is marked failed so the server can offer it again (up to its
    retry limit). When AYON itself is unreachable this only logs.
    """
    kwargs = {}
    if project_name:
        kwargs["project_name"] = project_name
    try:
        ayon_api.update_event(
            event_id,
            status="failed",
            description=description,
            payload={"message": message},
            **kwargs,
        )
    except Exception:
        log.warning(
            f"Unable to mark event {event_id} as failed.", exc_info=True
        )
