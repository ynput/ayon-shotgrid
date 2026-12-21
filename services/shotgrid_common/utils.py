import os
import datetime
import json
import mimetypes
import hashlib
import logging
import collections
import math
import re
import tempfile
from typing import Dict, Optional, Union, Any, List

import ayon_api

from constants import (
    AYON_SHOTGRID_ATTRIBUTES_MAP,
    CUST_FIELD_CODE_ID,
    CUST_FIELD_CODE_SYNC,
    SG_COMMON_ENTITY_FIELDS,
    SG_PROJECT_ATTRS,
    SHOTGRID_ID_ATTRIB,
    SHOTGRID_TYPE_ATTRIB,
    AYON_SHOTGRID_ENTITY_TYPE_MAP,
    COMMENTS_PARENTING_ORDER
)

from ayon_api.entity_hub import (
    ProjectEntity,
    TaskEntity,
    FolderEntity,
    VersionEntity,
)
from ayon_api.utils import slugify_string
from ayon_api import get_attributes_for_type

import shotgun_api3


_loggers = {}


def get_logger(name: str) -> logging.Logger:
    """Return a logger instance with the given name."""
    if name in _loggers:
        return _loggers[name]

    # get environment variable DEBUG level
    log_level = os.environ.get("LOGLEVEL", "INFO").upper()

    logger = logging.Logger(name)
    _loggers[name] = logger
    # create console handler and set level to debug
    ch = logging.StreamHandler()
    ch.setLevel(log_level)

    formatting_str = (
        "%(asctime)s.%(msecs)03d %(levelname)s: %(message)s"
    )

    if log_level == "DEBUG":
        formatting_str = (
            "%(asctime)s.%(msecs)03d | %(module)s | %(funcName)s | "
            "%(levelname)s: %(message)s"
        )

    # create formatter
    formatter = logging.Formatter(
        fmt=formatting_str,
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # add formatter to ch
    ch.setFormatter(formatter)

    # add ch to logger
    logger.addHandler(ch)

    return logger


# create logger
log = get_logger(__name__)

# An AYON mention in comment markdown: `[Label](user:name)`
MENTION_LINK_REGEX = re.compile(r"\[([^\]]*)\]\(user:([\w.\-]+)\)")


def get_comment_file_name(comment_file: dict) -> str:
    """File name of an AYON comment attachment, without folders.

    Annotations from AYON store a path as the file name.
    """
    return comment_file["filename"].split("/")[-1]


def get_comment_sync_state(body: str, activity_data: dict) -> dict:
    """The comment content compared between syncs with Shotgrid.

    Stored as `sg_synced` in the comment data after each sync, in either
    direction. A comment whose text and files still match was not changed
    in AYON since, so nothing is pushed back (a pushed Note would otherwise
    be pushed again on every sync).

    The files map each AYON file id to its Shotgrid Attachment id, recorded
    where the sync knows it. Here it is not known (None), and Attachments
    with an unknown id are never removed from Shotgrid.

    Args:
        body (str): The comment text.
        activity_data (dict): The comment data, holding its files.

    Returns:
        dict: The comment text and its files.
    """
    return {
        "body": body,
        "files": {
            comment_file["id"]: None
            for comment_file in activity_data.get("files") or []
        },
    }


def get_event_hash(event_topic: str, event_id: int) -> str:
    """Create a SHA-256 hash from the event topic and event ID.

    Arguments:
        event_topic (str): The event topic.
        event_id (int): The event ID.

    Returns:
        str: The SHA-256 hash.
    """
    data = {
        "event_topic": event_topic,
        "event_id": event_id,
    }
    json_data = json.dumps(data)
    return hashlib.sha256(json_data.encode("utf-8")).hexdigest()


def _sg_to_ay_dict(
    sg_entity: dict,
    project_code_field: str,
    custom_attribs_map: dict,
    default_task_type: str,
) -> dict:
    """Morph a ShotGrid entity dict into an ayon-api Entity Hub compatible one.

    Create a dictionary that follows the AYON Entity Hub schema and handle edge
    cases so it's ready for AYON consumption.

    Folders: https://github.com/ynput/ayon-python-api/blob/30d702618b58676c3708f09f131a0974a92e1002/ayon_api/entity_hub.py#L2397  # noqa
    Tasks: https://github.com/ynput/ayon-python-api/blob/30d702618b58676c3708f09f131a0974a92e1002/ayon_api/entity_hub.py#L2579  # noqa

    Args:
        sg_entity (dict): Shotgun Entity dict representation.
        project_code_field (str): The ShotGrid project code field.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
        default_task_type (str): The default task type to use if none is found.
    """
    ay_entity_type = "folder"
    task_type = None
    folder_type = None
    root_level_attributes = {"status", "assignees", "tags"}

    if sg_entity["type"] == "Task":
        ay_entity_type = "task"
        if not sg_entity["step"]:
            log.debug(
                f"Task {sg_entity} has no Pipeline Step assigned. "
                "Task type set from settings."
            )
            task_type = default_task_type
        else:
            task_type = sg_entity["step.Step.code"]

        label = sg_entity["content"]

        if not label and not task_type:
            raise ValueError(f"Unable to parse Task {sg_entity}")

        if label:
            name = slugify_string(label)
        else:
            name = slugify_string(task_type)

    elif sg_entity["type"] == "Project":
        label = sg_entity[project_code_field] or "missing_project_name"
        name = slugify_string(label, min_length=0)
    elif sg_entity["type"] == "Version":
        ay_entity_type = "version"
        name = slugify_string(sg_entity["code"], min_length=0)
        label = sg_entity["code"]
    elif sg_entity["type"] in ["Note", "Reply"]:
        ay_entity_type = "comment"
        content = sg_entity["content"] or ""
        name = slugify_string(content, min_length=0)
        label = content
    elif sg_entity["type"] == "Playlist":
        ay_entity_type = "entity_list"
        name = slugify_string(sg_entity["code"], min_length=0)
        label = sg_entity["code"]
    else:
        name = slugify_string(sg_entity["code"], min_length=0)
        label = sg_entity["code"]
        folder_type = sg_entity["type"]

    sg_ay_dict = {
        "type": ay_entity_type,
        "label": label,
        "name": name,
        "attribs": {
            SHOTGRID_ID_ATTRIB: sg_entity["id"],
            SHOTGRID_TYPE_ATTRIB: sg_entity["type"],
        },
        "data": {
            # We store the ShotGrid ID and the Sync status in the data
            # dictionary so we can easily access them when needed
            # And avoid any conflicts with the AYON attributes we only set
            # sync status to "Failed" if the ID is not set
            CUST_FIELD_CODE_SYNC: (
                sg_entity.get(CUST_FIELD_CODE_SYNC)
                if sg_entity.get(CUST_FIELD_CODE_ID)
                else "Failed"
            ),
            CUST_FIELD_CODE_ID: sg_entity.get(CUST_FIELD_CODE_ID),
        }
    }

    if sg_entity["type"] == "Shot" and sg_entity.get("sg_sequence"):
        sg_ay_dict["data"]["sg_sequence"] = sg_entity["sg_sequence"]

    if custom_attribs_map:
        for ay_attrib, sg_attrib in custom_attribs_map.items():

            # If no value in SG entity skip
            sg_value = sg_entity.get(f"sg_{sg_attrib}", sg_entity.get(sg_attrib, None))

            if sg_value is None:
                continue

            if ay_attrib in root_level_attributes:
                sg_ay_dict[ay_attrib] = sg_value
            else:
                sg_ay_dict["attribs"][ay_attrib] = sg_value

    if task_type:
        sg_ay_dict["task_type"] = task_type
    elif folder_type:
        sg_ay_dict["folder_type"] = folder_type

    return sg_ay_dict


def create_ay_fields_in_sg_entities(
    sg_session: shotgun_api3.Shotgun,
    sg_entities: list,
    custom_attribs_map: dict,
    custom_attribs_types: dict
):
    """Create AYON fields in ShotGrid entities.

    Some fields need to exist in the ShotGrid Entities, mainly the `sg_ayon_id`
    and `sg_ayon_sync_status` for the correct operation of the handlers.

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a ShotGrid API Session.
        sg_entities (list): List of ShotGrid entities to create the fields in.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
        custom_attribs_types (dict): Dictionary that contains a tuple for each
            attribute containing the type of data and the scope of the attribute.
    """
    for sg_entity_type in sg_entities:
        get_or_create_sg_field(
            sg_session,
            sg_entity_type,
            "Ayon ID",
            "text",
            CUST_FIELD_CODE_ID,
        )

        get_or_create_sg_field(
            sg_session,
            sg_entity_type,
            "Ayon Sync Status",
            "list",
            CUST_FIELD_CODE_SYNC,
            field_properties={
                "name": "Ayon Sync Status",
                "description": "The Synchronization status with AYON.",
                "valid_values": ["Synced", "Failed", "Skipped"],
            }
        )

        # Add custom attributes to entity
        create_ay_custom_attribs_in_sg_entity(
            sg_session,
            sg_entity_type,
            custom_attribs_map,
            custom_attribs_types
        )


def create_ay_custom_attribs_in_sg_entity(
    sg_session: shotgun_api3.Shotgun,
    sg_entity_type: str,
    custom_attribs_map: dict,
    custom_attribs_types: dict
):
    """Create AYON custom attributes in ShotGrid entities.

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a ShotGrid API Session.
        sg_entities (list): List of ShotGrid entities to create the fields in.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
        custom_attribs_types (dict): Dictionary that contains a tuple for each
            attribute containing the type of data and the scope of the
            attribute.
    """
    attrs_data = ayon_api.get_attributes_schema().get("attributes", [])
    attrs_data_map = {attr["name"]: attr for attr in attrs_data}

    # Add all the custom attributes
    for sg_attrib in custom_attribs_map.values():

        data_scope = custom_attribs_types.get(sg_attrib)
        if not data_scope:
            continue

        data_type, ent_scope = data_scope

        # If SG entity type is not in the scope set on the attribute, skip it
        if sg_entity_type not in ent_scope:
            continue

        field_type = AYON_SHOTGRID_ATTRIBUTES_MAP[data_type]["name"]

        # First we simply validate whether the built-in attribute
        # already exists in the SG entity
        exists = check_sg_attribute_exists(
            sg_session,
            sg_entity_type,
            sg_attrib,
        )
        # If it doesn't exist, we create a custom attribute on the
        # SG entity by prefixing it with "sg_"
        if not exists:
            field_properties = None
            if field_type == "list":
                attr = attrs_data_map.get(sg_attrib, {}).get("data", {})
                field_properties = {
                    "valid_values": [value["value"] for value in attr.get("enum", [])]
                }

            get_or_create_sg_field(
                sg_session,
                sg_entity_type,
                sg_attrib,
                field_type,
                field_properties=field_properties,
            )


def create_ay_fields_in_sg_project(
    sg_session: shotgun_api3.Shotgun,
    custom_attribs_map: dict,
    custom_attribs_types: dict
):
    """Create AYON Project fields in ShotGrid.

    This will create Project Unique attributes into ShotGrid.

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a ShotGrid API Session.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
        custom_attribs_types (dict): Dictionary that contains a tuple for each
            attribute containing the type of data and the scope of the
            attribute.
    """
    ayon_attribs_mapping = {
        attr_name: attr_dict["type"]
        for attr_name, attr_dict in get_attributes_for_type("folder").items()
    }
    for attribute, attribute_values in SG_PROJECT_ATTRS.items():
        sg_field_name = attribute_values["name"]
        sg_field_code = attribute_values["sg_field"]
        sg_field_type = attribute_values.get("type")
        sg_field_properties = {}

        if not sg_field_type:
            sg_field_type = ayon_attribs_mapping.get(attribute)

        if sg_field_type == "checkbox":
            sg_field_properties = {"default_value": False}

        get_or_create_sg_field(
            sg_session,
            "Project",
            sg_field_name,
            sg_field_type,
            field_code=sg_field_code,
            field_properties=sg_field_properties
        )

        # Add custom attributes to project
        create_ay_custom_attribs_in_sg_entity(
            sg_session,
            "Project",
            custom_attribs_map,
            custom_attribs_types
        )


def create_sg_entities_in_ay(
    project_entity: ProjectEntity,
    sg_session: shotgun_api3.Shotgun,
    shotgrid_project: dict,
    sg_enabled_entities: list,
):
    """Ensure AYON has all the SG Steps (to use as task types) and Folder types.

    Args:
        project_entity (ProjectEntity): The ProjectEntity for a given project.
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        shotgrid_project (dict): The project owning the Tasks.
        sg_enabled_entities (list): The enabled entities.
    """

    # Types of SG entities to ignore as AYON folders
    ignored_folder_types = {"task", "version"}

    # Find ShotGrid Entities that are to be treated as folders
    sg_folder_entities = [
        {"name": entity_type}
        for entity_type, _ in get_sg_project_enabled_entities(
            sg_session,
            shotgrid_project,
            sg_enabled_entities
        ) if entity_type.lower() not in ignored_folder_types
    ]

    new_folder_types = sg_folder_entities + project_entity.folder_types
    # So we can have a specific folder for AssetCategory
    new_folder_types.extend([
        {"name": "AssetCategory"},
        {"name": "Folder"}
    ])

    # Make sure list items are unique
    new_folder_types = list({
        entity['name']: entity
        for entity in new_folder_types
    }.values())
    project_entity.folder_types = new_folder_types

    # Add ShotGrid Statuses to AYON Project Entity
    ay_statuses = {
        status.short_name.lower(): status.name.lower()
        for status in list(project_entity.statuses)
    }
    ay_status_codes = list(ay_statuses.keys())
    ay_status_names = list(ay_statuses.values())
    for sg_entity_type in sg_enabled_entities:
        if sg_entity_type == "Project":
            # Skipping statuses from SG project as they are irrelevant in AYON
            continue
        for status_code, status_name in get_sg_statuses(sg_session, sg_entity_type).items():
            if status_code.lower() in ay_status_codes:
                continue
            # Status names are unique in AYON, also among the ones added
            # here (two entity types can use one name with other codes).
            if status_name.lower() in ay_status_names:
                status_name += " (from SG)"
            if status_name.lower() in ay_status_names:
                log.warning(
                    f"Skipping Shotgrid status '{status_code}', AYON "
                    f"already has a status named '{status_name}'."
                )
                continue
            project_entity.statuses.create(status_name, short_name=status_code)
            ay_status_codes.append(status_code.lower())
            ay_status_names.append(status_name.lower())

    # Add Project task types by querying ShotGrid Pipeline steps
    sg_steps = [
        {"name": step[0], "shortName": step[1]}
        for step in get_sg_pipeline_steps(
            sg_session,
            shotgrid_project,
            sg_enabled_entities
        )
    ]
    new_task_types = sg_steps + project_entity.task_types
    new_task_types = list({
        task['name']: task
        for task in new_task_types
    }.values())
    project_entity.task_types = new_task_types

    return sg_folder_entities, sg_steps


def get_reparenting_from_settings(entity_hub, sg_ay_dict, addon_settings):
    """ AYON settings can change the hierarchy mapping via settings:
    - root_relocate: move the hierarchy in-place under a different root
    - type grouping: group all entities of a same time under a common location.

    Args:
        entity_hub (ayon_api.EntityHub): The project's entity hub.
        parent_entity: Ayon parent entity.
        sg_ay_dict (dict): The ShotGrid entity ready for Ayon consumption.

    Returns:
        dict. The new parent entity if modified by the settings, None otherwise.
    """
    transfer_type = _get_parenting_transfer_type(addon_settings)

    # No re-parenting settings enabled,
    # no hierarchy changes must be made.
    if transfer_type is None:
        return None

    sg_type = sg_ay_dict["folder_type"]

    # AssetCategory is an AYON specific entity type.
    # Apply same logic as Asset when reparenting from SG.
    if sg_type == "AssetCategory":
        sg_type = "Asset"

    folders_and_types = _get_parents_and_types(
        addon_settings,
        transfer_type,
        sg_type
    )

    # No special rules set for this entity type
    # in the settings, no hierarchy changes must be made.
    if not folders_and_types:
        return None

    return _get_special_category(
        entity_hub,
        sg_ay_dict,
        folders_and_types=folders_and_types
    )


def _get_special_category(
    entity_hub,
    sg_ay_dict,
    folders_and_types=None
):
    """Returns or creates special subfolders (shot|sequence|AssetCategory).

    Args:
        entity_hub (ayon_api.EntityHub): The project's entity hub.
        sg_ay_dict (dict): The ShotGrid entity ready for Ayon consumption.
        folders_and_types (deque(([str], [str])))
    Returns:
        (FolderEntity)
    """
    parent_entity = entity_hub.project_entity
    found_folder = None

    if not folders_and_types:
        return parent_entity

    while folders_and_types:
        found_folder = None
        parent = folders_and_types.popleft()
        folder_name, folder_type = parent

        for entity in parent_entity.get_children():
            if (
                entity.folder_type == folder_type
                and entity.name == folder_name
            ):
                parent_entity = entity
                found_folder = entity
                break

        if not found_folder:
            try:
                found_folder = _create_special_category(
                    entity_hub,
                    parent_entity,
                    sg_ay_dict,
                    folder_name,
                    folder_type
                )
                parent_entity = found_folder
            except Exception:
                log.error(f"Unable to create {folder_type}.", exc_info=True)

    return found_folder


def _create_special_category(
    entity_hub,
    parent_entity,
    sg_ay_dict,
    category_name=None,
    folder_type=None
):
    """Creates special subfolders (shot|sequence|AssetCategory) in AYON

    Args:
        entity_hub (ayon_api.EntityHub): The project's entity hub.
        parent_entity: AYON parent entity.
        sg_ay_dict (dict): The ShotGrid entity ready for Ayon consumption.
        category_name (Optional[str]): force this category name
        folder_type (Optional[str]): force this folder type
    Returns:
        (FolderEntity)
    """
    if not folder_type:
        folder_type = slugify_string(sg_ay_dict["folder_type"])
    if not category_name:
        category_name = folder_type.lower()

    category_entity = {
        "label": category_name,
        "name": category_name,
        "attribs": {
            SHOTGRID_ID_ATTRIB: None,
            SHOTGRID_TYPE_ATTRIB: folder_type,
        },
        "parent_id": parent_entity.id,
        "data": {
            CUST_FIELD_CODE_ID: None,
            CUST_FIELD_CODE_SYNC: None,
        },
        "folder_type": folder_type,
    }

    category_entity = entity_hub.add_new_folder(**category_entity)

    log.info(f"Created {folder_type}: {category_entity}")
    return category_entity


def _get_parents_and_types(addon_settings, transfer_type, sg_entity_type):
    """
    Retrieves parent folders and their types based on addon settings,
    transfer type, and ShotGrid entity type. This function returns a deque
    containing tuples of parent description consisted of folder name and type
     for specific ShotGrid entity type.

    Args:
        addon_settings (dict): Dictionary containing addon configurations,
            specifically compatibility settings related to folder parenting.
        transfer_type (FOLDER_REPARENTING_TYPE): 'root_relocate' or
            'type_grouping'
        sg_entity_type (str): ShotGrid entity type used to filter and locate
            appropriate preset in the compatibility settings.

    Returns:
        collections.deque: A deque containing tuples of folder name and folder
            type, derived from the matched presets. If no valid preset is found,
            an empty deque is returned.
    """
    folders_and_types = collections.deque()
    if not transfer_type:
        return folders_and_types

    parents_presets = (addon_settings["compatibility_settings"]
                                     ["folder_parenting"]
                                     [transfer_type])

    if not parents_presets["enabled"]:
        return folders_and_types

    found_preset = None
    for preset in parents_presets["presets"]:
        if preset["filter_by_sg_entity_type"] != sg_entity_type:
            continue
        found_preset = preset
        break

    if not found_preset:
        return folders_and_types

    for parent in found_preset["parents"]:
        folders_and_types.append(
            (parent["folder_name"], parent["folder_type"])
        )

    return folders_and_types

def _get_parenting_transfer_type(addon_settings):
    """Select which workflow is enabled.

    TODO refactor to single object with type selector not two object
    current implementation will be only for development and easier testing

    Returns:
        (str):
            "root_relocate" - keep SG hierachy, put in additional AYON folder
            "type_grouping" - separate SG objects into AYON folders
    """
    compatibility_settings = addon_settings.get("compatibility_settings", {})
    folder_parenting = compatibility_settings.get("folder_parenting", {})

    folder_parenting_options = ("root_relocate", "type_grouping")


    enabled_transfer_type = None
    for transfer_type in folder_parenting_options:
        transfer_type_info = folder_parenting.get(transfer_type, {})
        if transfer_type_info.get("enabled", False):
            if enabled_transfer_type:
                raise RuntimeError(
                    "Both types cannot be enabled. Please disable one."
                )

            enabled_transfer_type = transfer_type

    return enabled_transfer_type


def get_or_create_sg_field(
    sg_session: shotgun_api3.Shotgun,
    sg_entity_type: str,
    field_name: str,
    field_type: str,
    field_code: Optional[str] = None,
    field_properties: Optional[dict] = {}
):
    """Return a field from a ShotGrid Entity or create it if it doesn't exist.

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a ShotGrid API Session.
        sg_entity_type (str): The ShotGrid entity type the field belongs to.
        field_name (str): The ShotGrid field name, displayed in the UI.
        field_type (str): The type of ShotGrid field.
        field_code (Optional[str]): The ShotGrid field code, inferred from the
            the `field_name` if not provided.
        field_properties (Optional[dict]): Some fields allow extra properties,
            these can be defined with this argument.

    Returns:
        attribute_exists (str): The Field name (code).
    """
    if not field_code:
        field_code = f"sg_{field_name.lower().replace(' ', '_')}"

    attribute_exists = check_sg_attribute_exists(
        sg_session, sg_entity_type, field_code)

    if not attribute_exists:
        try:
            attribute_exists = sg_session.schema_field_create(
                sg_entity_type,
                field_type,
                field_name,
                properties=field_properties,
            )
            return attribute_exists
        except Exception:
            log.error(
                "Can't create ShotGrid field "
                f"{sg_entity_type} > {field_code}.",
                exc_info=True
            )

    return attribute_exists


def check_sg_attribute_exists(
    sg_session: shotgun_api3.Shotgun,
    sg_entity_type: str,
    field_code: str,
    check_writable: bool = False,
) -> bool:
    """Validate whether given field code exists under that entity type"""
    try:
        schema_field = sg_session.schema_field_read(
            sg_entity_type,
            field_name=field_code
        )
        # If we are checking whether the attribute can be written to
        # we check the "editable" key in the schema field
        if check_writable:
            is_writable = schema_field[field_code].get(
                "editable", {}).get("value")
            if not is_writable:
                return False

        return schema_field
    except Exception:
        # shotgun_api3.shotgun.Fault: API schema_field_read()
        pass

    return False


def get_sg_entities(
    sg_session: shotgun_api3.Shotgun,
    sg_project: dict,
    sg_enabled_entities: list,
    project_code_field: str,
    custom_attribs_map: dict,
    addon_settings: dict,
    extra_fields: Optional[list] = None,
) -> tuple[dict, dict]:
    """Get all available entities within a ShotGrid Project.

    We check with ShotGrid to see what entities are enabled in a given project,
    then we build two dictionaries, one containing all entities with their ID
    as key and the representation as the value, and another dictionary where we
    store all the children on an entity, the key is the parent entity, and the
    value a list of it's children; all this by querying all the existing
    entities in a project for the enabled entities.

    Note: Asset Categories in ShotGrid aren't entities per se, or at least not
    queryable from the API, so we treat them as folders.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        sg_project (dict): The ShotGrid project to query its entities.
        sg_enabled_entities (list): List of ShotGrid entities to query.
        project_code_field (str): The ShotGrid project code field.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
        addon_settings (dict): Settings
        extra_fields (list): List of extra fields to pass to the query.

    Returns:
        tuple(
            entities_by_id (dict): A dict containing all entities with
                their ID as key.
            entities_by_parent_id (dict): A dict containing all entities
                that have children.
        )

    """
    compatibility_settings = addon_settings.get("compatibility_settings", {})
    default_task_type = compatibility_settings.get("default_task_type")

    query_fields = list(SG_COMMON_ENTITY_FIELDS)

    if extra_fields and isinstance(extra_fields, list):
        query_fields += extra_fields

    for sg_attrib in custom_attribs_map.values():
        query_fields.extend([f"sg_{sg_attrib}", sg_attrib])

    project_enabled_entities = get_sg_project_enabled_entities(
        sg_session,
        sg_project,
        sg_enabled_entities
    )

    if not project_code_field:
        project_code_field = "code"

    sg_ay_dicts = {
        sg_project["id"]: _sg_to_ay_dict(
            sg_project,
            project_code_field,
            custom_attribs_map,
            default_task_type
        ),
    }

    sg_ay_dicts_parents: Dict[str, set] = (
        collections.defaultdict(set)
    )

    for enabled_entity in project_enabled_entities:
        entity_name, parent_field = enabled_entity

        if entity_name == "Reply":  # Reply doesn't have link to project
            continue

        sg_entities = sg_session.find(
            entity_name,
            filters=[["project", "is", sg_project]],
            fields=query_fields,
        )

        for sg_entity in sg_entities:
            parent_id = sg_project["id"]

            if (
                parent_field != "project"
                and sg_entity[parent_field]
                and entity_name != "Asset"
            ):

                sg_parent = sg_entity[parent_field]

                # Parenting in Project tracking settings can
                # point to a non-entity entry (e.g. AYON Sync status).
                # Set parent id only if defined parent is a valid entity.
                if isinstance(sg_parent, dict) and sg_parent.get("id"):
                    parent_id = sg_parent["id"]
                    parent_type = sg_parent["type"]
                    parent_id = f'{parent_type}_{parent_id}'

            # Reparent the current SG Asset under an AssetCategory ?
            elif (
                entity_name == "Asset"
                and sg_entity.get("sg_asset_type")
            ):
                # Asset Categories (sg_asset_type) are not entities
                # (or at least aren't queryable) in ShotGrid
                # thus here we create common folders.
                asset_category = sg_entity["sg_asset_type"]
                # asset category entity name
                cat_ent_name = slugify_string(asset_category).lower()

                if cat_ent_name not in sg_ay_dicts:
                    asset_category_entity = {
                        "label": asset_category,
                        "name": cat_ent_name,
                        "attribs": {
                            SHOTGRID_ID_ATTRIB: slugify_string(
                                asset_category).lower(),
                            SHOTGRID_TYPE_ATTRIB: "AssetCategory",
                        },
                        "data": {
                            CUST_FIELD_CODE_ID: None,
                            CUST_FIELD_CODE_SYNC: None,
                        },
                        "type": "folder",
                        "folder_type": "AssetCategory",
                    }
                    sg_ay_dicts[cat_ent_name] = asset_category_entity
                    sg_ay_dicts_parents[sg_project["id"]].add(cat_ent_name)

                parent_id = cat_ent_name

            _add_task_assignees(sg_entity)

            sg_ay_dict = _sg_to_ay_dict(
                sg_entity,
                project_code_field,
                custom_attribs_map,
                default_task_type
            )

            sg_id = (
                f'{sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB]}_'
                f'{sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB]}'
            )
            sg_ay_dicts[sg_id] = sg_ay_dict
            sg_ay_dicts_parents[parent_id].add(sg_id)

    return sg_ay_dicts, sg_ay_dicts_parents


def get_sg_entity_as_ay_dict(
    sg_session: shotgun_api3.Shotgun,
    sg_type: str,
    sg_id: int,
    project_code_field: str,
    default_task_type: str,
    custom_attribs_map: Optional[Dict[str, str]] = None,
    extra_fields: Optional[list] = None,
    retired_only: Optional[bool] = False,
) -> dict:
    """Get a ShotGrid entity, and morph it to an AYON compatible one.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        sg_type (str): The ShotGrid entity type.
        sg_id (int): ShotGrid ID of the entity to query.
        project_code_field (str): The ShotGrid project code field.
        default_task_type (str): The default task type to use.
        custom_attribs_map (Optional[dict]): Dictionary that maps names of
            attributes in AYON to ShotGrid equivalents.
        extra_fields (Optional[list]): List of optional fields to query.
        retired_only (bool): Whether to return only retired entities.
    Returns:
        new_entity (dict): The ShotGrid entity ready for AYON consumption.
    """
    query_fields = list(SG_COMMON_ENTITY_FIELDS)
    if extra_fields and isinstance(extra_fields, list):
        query_fields.extend(extra_fields)
    else:
        extra_fields = []

    # If custom attributes are passed, query each of them
    # NOTE: we query both with the prefix "sg_" and without
    # to account for the fact that some attributes are built-in
    # and some aren't in SG
    if custom_attribs_map:
        for sg_attrib in custom_attribs_map.values():
            query_fields.extend([f"sg_{sg_attrib}", sg_attrib])

    if project_code_field not in query_fields:
        query_fields.append(project_code_field)

    sg_entity = sg_session.find_one(
        sg_type,
        filters=[["id", "is", sg_id]],
        fields=query_fields,
        retired_only=retired_only
    )

    if not sg_entity:
        return {}

    _add_task_assignees(sg_entity)

    sg_ay_dict = _sg_to_ay_dict(
        sg_entity, project_code_field, custom_attribs_map, default_task_type
    )

    for field in extra_fields:
        sg_value = sg_entity.get(field)
        # If no value in SG entity skip
        if sg_value is None:
            continue

        sg_ay_dict["data"][field] = sg_value

    return sg_ay_dict


def get_sg_entity_parent_field(
    sg_session: shotgun_api3.Shotgun,
    sg_project: dict,
    sg_entity_type: str,
    sg_enabled_entities: list
) -> str:
    """Find the ShotGrid entity field that points to its parent.

    This is handy since there is really no way to tell the parent entity of
    a ShotGrid entity unless you don't know this field, and it can change based
    on projects and their Tracking Settings.

    Args:
        sg_session (shotgun_api3.Shotgun): ShotGrid Session object.
        sg_project (dict): ShotGrid Project dict representation.
        sg_entity_type (str): ShotGrid Entity type.

    Returns:
        sg_parent_field (str): The field that points to the entity parent.
    """
    sg_parent_field = ""

    for entity_tuple in get_sg_project_enabled_entities(
        sg_session, sg_project, sg_enabled_entities
    ):
        entity_type, parent_field = entity_tuple

        if entity_type == sg_entity_type:
            sg_parent_field = parent_field

    return sg_parent_field


def get_sg_missing_ay_attributes(sg_session: shotgun_api3.Shotgun):
    """ Ensure all the AYON required fields are present in ShotGrid.

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a ShotGrid API Session.

    Returns:
        missing_attrs (list): Contains any missing attribute, if any.
    """
    missing_attrs = []
    for ayon_attr, attr_dict in SG_PROJECT_ATTRS.items():
        try:
            sg_session.schema_field_read(
                "Project",
                field_name=f"sg_{ayon_attr}"
            )
        except Exception:
            # shotgun_api3.shotgun.Fault: API schema_field_read()
            missing_attrs.append(ayon_attr)

    return missing_attrs


def get_sg_user_by_id(
    sg_session: shotgun_api3.Shotgun,
    user_id: int,
    extra_fields: Optional[list] = None
) -> dict:
    """ Find a user in ShotGrid by its id.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        user_id (int): The user ID to look for.
        extra_fields (Optional[list]): List of optional fields to query.
    Returns:
        sg_project (dict): ShotGrid Project dict.
     """
    common_fields = list(SG_COMMON_ENTITY_FIELDS)

    if extra_fields:
        common_fields.extend(extra_fields)

    sg_user = sg_session.find_one(
        "HumanUser",
        [["id", "is", user_id]],
        fields=common_fields,
    )

    if not sg_user:
        raise ValueError(f"Unable to find HumanUser {user_id} in ShotGrid.")

    return sg_user


def get_sg_project_by_id(
    sg_session: shotgun_api3.Shotgun,
    project_id: int,
    extra_fields: Optional[list] = None
) -> dict:
    """ Find a project in ShotGrid by its id.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        project_id (int): The project ID to look for.
        extra_fields (Optional[list]): List of optional fields to query.
    Returns:
        sg_project (dict): ShotGrid Project dict.
     """
    common_fields = list(SG_COMMON_ENTITY_FIELDS)

    if extra_fields:
        common_fields.extend(extra_fields)

    sg_project = sg_session.find_one(
        "Project",
        [["id", "is", project_id]],
        fields=common_fields,
    )

    if not sg_project:
        raise ValueError(f"Unable to find project {project_id} in ShotGrid.")

    return sg_project


def get_sg_project_by_name(
    sg_session: shotgun_api3.Shotgun,
    project_name: str,
    custom_fields: list = None,
) -> dict:
    """ Find a project in ShotGrid by its name.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        project_name (str): The project name to look for.
    Returns:
        sg_project (dict): ShotGrid Project dict.
    """
    common_fields = ["id", "code", "name", "sg_status"]

    if custom_fields and isinstance(custom_fields, list):
        common_fields += custom_fields

    sg_project = sg_session.find_one(
        "Project",
        [["name", "is", project_name]],
        fields=common_fields,
    )

    if not sg_project:
        raise ValueError(f"Unable to find project {project_name} in ShotGrid.")

    return sg_project


def get_sg_project_enabled_entities(
    sg_session: shotgun_api3.Shotgun,
    sg_project: dict,
    sg_enabled_entities: list,
) -> list:
    """Function to get all enabled entities in a project.

    ShotGrid allows a lot of flexibility when it comes to hierarchies, here we
    find all the enabled entity type (Shots, Sequence, etc) in a specific
    project and provide the configured field that points to the parent entity.

    Args:
        sg_session (shotgun_api3.Shotgun): Shotgun Session object.
        project_name (str): The project name to look for.
        sg_enabled_entities (list): The SG entities enabled from the settings.

    Returns:
        project_entities (list[tuple(entity type, parent field)]): List of
            enabled entities names and their respective parent field.
    """
    sg_project = sg_session.find_one(
        "Project",
        filters=[["id", "is", sg_project["id"]]],
        fields=["tracking_settings", "name", "code"]
    )

    if not sg_project:
        log.error(
            f"Unable to find {sg_project} in the ShotGrid instance."
        )
        return []

    sg_project_schema = sg_session.schema_entity_read(
        project_entity=sg_project
    )

    project_navigation = sg_project["tracking_settings"]["navchains"]
    # explicit parent fields - not part of hierarchy
    project_navigation["Task"] = "entity"
    project_navigation["Version"] = "entity"

    project_entities = []

    for sg_entity_type in sg_enabled_entities:
        if sg_entity_type == "Project":
            continue

        is_entity_enabled = sg_project_schema.get(
            sg_entity_type, {}
        ).get("visible", {}).get("value", False)

        if not is_entity_enabled:
            log.warning(
                "%s is enabled in AYON settings for project "
                "but hidden in Flow tracking settings for project %r. "
                "It'll be ignored, please check "
                "your configuration.",
                sg_entity_type,
                sg_project.get("name") or sg_project.get("code"),
            )

        else:
            parent_field = project_navigation.get(sg_entity_type, None)

            if parent_field and parent_field != "__flat__":
                if "," in parent_field:
                    # This catches instances where the Hierarchy is set to
                    # something like "Seq > Scene > Shot" which returns
                    # a string like so: 'sg_scene,Scene.sg_sequence' and
                    # confusing enough we want the first element to be
                    # the parent.
                    parent_field = parent_field.split(",")[0]

                project_entities.append((
                    sg_entity_type,
                    parent_field.replace(f"{sg_entity_type}.", "")
                ))
            else:
                project_entities.append((sg_entity_type, "project"))

    return project_entities


def get_sg_statuses(
    sg_session: shotgun_api3.Shotgun,
    sg_entity_type: Optional[str] = None
) -> dict:
    """ Get all supported ShotGrid Statuses.

    Args:
        sg_session (shotgun_api3.Shotgun): ShotGrid Session object.
        sg_entity_type (str): ShotGrid Entity type.

    Returns:
        sg_statuses (dict[str, str]): ShotGrid Project Statuses dictionary
            mapping the status short code and its long name.
    """
    # If given an entity type, we filter out the statuses by just the ones
    # supported by that entity
    # NOTE: this is a limitation in AYON as the statuses are global and not
    # per entity
    sg_statuses = {}
    if sg_entity_type:
        if sg_entity_type == "Project":
            status_field = "sg_status"
        elif sg_entity_type == "Playlist":
            status_field = "sg_playlist_status"
        else:
            status_field = "sg_status_list"
        try:
            entity_status = sg_session.schema_field_read(sg_entity_type, status_field)
            sg_statuses = entity_status[status_field]["properties"]["display_values"]["value"]
        except shotgun_api3.shotgun.Fault:
            log.warning(
                f"Unable to get status field '{status_field}' for {sg_entity_type} "
                "in Flow."
            )
        return sg_statuses

    sg_statuses = {
        status["code"]: status["name"]
        for status in sg_session.find("Status", [], fields=["name", "code"])
    }
    return sg_statuses


def get_ay_status_by_sg_code(
    project_entity: ProjectEntity,
    sg_status_code: str,
):
    """Find the AYON project status matching a Shotgrid status code.

    AYON short names and Shotgrid codes differ in case (AYON 'RDY' and
    Shotgrid 'rdy' are the same status), so they are compared ignoring case.

    Returns:
        Optional[ProjectStatus]: The status, None if the project has none.
    """
    if not sg_status_code:
        return None
    sg_status_code = sg_status_code.lower()
    for status in project_entity.statuses:
        if status.short_name.lower() == sg_status_code:
            return status
    return None


def get_sg_status_code(
    project_entity: ProjectEntity,
    ay_status_name: str,
    sg_statuses: dict,
) -> Optional[str]:
    """Find the Shotgrid status code of an AYON status name.

    Args:
        project_entity (ProjectEntity): Project holding the AYON statuses.
        ay_status_name (str): The AYON status name.
        sg_statuses (dict[str, str]): Shotgrid status codes to their names,
            as returned by `get_sg_statuses`.

    Returns:
        Optional[str]: The Shotgrid code, None if Shotgrid has no match.
    """
    ay_status = next(
        (
            status
            for status in project_entity.statuses
            if status.name == ay_status_name
        ),
        None
    )
    if ay_status is None:
        return None
    short_name = ay_status.short_name.lower()
    for sg_code in sg_statuses:
        if sg_code.lower() == short_name:
            return sg_code
    return None


def get_sg_tags(
    sg_session: shotgun_api3.Shotgun
) -> dict:
    """ Get all tags on a ShotGrid project.

    Args:
        sg_session (shotgun_api3.Shotgun): ShotGrid Session object.
        sg_entity_type (str): ShotGrid Entity type.

    Returns:
        sg_tags (dict[str, str]): ShotGrid Project tags dictionary
            mapping the tag name to its id.
    """
    sg_tags = {
        tags["name"].lower(): tags["id"]
        for tags in sg_session.find("Tag", [], fields=["name", "id"])
    }
    return sg_tags


def get_sg_pipeline_steps(
    sg_session: shotgun_api3.Shotgun,
    shotgrid_project: dict,
    sg_enabled_entities: list,
) -> list:
    """ Get all pipeline steps on a ShotGrid project.

    Args:
        sg_session (shotgun_api3.Shotgun): ShotGrid Session object.
        shotgrid_project (dict): The project owning the Pipeline steps.
    Returns:
        sg_steps (list): ShotGrid Project Pipeline Steps list.
    """
    sg_steps = []
    enabled_entities = get_sg_project_enabled_entities(
        sg_session,
        shotgrid_project,
        sg_enabled_entities
    )

    pipeline_steps = sg_session.find(
        "Step",
        filters=[{
                "filter_operator": "any",
                "filters": [
                    ["entity_type", "is", entity]
                    for entity, _ in enabled_entities
                ]
            }],
        fields=["code", "short_name", "entity_type"]
    )

    for step in pipeline_steps:
        sg_steps.append((step["code"], step["short_name"].lower()))

    sg_steps = list(set(sg_steps))
    return sg_steps


def get_sg_custom_attributes_data(
    sg_session: shotgun_api3.Shotgun,
    ay_attribs: dict,
    sg_entity_type: str,
    custom_attribs_map: dict,
) -> dict:
    """Get a dictionary with all the extra attributes we want to sync to SG

    Args:
        sg_session (shotgun_api3.Shotgun): Instance of a Shotgrid API Session.
        ay_attribs (dict): Dictionary that contains the ground truth data of
            attributes that we want to sync to SG.
        sg_entity_type (str): ShotGrid Entity type.
        custom_attribs_map (dict): Dictionary that maps names of attributes in
            AYON to ShotGrid equivalents.
    """
    data_to_update = {}
    for ay_attrib, sg_attrib in custom_attribs_map.items():
        attrib_value = ay_attribs.get(ay_attrib)
        if attrib_value is None:
            continue

        # try it first without `sg_` prefix since some are built-in
        exists = check_sg_attribute_exists(
            sg_session, sg_entity_type, sg_attrib, check_writable=True
        )
        # and then with the prefix
        if not exists:
            sg_attrib = f"sg_{sg_attrib}"
            exists = check_sg_attribute_exists(
                sg_session, sg_entity_type, sg_attrib, check_writable=True
            )

        if exists:

            try:
                value_as_date = datetime.datetime.fromisoformat(str(attrib_value))

            except (ValueError, TypeError):
                value_as_date = None

            # AYON attribute value converts as date,
            # confirm targeted SG field is also of type date.
            if value_as_date:
                schema_field = sg_session.schema_field_read(
                    sg_entity_type,
                    field_name=sg_attrib
                )
                data_type = schema_field[sg_attrib]["data_type"]["value"]
                if data_type == "date":
                    # AYON returns its date as isoformat, but FLOW API expects its date
                    # formatted as YYY-MM-DD
                    attrib_value = value_as_date.strftime("%Y-%m-%d")

            data_to_update[sg_attrib] = attrib_value

    return data_to_update


def update_ay_entity_custom_attributes(
    ay_entity: Union[ProjectEntity, FolderEntity, TaskEntity],
    sg_ay_dict: dict,
    custom_attribs_map: dict,
    values_to_update: Optional[list] = None,
    ay_project: ProjectEntity = None,
):
    """Update AYON entity custom attributes from ShotGrid dictionary"""

    # Check renaming through label
    if (
        sg_ay_dict["type"].lower() != "version"
        and sg_ay_dict["label"]
        and (ay_entity.label or ay_entity.get_name()) != sg_ay_dict["label"]
    ):
        ay_entity.label = sg_ay_dict["label"]

    # Loop over custom attributes and detect changes.
    for ay_attrib, _ in custom_attribs_map.items():
        if (
            values_to_update is not None
            and ay_attrib not in values_to_update
        ):
            continue

        attrib_value = sg_ay_dict["attribs"].get(ay_attrib, sg_ay_dict.get(ay_attrib, None))

        if attrib_value is None:
            continue

        if ay_attrib == "tags":
            ay_entity.tags = [tag["name"] for tag in attrib_value]
        elif ay_attrib == "status":
            # Entity hub expects the statuses to be provided with the `name` and
            # not the `short_name` (which is what we get from SG) so we convert
            # the short name back to the long name before setting it
            new_status = get_ay_status_by_sg_code(ay_project, attrib_value)
            if new_status and ay_entity.entity_type in new_status.scope:
                ay_entity.status = new_status.name
            else:
                log.warning(
                    f"Status '{attrib_value}' not available"
                    f" for {ay_entity.entity_type}."
                )
        elif ay_attrib == "assignees":
            if hasattr(ay_entity, "assignees"):
                ay_entity.assignees = attrib_value
            else:
                log.warning(
                    "Assignees sync not available with current"
                    " ayon-python-api version."
                )
        else:

            # SG API returns date values as string.
            # Attempt to detect date field values.
            # SG dates have no timezone: store them as midnight UTC, otherwise
            # the naive datetime is serialized using the local timezone of
            # the machine running the service and can shift by a day.
            try:
                value_as_date = datetime.datetime.strptime(
                    str(attrib_value),
                    "%Y-%m-%d",
                ).replace(tzinfo=datetime.timezone.utc)

            except (ValueError, TypeError):
                value_as_date = None

            # Field value matches a valid date,
            if value_as_date:
                all_attrib_schemas = ayon_api.get_attributes_schema()
                attrib_schemas = [
                    attr for attr in all_attrib_schemas["attributes"]
                    if attr["name"] == ay_attrib
                ]
                # confirm target AYON attribute is of type datetime.
                if not (
                    attrib_schemas
                    and attrib_schemas[0]["data"]["type"] == "datetime"
                ):
                    continue

                # Check is a different date
                current_set_date = ay_entity.attribs.get(ay_attrib)
                if (
                    current_set_date
                    and datetime.datetime.fromisoformat(current_set_date).date()
                    == value_as_date.date()
                ):
                    continue

                attrib_value = value_as_date

            ay_entity.attribs.set(ay_attrib, attrib_value)


def create_new_ayon_entity(
    sg_session: shotgun_api3.Shotgun,
    entity_hub: ayon_api.entity_hub.EntityHub,
    parent_entity: Union[ProjectEntity, FolderEntity],
    sg_ay_dict: Dict
):
    """Helper method to create entities in the EntityHub.

    Task Creation:
        https://github.com/ynput/ayon-python-api/blob/30d702618b58676c3708f09f131a0974a92e1002/ayon_api/entity_hub.py#L284

    Folder Creation:
        https://github.com/ynput/ayon-python-api/blob/30d702618b58676c3708f09f131a0974a92e1002/ayon_api/entity_hub.py#L254

    Args:
        entity_hub (ayon_api.EntityHub): The project's entity hub.
        parent_entity: AYON parent entity.
        sg_ay_dict (dict): AYON ShotGrid entity to create.

    Returns:
        FolderEntity|TaskEntity: Added task entity.
    """

    # Flow API return date as string, need to convert
    # them back as datetime in order to set to AYON.
    all_attrib_schemas = ayon_api.get_attributes_schema()
    for ay_attrib, attrib_value in sg_ay_dict["attribs"].items():
        attrib_schemas = [
            attr for attr in all_attrib_schemas["attributes"]
            if attr["name"] == ay_attrib
        ]
        if (
            attrib_schemas
            and attrib_schemas[0]["data"]["type"] == "datetime"
            and isinstance(attrib_value, str)
        ):
            # SG dates have no timezone, store them as midnight UTC.
            try:
                value_as_date = datetime.datetime.strptime(
                    attrib_value,
                    "%Y-%m-%d",
                ).replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                continue
            sg_ay_dict["attribs"][ay_attrib] = value_as_date

    if sg_ay_dict["type"].lower() == "task":
        if parent_entity.entity_type == "project":
            log.warning("Cannot create task directly under project")
            return

        ay_entity = entity_hub.add_new_task(
            task_type=sg_ay_dict["task_type"],
            name=sg_ay_dict["name"],
            label=sg_ay_dict["label"],
            entity_id=sg_ay_dict["data"][CUST_FIELD_CODE_ID],
            parent_id=parent_entity.id,
            attribs=sg_ay_dict["attribs"],
            data=sg_ay_dict["data"]
        )

    elif sg_ay_dict["type"].lower() == "version":
        # SG doesn't have values for product_name and version (int)
        # we might create some assumption how to parsem out in the future
        log.warning(
            "Version creation from Flow is not implemented because "
            "Flow entity is much less strict than AYON product with reviewable "
            "(e.g. product name and integer are not mandatory in Flow)."
        )
        return
    elif sg_ay_dict["type"].lower() == "comment":
        handle_comment(sg_ay_dict, sg_session, entity_hub)
        return
    else:
        ay_entity = entity_hub.add_new_folder(
            folder_type=sg_ay_dict["folder_type"],
            name=sg_ay_dict["name"],
            label=sg_ay_dict["label"],
            entity_id=sg_ay_dict["data"][CUST_FIELD_CODE_ID],
            parent_id=parent_entity.id,
            attribs=sg_ay_dict["attribs"],
            data=sg_ay_dict["data"]
        )

    log.debug(f"Created new AYON entity: {ay_entity}")
    ay_entity.attribs.set(
        SHOTGRID_ID_ATTRIB,
        sg_ay_dict["attribs"].get(SHOTGRID_ID_ATTRIB, "")
    )
    ay_entity.attribs.set(
        SHOTGRID_TYPE_ATTRIB,
        sg_ay_dict["attribs"].get(SHOTGRID_TYPE_ATTRIB, "")
    )

    status = sg_ay_dict.get("status")
    if status:
        # Entity hub expects the statuses to be provided with the `name` and
        # not the `short_name` (which is what we get from SG) so we convert
        # the short name back to the long name before setting it
        new_status = get_ay_status_by_sg_code(
            entity_hub.project_entity, status
        )
        new_status_name = new_status.name if new_status else None
        if not new_status_name:
            log.warning(
                "Status with short name '%s' doesn't exist in project", status
            )
        else:
            try:
                # INFO: it was causing error so trying to set status directly
                ay_entity.status = new_status_name
            except ValueError as e:
                # `ValueError: Status ip is not available on project.`
                # NOTE: this doesn't really raise exception?
                log.warning(f"Status sync not implemented: {e}")

    assignees = sg_ay_dict.get("assignees")
    if assignees:
        ay_entity.assignees = assignees

    tags = sg_ay_dict.get("tags")
    if tags:
        ay_entity.tags = [tag["name"] for tag in tags]

    try:
        entity_hub.commit_changes()

    except Exception:
        log.error("AYON Entity could not be created", exc_info=True)

    else:

        # AssetCategory AYON entity do not have any equivalent in SG.
        if sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB] == "AssetCategory":
            return ay_entity

        try:
             sg_session.update(
                sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB],
                sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB],
                {
                    CUST_FIELD_CODE_ID: ay_entity.id
                }
            )

        except Exception:
            log.error(
                "Could not update SG %d entity with AYON id %r.",
                sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB],
                ay_entity.id
            )

    return ay_entity


def get_ayon_name_by_sg_id(sg_user_id):
    """Returns AYON user name for particular `sg_user_id`

    Calls SG addon endpoint to query 'users' table limit need to loop through
    all users.

    Args:
        sg_user_id (str)
    Returns:
        (Optional[str])
    """
    addon_name = ayon_api.get_service_addon_name()
    addon_version = ayon_api.get_service_addon_version()
    variant = ayon_api.get_default_settings_variant()
    endpoint_url = (
        f"addons/{addon_name}/{addon_version}/"
        f"get_ayon_name_by_sg_id/{sg_user_id}"
        f"?variant={variant}"
    )

    response = ayon_api.get(endpoint_url)
    if response.status_code != 200:
        print(response.content)
        raise RuntimeError(response.text)

    return response.data


def _add_task_assignees(sg_entity):
    # Transform task_assignees list of dictionary entries
    # to just a list of the login names as used in AYON DB
    # so it's easier later to set
    task_assignees = sg_entity.get("task_assignees")
    log.debug(f"Received '{task_assignees}' from SG.")
    if not task_assignees:
        return

    task_assignees_list = []
    for assignee in task_assignees:
        # Skip task assignments that aren't from a human user (i.e. groups)
        # TODO: add support for group assignments
        if assignee["type"] != "HumanUser":
            continue
        ayon_user_name = get_ayon_name_by_sg_id(assignee["id"])
        if not ayon_user_name:
            log.warning(f"Didn't find user for '{assignee['id']}'")
            continue
        task_assignees_list.append(ayon_user_name)
    log.debug(f"Adding '{task_assignees_list}' from SG.")
    sg_entity["task_assignees"] = task_assignees_list


def get_sg_user_id(ayon_username: str) -> [int]:
    """Returns the ShotGrid user ID for a given AYON username.

    Queries AYON's user database to retrieve the associated ShotGrid user ID
    for a specified AYON username. If no association is found, the method
    returns `-1`.

    Args:
        ayon_username (str): The username in AYON.

    Returns:
        int: The corresponding ShotGrid user ID, or `-1` if not found.

    -1 returned as caching is used to differentiate between missing user in
    cache AND user without SG id
    """
    ayon_user = ayon_api.get_user(ayon_username)
    if not ayon_user or not ayon_user["data"].get("sg_user_id"):
        sg_user_id = -1
    else:
        sg_user_id = ayon_user["data"]["sg_user_id"]
    return sg_user_id


def handle_comment(sg_ay_dict, sg_session, entity_hub):
    """Transforms content and links from SG to matching AYON structures."""
    sg_note_id = sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB]
    sg_note, sg_note_id = _get_sg_chat_msg(sg_note_id, sg_session, "Note")

    if not sg_note:
        log.warning(f"Couldn't find note '{sg_note_id}'")
        return

    ayon_user_name = _get_ayon_user_name(sg_note["user"])

    ay_parent_entity = _get_sg_note_parent_entity(entity_hub, sg_note, sg_session)
    if not ay_parent_entity:
        log.warning(f"Cannot find parent for comment '{sg_note_id}'")
        return

    content = _get_content_with_notifications(sg_note)

    project_name = entity_hub.project_name

    sg_ayon_id = sg_ay_dict["data"].get(CUST_FIELD_CODE_ID)
    ayon_comment = None
    if sg_ayon_id:
        ayon_comment = ayon_api.get_activity_by_id(project_name, sg_ayon_id)

    if not ayon_comment:
        ay_activity_id = _add_comment(
            sg_session,
            project_name,
            ay_parent_entity["id"],
            ay_parent_entity["entity_type"],
            ayon_user_name,
            content,
            sg_note,
        )
    else:
        ay_activity_id = _update_comment(
            sg_session,
            project_name,
            ay_parent_entity,
            ay_parent_entity["entity_type"],
            ayon_comment,
            sg_note,
            content,
        )
    #updates SG with AYON comment id
    sg_session.update(
        sg_ay_dict["attribs"].get(SHOTGRID_TYPE_ATTRIB, ""),
        sg_ay_dict["attribs"].get(SHOTGRID_ID_ATTRIB, ""),
        {
            CUST_FIELD_CODE_ID: ay_activity_id
        }
    )

def handle_reply(sg_ay_dict, sg_session, entity_hub):
    sg_note_id = sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB]
    sg_reply, sg_reply_id = _get_sg_chat_msg(sg_note_id, sg_session, "Reply")
    parent_note, parent_note_id = _get_sg_chat_msg(sg_reply["entity"]["id"], sg_session, "Note")
    ay_parent_entity = _get_sg_note_parent_entity(entity_hub, parent_note, sg_session)

    log.debug(f"{sg_reply = }")
    log.debug(f"{parent_note = }")

    # build the content citing the parent note
    content = f"> {parent_note['content']}\n\n{sg_reply['content']}"

    project_name = entity_hub.project_name
    ayon_user_name = _get_ayon_user_name(sg_reply["user"])

    # get sg reply id from sg
    ayon_comment = None
    ay_comment_activities = ayon_api.get_activities(
        project_name,
        activity_types=["comment"],
        entity_ids=[ay_parent_entity["id"]],
        fields=["body", "activityId", "activityData"]
    )
    # iterate all comments in AYON on the sg_parent_note parent entity
    # and find the one with matching sg_reply id in the content
    for ay_cmt in list(ay_comment_activities):
        log.debug(f"{ay_cmt = }")
        if int(ay_cmt["activityData"].get("sg_note_id", -1)) == int(sg_reply_id):
            ayon_comment = ay_cmt
            break

    if not ayon_comment:
        _ = _add_comment(
            sg_session,
            project_name,
            ay_parent_entity["id"],
            ay_parent_entity["entity_type"],
            ayon_user_name,
            content,
            sg_reply,
            sg_note_type="Reply",
        )
    else:
        ayon_api.update_activity(
            project_name,
            ayon_comment["activityId"],
            body=content,
            data={
                "sg_note_type": "Reply",
                "sg_synced": get_comment_sync_state(
                    content, ayon_comment["activityData"]),
            },
        )


def _update_comment(
    sg_session,
    project_name,
    ay_parent_entity,
    ay_parent_entity_type,
    ayon_comment,
    sg_note,
    content,
):
    """Update an AYON comment from its Shotgrid Note.

    The comment gets the Note content and the Note attachments. Nothing is
    written when both already match.

    Args:
        content (str): The Note content converted for AYON, with mentions.

    Returns:
        str: The AYON comment id.
    """
    ay_activity_id = ayon_comment["activityId"]
    prev_content = ayon_comment["body"]

    # A Note made from this comment holds its text with the mentions as
    # plain names: the text did not change, keep the comment's mentions and
    # only add users newly addressed in Shotgrid.
    if sg_note["content"] == MENTION_LINK_REGEX.sub(
        lambda match: match.group(1), prev_content
    ):
        mentioned = {
            match.group(2)
            for match in MENTION_LINK_REGEX.finditer(prev_content)
        }
        new_mentions = [
            match.group(0)
            for match in MENTION_LINK_REGEX.finditer(content)
            if match.group(2) not in mentioned
        ]
        content = " ".join(new_mentions + [prev_content])

    # Compare comment origin (parent)
    prev_origin_id = ayon_comment["activityData"]["origin"]["id"]
    new_origin_id = ay_parent_entity.id
    if prev_origin_id != new_origin_id:
        new_origin = {
            "id": ay_parent_entity.id,
            "type": ay_parent_entity_type,
        }
        try:
            new_origin["name"] = ay_parent_entity["name"]  # Version defines no name
            new_origin["subtype"] = ay_parent_entity["folder_type"]  # Version defines no folder type
        except KeyError:
            pass
        # It seems that re-parenting a comment has not to be implemented in API
        log.warning(
            "Cannot re-parent comment from %r to new folder %r "
            "due to AYON api limitation.",
            ayon_comment["activityData"]["origin"],
            new_origin
        )

    # Keep the AYON files that are still on the Note, add the new ones.
    activity_data = ayon_comment["activityData"]
    ay_atchmts = activity_data.get("files") or []
    sg_atchmts = list(sg_note.get("attachments") or [])
    synced_files = (activity_data.get("sg_synced") or {}).get("files") or {}
    # Transparent annotation images are not synced to SG, keep them.
    transparent_ids = {
        annotation.get("transparent")
        for annotation in activity_data.get("annotations") or []
    }

    # AYON file id -> Shotgrid Attachment id (None when not certain)
    files = {}
    # Files whose Attachment id is recorded keep it, or are dropped when
    # that Attachment was removed from the Note.
    for ay_atchmt in ay_atchmts:
        sg_atchmt_id = synced_files.get(ay_atchmt["id"])
        if sg_atchmt_id is None:
            continue
        sg_atchmt = next(
            (
                sg_atchmt
                for sg_atchmt in sg_atchmts
                if sg_atchmt["id"] == sg_atchmt_id
            ),
            None
        )
        if sg_atchmt is not None:
            files[ay_atchmt["id"]] = sg_atchmt_id
            sg_atchmts.remove(sg_atchmt)

    # Other files match by name. A file recorded without an id stays
    # without one, and with several Attachments of that name the one a file
    # came from is not known: such files never get an id, so they are never
    # removed from the Note by id.
    for ay_atchmt in ay_atchmts:
        file_id = ay_atchmt["id"]
        if synced_files.get(file_id) is not None:
            continue
        ay_atchmt_name = get_comment_file_name(ay_atchmt)
        same_name = [
            sg_atchmt
            for sg_atchmt in sg_atchmts
            if sg_atchmt["name"] == ay_atchmt_name
        ]
        if not same_name:
            if file_id in transparent_ids:
                files[file_id] = None
            continue
        known = file_id not in synced_files and len(same_name) == 1
        files[file_id] = same_name[0]["id"] if known else None
        sg_atchmts.remove(same_name[0])

    # only new attachments are left, the existing ones were removed above
    for sg_atchmt in sg_atchmts:
        if atch_id := _handle_attachment(sg_session, sg_atchmt, project_name):
            files[atch_id] = sg_atchmt["id"]

    files_changed = (
        sorted(files) != sorted(ay_atchmt["id"] for ay_atchmt in ay_atchmts)
    )
    if content == prev_content and not files_changed:
        return ay_activity_id

    ayon_api.update_activity(
        project_name,
        ay_activity_id,
        body=content,
        data={"sg_synced": {"body": content, "files": files}},
        file_ids=list(files),
    )
    return ay_activity_id


def _get_sg_chat_msg(sg_note_id, sg_session, sg_msg_type):
    """Gets detail information about SG note/reply wih SG id."""
    schema = sg_session.schema_field_read(sg_msg_type)
    all_fields = list(schema.keys())
    log.debug(f"{all_fields = }")
    sg_note = sg_session.find_one(
        sg_msg_type,
        [["id", "is", int(sg_note_id)]],
        fields=all_fields
    )
    return sg_note, sg_note_id


def _get_sg_note_parent_entity(entity_hub, sg_note, sg_session):
    """Transforms SG links to AYON hierarchy."""
    ay_parent_entities = []

    for link in reversed(sg_note["note_links"]):
        sg_id = link["id"]
        sg_entity = sg_session.find_one(
            link["type"],
            [["id", "is", int(sg_id)]],
            fields=["id", CUST_FIELD_CODE_ID]
        )
        if not sg_entity:
            log.warning(f"Couldn't find entity in SG with '{sg_id}")
            continue

        if link["type"] == "Playlist":
            log.debug("Skipping unsupported Playlist link in SG note.")
            continue

        if not sg_entity.get(CUST_FIELD_CODE_ID):
            log.warning(f"Entity in SG with '{sg_id}' "
                        "not synced to AYON yet.")
            continue

        ay_entity_type = AYON_SHOTGRID_ENTITY_TYPE_MAP.get(
            sg_entity["type"]
        )
        if not ay_entity_type:
            log.warning(f"Couldn't find matching entity type in AYON "
                        f"for '{sg_entity['type']}")
            continue

        a_entity_id = sg_entity[CUST_FIELD_CODE_ID]
        ay_entity = entity_hub.get_or_fetch_entity_by_id(
            a_entity_id,
            [ay_entity_type]
        )
        if not ay_entity:
            log.warning(f"Couldn't find {a_entity_id} of {ay_entity_type}")
            continue

        ay_parent_entities.append(ay_entity)

    if not ay_parent_entities:
        return None

    elif len(ay_parent_entities) == 1:
        return ay_parent_entities[0]

    # Flow note can be linked to multiple entities.
    # AYON comment are only parented to one folder (and not a task).
    # Figure out the most relevant parent from multiple links
    def _order_by_parent_relevance(parent):
        parent_type =(
            parent.folder_type
            if hasattr(parent, "folder_type")
            else parent.entity_type
        )

        try:
            return COMMENTS_PARENTING_ORDER.index(parent_type)

        except ValueError:
            log.warning(
                "Unhandled comment parent type: %r.",
                parent_type
            )
            return math.inf

    ay_parent_entities = sorted(
        ay_parent_entities,
        key=_order_by_parent_relevance
    )
    return ay_parent_entities[0]


def _get_content_with_notifications(sg_note):
    """Translates SG 'addressings_to' to AYON @ mentions."""
    content = sg_note["content"]
    for sg_user in sg_note.get("addressings_to", []):
        if sg_user["type"] != "HumanUser":
            log.warning(f"Cannot create notes for non humans "
                        f"- {sg_user['type']}")
            continue
        ayon_user_name = get_ayon_name_by_sg_id(sg_user["id"])
        sg_name = sg_user["name"]
        if not ayon_user_name:
            log.warning(f"{sg_name} not yet synched.")
            continue

        user_notification_str = f"[{sg_name}](user:{ayon_user_name})"
        content = f"{user_notification_str} {content}"
    return content


def _handle_attachment(sg_session, attachment, project_name):
    # download SG attachment local temprarily
    tmp_dir = tempfile.mkdtemp() # these will stay but nevermind
    tmp_file = os.path.join(tmp_dir, attachment["name"])
    # The session token used to download is cached by shotgun_api3
    # and might expires on long-running services. Force new token.
    # Other RPC API calls go through authentication params, which are
    # not available for download.
    sg_session.config.session_token = None
    local_path = sg_session.download_attachment(
        attachment, file_path=tmp_file
    )
    if not local_path or not os.path.exists(local_path):
        log.debug(f"Failed to download SG attachment: {attachment}")
        return
    # Check content, must not be html content
    with open(local_path, "rb") as stream:
        header = stream.read(64).lstrip().lower()
        if header.startswith((b"<!doctype html", b"<html")):
            log.error(
                f"SG annotation content returned an HTML page instead of attachment "
                f"{attachment['name']}, skipping it."
            )
            return
    mime_type, _ = mimetypes.guess_type(local_path)

    # upload to AYON
    headers = {
        "Content-Type": mime_type,
        "x-file-name": os.path.basename(local_path),
    }
    resp = ayon_api.upload_file(
        endpoint=f"projects/{project_name}/files",
        filepath=local_path,
        request_type=ayon_api.RequestTypes.post,
        headers=headers
    )
    if resp.status_code != 201:
        log.warning(f"Failed to upload attachment: {resp.content}")
        log.warning(f"{resp.text}")
        return
    os.remove(local_path) # remove temp file
    return resp.json()["id"]


def _add_comment(
    sg_session,
    project_name,
    ayon_entity_id,
    ayon_entity_type,
    ayon_username,
    text,
    sg_note,
    sg_note_type="Note",
):
    con = ayon_api.get_server_api_connection()
    with con.as_username(ayon_username):
        # AYON file id -> Shotgrid Attachment id
        files = {}
        if sg_note_atchmts := sg_note.get("attachments"):
            for atch in sg_note_atchmts:
                if atch_id := _handle_attachment(sg_session, atch, project_name):
                    files[atch_id] = atch["id"]
        attachment_ids = list(files)

        data = {
            "sg_note_id": sg_note["id"],
            "sg_synced": {"body": text, "files": files},
        }
        if sg_note_type != "Note":
            data["sg_note_type"] = sg_note_type

        activity_id = ayon_api.create_activity(
            project_name,
            ayon_entity_id,
            ayon_entity_type,
            "comment",
            body=text,
            data=data,
            file_ids=attachment_ids,
        )
        log.info(f"Created note {activity_id}")

    return activity_id

def _get_ayon_user_name(sg_user):

    if sg_user["type"] != "HumanUser":
        log.warning(f"Cannot create notes from non humans "
                    f"- {sg_user['type']}")
        return

    ayon_user_name = get_ayon_name_by_sg_id(sg_user["id"])
    if not ayon_user_name:
        log.warning(f"{sg_user['name']} not yet synched.")
    return ayon_user_name


def create_new_sg_entity(
    ay_entity: Union[ProjectEntity, TaskEntity, FolderEntity, VersionEntity],
    sg_session: shotgun_api3.Shotgun,
    sg_project: Dict,
    sg_parent_entity: Dict,
    sg_enabled_entities: List[str],
    sg_project_code_field: str,
    custom_attribs_map: Dict[str, str],
    addon_settings: Dict[str, Any],
    ay_project_name: str
):
    """Helper method to create entities in Shotgrid.

    Args:
        ay_entity (Dict[str, Any]): The AYON entity.
        sg_session (shotgun_api3.Shotgun): The Shotgrid API session.
        sg_project (Dict[str, Any]): The Shotgrid Project.
        sg_parent_entity (Dict[str, str]): {"id": XX, "type": "Asset|Task.."}
        sg_enabled_entities (list): List of Shotgrid entities to be enabled.
        custom_attribs_map (dict): Dictionary of extra attributes to store in the SG entity.
        addon_settings: (Dict[str, Any]): settings from current version
        ay_project_name: (str): AYON project name, could be different from
            sg_project
    """
    if hasattr(ay_entity, "folder_type"):
        sg_type = ay_entity.folder_type
    else:
        sg_type = ay_entity.entity_type

    sg_parent_field = get_sg_entity_parent_field(
        sg_session, sg_project, sg_type.capitalize(), sg_enabled_entities)

    # generic data
    data = {
        "project": sg_project,
        CUST_FIELD_CODE_ID: ay_entity.id,
        CUST_FIELD_CODE_SYNC: "Synced",
    }

    # Task creation
    if ay_entity.entity_type == "task":
        step_query_filters = [["code", "is", ay_entity.task_type]]

        if sg_parent_entity["type"] in ["Asset", "Shot", "Episode", "Sequence"]:
            step_query_filters.append(
                ["entity_type", "is", sg_parent_entity["type"]]
            )

        task_step = sg_session.find_one(
            "Step",
            filters=step_query_filters,
            fields=["code", "name"],
        )
        if not task_step:
            raise ValueError(
                f"Unable to create Task {ay_entity.task_type} {ay_entity}\n"
                f"-> Shotgrid is missing Pipeline Step {ay_entity.task_type}"
            )

        sg_type = "Task"
        data["content"] = ay_entity.name
        data["entity"] = sg_parent_entity
        data["step"] = task_step

    # Asset creation
    elif (
        ay_entity.entity_type == "folder"
        and ay_entity.folder_type == "Asset"
    ):
        sg_type = "Asset"
        # The parent folder label or name gives the asset type, matched
        # without case since Shotgrid only accepts its listed values. Assets
        # directly under the project have no type.
        asset_type = None
        parent_entity = ay_entity.parent
        if parent_entity is not None and parent_entity.entity_type != "project":
            valid_types = sg_session.schema_field_read(
                "Asset", "sg_asset_type"
            )["sg_asset_type"]["properties"]["valid_values"]["value"]
            types_by_lower = {
                valid_type.lower(): valid_type for valid_type in valid_types
            }
            asset_type = (
                types_by_lower.get((parent_entity.label or "").lower())
                or types_by_lower.get(parent_entity.name.lower())
            )

        log.debug(f"Creating Asset '{ay_entity.name}' of type '{asset_type}'")

        data["sg_asset_type"] = asset_type
        data["code"] = ay_entity.name
    elif ay_entity.entity_type == "version":
        sg_type = "Version"

        # this query shouldn't be necessary as we are reaching for attribs of
        # grandparent, but it seems that field is not returned correctly TODO
        folder_id = ay_entity.parent.parent.id
        ayon_asset = ayon_api.get_folder_by_id(
            ay_project_name, folder_id)

        if not ayon_asset:
            raise ValueError(f"Not found '{folder_id}'")

        ay_username = ay_entity.data.get("author")
        sg_user_id = get_sg_user_id(ay_username) if ay_username else -1
        if sg_user_id < 0:
            log.warning(
                f"{ay_username} is not synchronized, "
                f"Version will be created under script user."
            )
            data["description"] = f"Created in AYON by '{ay_username}'"
        else:
            data["user"] = {'type': 'HumanUser', 'id': sg_user_id}

        # sync associated task
        if ay_entity.task_id:
            task_data = ayon_api.get_task_by_id(
                ay_project_name,
                ay_entity.task_id
            )
            sg_task = task_data["attrib"].get(SHOTGRID_ID_ATTRIB)
            if sg_task:
                data["sg_task"] = {"type": "Task", "id": int(sg_task)}

        # sync comment for description
        data["description"] = ay_entity.attribs.get("comment")

        # sync productType as version type
        product_data =  ayon_api.get_product_by_id(
            ay_project_name,
            ay_entity.product_id
        )
        sg_version_field = sg_session.schema_field_read(
            "Version", "sg_version_type")["sg_version_type"]
        sg_valid_values = (
            sg_version_field["properties"]["valid_values"]["value"]
        )

        if product_data["productType"] in sg_valid_values:
            data["sg_version_type"] = product_data["productType"]

        # sync first/last frames
        frame_start = ay_entity.attribs.get("frameStart") or 0
        frame_end = ay_entity.attribs.get("frameEnd") or 0
        handle_start = ay_entity.attribs.get("handleStart") or 0
        handle_end = ay_entity.attribs.get("handleEnd") or 0

        frame_in = frame_start - handle_start
        frame_out = frame_end + handle_end

        data["sg_first_frame"]  = frame_in
        data["sg_last_frame"] = frame_out

        data["frame_count"] = frame_out - frame_in + 1
        data["frame_range"] = '-'.join([str(frame_in), str(frame_out)])

        product_name = ay_entity.parent.name
        version_str = str(ay_entity.version).zfill(3)
        version_name = f"{product_name}_v{version_str}"

        data[sg_parent_field] = sg_parent_entity
        data["code"] = version_name

    # Folder creation
    else:
        sg_type = ay_entity.folder_type

        # If parent field is different than project, add parent field to
        # data dictionary. Each project might have different parent fields
        # defined on each entity types. This way we secure that we are
        # always creating the entity with the correct parent field.
        if (
            sg_parent_field != "project"
            and sg_parent_entity["type"] != "Project"
        ):
            data[sg_parent_field] = sg_parent_entity
        data["code"] = ay_entity.name

    # Set status
    if ay_entity.status:
        entity = ay_entity
        project_entity = None
        while entity.parent:
            entity = entity.parent
            if entity.entity_type == "project":
                project_entity = entity
                break

        if project_entity:
            sg_status_code = get_sg_status_code(
                project_entity,
                ay_entity.status,
                get_sg_statuses(sg_session, sg_type),
            )
            if sg_status_code:
                data["sg_status_list"] = sg_status_code

    # Fill up data with any extra attributes from AYON we want to sync to SG
    own_values = dict(ay_entity.attribs.items())
    has_inherited = any(
        name in own_values and own_values[name] is None
        for name in custom_attribs_map
    )
    attr_values = {}

    # Inherited attributes, read from core attrib values
    if has_inherited:
        server_entity = None
        if ay_entity.entity_type == "folder":
            server_entity = ayon_api.get_folder_by_id(
                ay_entity.project_name,
                ay_entity.id, fields={"attrib"}
            )
        elif ay_entity.entity_type == "task":
            server_entity = ayon_api.get_task_by_id(
                ay_entity.project_name,
                ay_entity.id,
                fields={"attrib"}
            )
        if server_entity:
            attr_values.update(server_entity["attrib"])

    attr_values.update(ay_entity.attribs.to_dict())

    data |= get_sg_custom_attributes_data(
        sg_session,
        attr_values,
        sg_type,
        custom_attribs_map
    )

    try:
        sg_entity = sg_session.create(sg_type, data)
    except Exception as e:
        log.error(
            f"Unable to create SG entity {sg_type} with data: {data}")
        raise e

    compatibility_settings = addon_settings.get("compatibility_settings", {})
    default_task_type = compatibility_settings.get("default_task_type")

    return get_sg_entity_as_ay_dict(
        sg_session,
        sg_entity["type"],
        sg_entity["id"],
        sg_project_code_field,
        default_task_type,
        custom_attribs_map=custom_attribs_map
    )


def update_movie_paths(
    sg_session: shotgun_api3.Shotgun,
    ayon_entity_hub: ayon_api.entity_hub.EntityHub,
    payload: dict
):
    """Uses prepare sg_* field to store sg_path_to_* to particular Version"""
    ay_version_id = payload.pop("versionId")
    log.info(f"Updating paths '{ay_version_id}'")

    ay_version_entity = ayon_entity_hub.get_version_by_id(ay_version_id)
    if not ay_version_entity:
        raise ValueError(
            "Event has a non existent version entity "
            f"'{ay_version_id}'"
        )

    sg_version_id = ay_version_entity.attribs.get(SHOTGRID_ID_ATTRIB)
    sg_version_type = ay_version_entity.attribs.get(SHOTGRID_TYPE_ATTRIB)

    if not sg_version_id:
        raise ValueError(f"Version '{ay_version_id} not yet synched to SG.")

    sg_session.update(
        sg_version_type,
        sg_version_id,
        payload
    )


def upload_ay_reviewable_to_sg(
    sg_session: shotgun_api3.Shotgun,
    ayon_entity_hub: ayon_api.entity_hub.EntityHub,
    ay_version_id: int,
):
    log.info(f"Uploading reviewable for '{ay_version_id}'")
    ay_project_name = ayon_entity_hub.project_name

    ay_version_entity = ayon_entity_hub.get_version_by_id(ay_version_id)
    if not ay_version_entity:
        raise ValueError(
            "Event has a non existent version entity "
            f"'{ay_version_id}'"
        )

    sg_version_id = ay_version_entity.attribs.get(SHOTGRID_ID_ATTRIB)
    sg_version_type = ay_version_entity.attribs.get(SHOTGRID_TYPE_ATTRIB)

    if not sg_version_id:
        raise ValueError(f"Version '{ay_version_id} not yet synched to SG.")

    get_revieawables_url = (
        f"projects/{ay_project_name}/versions/{ay_version_id}/reviewables"
    )

    response = ayon_api.get(get_revieawables_url)
    try:
        first_reviewable = response.data["reviewables"][0]

    # Valid version without reviewables, nothing to upload.
    except IndexError:
        log.debug("Version %s does not contain any reviewable.", ay_version_id)
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_file_path = os.path.join(
            temp_dir,
            first_reviewable["filename"]
        )
        log.debug(f'Creating temp file at: {temp_file_path}')
        ayon_api.download_project_file(
            project_name=ay_project_name,
            file_id=first_reviewable["fileId"],
            filepath=temp_file_path,
            chunk_size=1024 * 1024,  # 1MB chunks - limits memory usage
        )

        file_size = os.path.getsize(temp_file_path)
        log.info(f"Uploading '{temp_file_path}' ({file_size} bytes)")
        sg_file_id = sg_session.upload(
            "Version",
            sg_version_id,
            temp_file_path,
            field_name="sg_uploaded_movie",
        )
        log.debug(f"Uploaded file to SG with id: {sg_file_id}")

        get_version_thumbnail_url = (f"projects/{ay_project_name}/versions/"
                    f"{ay_version_id}/thumbnail")

        response = ayon_api.get(get_version_thumbnail_url)
        if not response:
            log.warning(f"No thumbnail for '{ay_version_id}'.")
            return

        log.debug(f"Creating thumbnail file at: {temp_file_path}")
        temp_file_path = os.path.join(temp_dir, "thumbnail.jpg")
        with open(temp_file_path, 'w+b') as temp_file:
            temp_file.write(response.content)

        sg_session.upload_thumbnail(
            sg_version_type, sg_version_id, temp_file_path
        )
