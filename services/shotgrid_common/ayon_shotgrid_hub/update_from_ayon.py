"""Module that handles creation, update or removal of SG entities based on AYON events.
"""
from typing import Dict, List, Any

import shotgun_api3

import ayon_api
from ayon_api.exceptions import FolderNotFound

from utils import (
    get_sg_status_code,
    get_sg_statuses,
    get_sg_tags,
    get_sg_custom_attributes_data,
    create_new_sg_entity
)
from constants import (
    CUST_FIELD_CODE_ID,  # Shotgrid Field for the AYON ID.
    SHOTGRID_ID_ATTRIB,  # AYON Entity Attribute.
    SHOTGRID_TYPE_ATTRIB,  # AYON Entity Attribute.
)

from utils import get_logger


log = get_logger(__file__)


def create_sg_entity_from_ayon_event(
    ayon_event: Dict,
    sg_session: shotgun_api3.Shotgun,
    ayon_entity_hub: ayon_api.entity_hub.EntityHub,
    sg_project: Dict,
    sg_enabled_entities: List[str],
    sg_project_code_field: str,
    custom_attribs_map: Dict[str, str],
    addon_settings: Dict[str, Any],
):
    """Create a Shotgrid entity from an AYON event.

    Args:
        sg_event (dict): AYON event.
        sg_session (shotgun_api3.Shotgun): The Shotgrid API session.
        ayon_entity_hub (ayon_api.entity_hub.EntityHub): The AYON EntityHub.
        sg_project (dict): The Shotgrid project.
        sg_enabled_entities (list): List of Shotgrid entities to be enabled.
        sg_project_code_field (str): 'code' most likely
        custom_attribs_map (dict): Dictionary that maps a list of attribute names from
            AYON to Shotgrid.

    Raises:
        ValueError: If the AYON entity does not exist.

    Returns:
        ay_entity (ayon_api.entity_hub.EntityHub.Entity): source AYON entity
            with updated Shotgrid ID and Type attributes.
    """
    ay_id = ayon_event["summary"]["entityId"]
    ay_entity = ayon_entity_hub.get_or_query_entity_by_id(
        ay_id, ["folder", "task", "version"])

    if not ay_entity:
        raise ValueError(
            "Event has a non existent entity? "
            f"{ayon_event['summary']['entityId']}"
        )

    # Ignore hero versions sync.
    if ay_entity.entity_type == "version" and ay_entity.version < 0:
        log.info(
            f"Skip hero version entity processing from AYON '{ay_entity}'. "
        )
        return ay_entity

    sg_id = ay_entity.attribs.get("shotgridId")
    sg_type = ay_entity.attribs.get("shotgridType")

    if not sg_type:
        if ay_entity.entity_type == "task":
            sg_type = "Task"
        elif ay_entity.entity_type == "version":
            sg_type = "Version"
        else:
            sg_type = ay_entity.folder_type

    sg_entity = None

    if sg_id is not None:
        try:
            sg_id = int(sg_id)
        except (ValueError, TypeError):
            log.warning(
                f"Skip SG entity processing from AYON '{ay_entity}'. "
                f"AYON entity defines an invalid non-integer sg_id '{sg_id}'."
            )
            return ay_entity

    if sg_id and sg_type:
        sg_entity = sg_session.find_one(sg_type, [["id", "is", sg_id]])

    if sg_entity:
        log.warning(f"Entity {sg_entity} already exists in Shotgrid!")
        return ay_entity

    try:
        sg_parent_entity = _get_sg_parent_entity(
            sg_session, ay_entity, ayon_event)

        if (
            ay_entity.entity_type == "folder"
            and ay_entity.folder_type == "AssetCategory"
        ):
            # AssetCategory is special, we don't want to create it in Shotgrid
            # but we need to assign Shotgrid ID and Type to it
            sg_entity = {
                "attribs": {
                    SHOTGRID_ID_ATTRIB: ay_entity.name.lower(),
                    SHOTGRID_TYPE_ATTRIB: "AssetCategory",
                }
            }
        else:
            sg_entity = create_new_sg_entity(
                ay_entity,
                sg_session,
                sg_project,
                sg_parent_entity,
                sg_enabled_entities,
                sg_project_code_field,
                custom_attribs_map,
                addon_settings,
                ayon_event["project"]
            )
            if not sg_entity:
                log.warning(f"Couldn't create SG entity for '{ay_id}")

        if not sg_entity:
            if hasattr(ay_entity, "folder_type"):
                log.warning(
                    f"Unable to create `{ay_entity.folder_type}` <{ay_id}> "
                    "in Shotgrid!"
                )
            else:
                log.warning(
                    f"Unable to create `{ay_entity.entity_type}` <{ay_id}> "
                    "in Shotgrid!"
                )
            return ay_entity

        sg_id = sg_entity["attribs"]["shotgridId"]
        sg_type = sg_entity["attribs"]["shotgridType"]
        log.info(f"Created Shotgrid entity: {sg_id} of {sg_type}")

        ay_entity.attribs.set(
            SHOTGRID_ID_ATTRIB,
            sg_id
        )
        ay_entity.attribs.set(
            SHOTGRID_TYPE_ATTRIB,
            sg_type
        )
        ayon_entity_hub.commit_changes()
        return ay_entity

    except Exception:
        log.error(
            f"Unable to create {sg_type} <{ay_id}> in Shotgrid!",
            exc_info=True
        )
        return None


def sync_sg_playlist_from_ayon_event(
    ayon_event: Dict,
    sg_session: shotgun_api3.Shotgun,
    ayon_entity_hub: ayon_api.entity_hub.EntityHub,
    sg_project: Dict
):
    log.debug(f"{ayon_event = }")
    # check if it's a list of versions
    # lists of folders/tasks are not supported by SG
    list_type = ayon_event["summary"].get("entity_type")
    if not list_type == "version":
        log.info("Only EntityLists of type 'version' are supported.")
        return

    # get all versions in the list
    # and their corresponding SG IDs
    entity_list = None
    try: # gotta try here since on delete the EntityList doesn't exist anymore
        # get_entity_list() doesn't return the linked versions, so i use the rest variant here
        entity_list = ayon_api.get_entity_list_rest(
            project_name=sg_project["name"],
            list_id=ayon_event["summary"]["id"],
        )
    except Exception:
        log.info("EntityList couldn't be fetched. We're probably deleting the list.")

    sg_versions = []
    if entity_list:
        version_ids = [entity["entityId"] for entity in entity_list["items"]]
        ay_versions = ayon_api.get_versions(
            project_name=sg_project["name"],
            version_ids=version_ids,
            fields=["attrib.shotgridId"]
        )
        sg_versions = []
        for version in ay_versions:
            sg_id = version["attrib"].get("shotgridId")
            if sg_id:
                sg_versions.append({"type": "Version", "id": int(sg_id)})

    match ayon_event["topic"]:
        case "entity_list.created":
            if not entity_list:
                log.error("EntityList not found, cannot create SG Playlist.")
                return
            log.info(f"Creating new SG Playlist from AYON EntityList {entity_list['label']}")
            playlist = sg_session.create(
                "Playlist",
                {
                    "project": {
                        "type": "Project",
                        "id": sg_project["id"]
                    },
                    "code": ayon_event["summary"]["label"],
                    "versions": sg_versions,  # link versions to sg playlist
                    "sg_ayon_id": entity_list["id"],
                }
            )
            log.info(f"Creating SG Playlist: {playlist['id']}")

            # save back sg id on ayon entity list
            # this will trigger the update event next!
            ayon_api.raw_patch(
                f"/projects/{sg_project['name']}/lists/{entity_list['id']}",
                json={
                    "attrib": {"sg_id": playlist["id"]}
                }
            )
        case "entity_list.changed":
            if not entity_list:
                log.error("EntityList not found, cannot update SG Playlist.")
                return
            if not entity_list["attrib"].get("sg_id"):
                log.error("SG Playlist ID not found on AYON EntityList")

            list_sg_id = entity_list["attrib"]["sg_id"]
            log.info(f"Updating SG Playlist {list_sg_id}")
            sg_session.update(
                "Playlist",
                int(list_sg_id),
                {
                    "versions": sg_versions,
                    "locked": not entity_list.get("active", True),
                    "code": entity_list["label"],
                }
            )
        case "entity_list.deleted":
            ayon_list_id = ayon_event["summary"]["id"]
            sg_playlist = sg_session.find_one(
                "Playlist",
                filters=[["sg_ayon_id", "is", ayon_list_id]]
            )
            if not sg_playlist:
                log.error(
                    f"Could not find SG Playlist for AYON EntityList ID "
                    f"{ayon_list_id}"
                )
                return

            log.info(f"Deleting SG Playlist {sg_playlist['id']}")
            sg_session.delete(
                "Playlist",
                int(sg_playlist["id"])
            )


def _get_parent_sg_id_type(ay_entity):
    """ Find the closest parent linked to a Shotgrid entity.

    Generic folders without a Shotgrid link and AssetCategory folders are
    skipped: an asset category is a field of the Asset in Shotgrid, not an
    entity, and its folder holds the category name instead of an id.
    """
    parent = ay_entity.parent
    while parent is not None:
        sg_parent_id = parent.attribs.get(SHOTGRID_ID_ATTRIB)
        sg_parent_type = parent.attribs.get(SHOTGRID_TYPE_ATTRIB)
        if (
            sg_parent_id
            and sg_parent_type
            and sg_parent_type != "AssetCategory"
        ):
            return sg_parent_id, sg_parent_type
        parent = parent.parent

    return None, None


def _get_sg_parent_entity(sg_session, ay_entity, ayon_event):
    """Returns SG parent for currently created ay_entity

    Raises:
        ValueError: If incorrect values for finding SG parent are used.
        FolderNotFound: if AYON folder parent does not exist.

    Returns:
        Optional[Dict[str, str]]  {"id": XXXX, "type": "Asset|.."}
    """
    if ay_entity.entity_type == "version":
        folder_id = ay_entity.parent.parent.id
        ayon_asset = ayon_api.get_folder_by_id(
            ayon_event["project"], folder_id)

        if not ayon_asset:
            raise FolderNotFound(ayon_event["project"], folder_id)

        sg_parent_id = ayon_asset["attrib"].get(SHOTGRID_ID_ATTRIB)
        sg_parent_type = ayon_asset["attrib"].get(SHOTGRID_TYPE_ATTRIB)
    else:
        sg_parent_id, sg_parent_type = _get_parent_sg_id_type(ay_entity)

    try:
        if sg_parent_id is not None:
            sg_parent_id = int(sg_parent_id)
    except (ValueError, TypeError):
        raise ValueError(
            f"Could not find valid SG parent for {ay_entity}. "
            f"Invalid format provided for ID: '{sg_parent_id}'."
        )

    if (
        not sg_parent_id
        or not sg_parent_type
    ):
        raise ValueError(
            f"Could not find valid SG parent for {ay_entity}."
            f" Looked for ID: '{sg_parent_id}' and Type: '{sg_parent_type}'."
        )

    sg_parent_entity = sg_session.find_one(
        sg_parent_type,
        filters=[[
            "id",
            "is",
            sg_parent_id
        ]]
    )
    return sg_parent_entity


def update_sg_entity_from_ayon_event(
    ayon_event: Dict,
    sg_session: shotgun_api3.Shotgun,
    ayon_entity_hub: ayon_api.entity_hub.EntityHub,
    sg_project: Dict,
    sg_enabled_entities: List[str],
    sg_project_code_field: [str],
    custom_attribs_map: Dict[str, str],
    addon_settings: Dict[str, Any],
):
    """Try to update a Shotgrid entity from an AYON event.

    Args:
        sg_event (dict): The `meta` key from a Shotgrid Event.
        sg_session (shotgun_api3.Shotgun): The Shotgrid API session.
        ayon_entity_hub (ayon_api.entity_hub.EntityHub): The AYON EntityHub.
        custom_attribs_map (dict): A mapping of custom attributes to update.

    Returns:
        sg_entity (dict): The modified Shotgrid entity.

    """
    ay_id = ayon_event["summary"]["entityId"]
    ay_entity = ayon_entity_hub.get_or_query_entity_by_id(
        ay_id, ["folder", "task", "version"])

    if not ay_entity:
        raise ValueError(
            "Event has a non existent entity? "
            f"{ayon_event['summary']['entityId']}"
        )

    sg_id = ay_entity.attribs.get("shotgridId")
    sg_entity_type = ay_entity.attribs.get("shotgridType")

    # react to an AYON entity being updated
    # that does not exist yet in Shotgrid.
    if sg_id is None:

        # Create SG entity and update existing ay_entity.
        ay_entity = create_sg_entity_from_ayon_event(
            ayon_event,
            sg_session,
            ayon_entity_hub,
            sg_project,
            sg_enabled_entities,
            sg_project_code_field,
            custom_attribs_map,
            addon_settings,
        )

        if ay_entity is None:
            raise ValueError(
                "Unable to create the Shotgrid entity of "
                f"{ayon_event['summary']['entityId']}."
            )

        sg_id = ay_entity.attribs.get("shotgridId")
        sg_entity_type = ay_entity.attribs.get("shotgridType")

        if sg_id is None:
            if ay_entity.entity_type == "version" and ay_entity.version < 0:
                log.info(f"Skip hero version entity processing from AYON '{ay_entity}'. ")
            else:
                log.warning(f"Could not create SG entity from {ay_entity}.")
            return None

    if sg_entity_type == "AssetCategory":
        log.info(
            f"AssetCategory '{ay_entity.name}' has no entity in Shotgrid, "
            "nothing to update."
        )
        return None

    try:
        sg_field_name = "code"
        if ay_entity["entity_type"] == "task":
            sg_field_name = "content"

        data_to_update = {
            CUST_FIELD_CODE_ID: ay_entity["id"]
        }

        # Only renames send the name: Shotgrid renames only change the AYON
        # label, so sending the name on other changes would undo them.
        if ayon_event["topic"].endswith(".renamed"):
            try:
                data_to_update[sg_field_name] = ay_entity["name"]
            except NotImplementedError:
                pass  # Version does not have a name.

        # Add any possible new values to update
        new_attribs = ayon_event["payload"].get("newValue")

        if isinstance(new_attribs, dict):
            # If payload newValue is a dict it means it's an attribute update
            # but this only apply to case were attribs key is in the
            # newValue dict
            if "attribs" in new_attribs:
                new_attribs = new_attribs["attribs"]

            # If attribute value is None, it could be because attribute
            # got reset to inherit from parent. Gather new values explicitly
            # from the folder entity.
            if None in new_attribs.values():
                if ay_entity.entity_type == "task":
                    get_entity_by_id = ayon_api.get_task_by_id
                else:
                    get_entity_by_id = ayon_api.get_folder_by_id
                server_entity = get_entity_by_id(
                    ayon_event["project"],
                    ayon_event["summary"]["entityId"],
                )
                new_attribs = {
                    key: server_entity["attrib"].get(key)
                    for key in new_attribs
                }

        # Label changed, a removed label falls back to the name
        elif ayon_event["topic"].endswith("label_changed"):
            new_value = ayon_event["payload"].get("newValue")
            data_to_update[sg_field_name] = new_value or ay_entity["name"]
            new_attribs = None

        # Otherwise it's a tag/status update
        elif ayon_event["topic"].endswith("status_changed"):
            sg_statuses = get_sg_statuses(sg_session, sg_entity_type)
            sg_status_code = get_sg_status_code(
                ayon_entity_hub.project_entity, new_attribs, sg_statuses
            )
            if sg_status_code:
                new_attribs = {"status": sg_status_code}
            else:
                log.error(
                    f"Unable to update '{sg_entity_type}' with status "
                    f"'{new_attribs}' in Shotgrid as it's not compatible! "
                    f"It should be one of: {sg_statuses}"
                )
                return None

        elif ayon_event["topic"].endswith("tags_changed"):
            tags_event_list = new_attribs
            new_attribs = {"tags": []}
            sg_tags = get_sg_tags(sg_session)
            for tag_name in tags_event_list:
                if tag_name.lower() in sg_tags:
                    tag_id = sg_tags[tag_name.lower()]
                else:
                    log.info(
                        f"Tag '{tag_name}' not found in ShotGrid, "
                        "creating a new one."
                    )
                    new_tag = sg_session.create("Tag", {'name': tag_name})
                    tag_id = new_tag["id"]

                new_attribs["tags"].append(
                    {"name": tag_name, "id": tag_id, "type": "Tag"}
                )
        elif ayon_event["topic"].endswith("assignees_changed"):
            sg_assignees = []
            for user_name in new_attribs:
                ayon_user = ayon_api.get_user(user_name)
                if not ayon_user or not (ayon_user.get("data") or {}).get(
                    "sg_user_id"
                ):
                    log.warning(f"User {user_name} is not synched to SG yet.")
                    continue
                sg_assignees.append(
                    {"type": "HumanUser",
                     "id": ayon_user["data"]["sg_user_id"]}
                )
            new_attribs = {"assignees": sg_assignees}
        else:
            log.warning(
                "Unknown event type, skipping update of custom attribs.")
            new_attribs = None

        if new_attribs:
            data_to_update.update(
                get_sg_custom_attributes_data(
                    sg_session,
                    new_attribs,
                    sg_entity_type,
                    custom_attribs_map
                )
            )

        sg_entity = sg_session.update(
            sg_entity_type,
            int(sg_id),
            data_to_update
        )
        log.info(f"Updated ShotGrid entity: {sg_entity}")

    except Exception:
        log.error(
            f"Unable to update {sg_entity_type} <{sg_id}> in ShotGrid!",
            exc_info=True
        )
        # Fail the event so it is retried, the change would be lost.
        raise

    # SG has no inheritance and AYON only sends an event for the
    # changed folder, update any children inheriting the attributes.
    if (
        ay_entity.entity_type == "folder"
        and ayon_event["topic"].endswith("attrib_changed")
        and isinstance(new_attribs, dict)
    ):
        try:
            _update_sg_inherited_children(
                ayon_event["project"],
                ay_entity.id,
                [name for name in new_attribs if name in custom_attribs_map],
                sg_session,
                custom_attribs_map,
            )
        except Exception:
            log.error(
                f"Unable to update children of {sg_entity_type} <{sg_id}> "
                "inheriting attributes in ShotGrid!",
                exc_info=True
            )
            # Fail the event so it is retried, the children would keep
            # their old values.
            raise

    return sg_entity


def _update_sg_inherited_children(
    project_name: str,
    folder_id: str,
    attrib_names: List[str],
    sg_session: shotgun_api3.Shotgun,
    custom_attribs_map: Dict[str, str],
):
    """Update in Shotgrid the children inheriting the changed attributes.

    Args:
        project_name (str): The AYON project name.
        folder_id (str): The AYON folder whose attributes changed.
        attrib_names (list[str]): The changed attributes.
        sg_session (shotgun_api3.Shotgun): The Shotgrid API session.
        custom_attribs_map (dict): A mapping of custom attributes to update.
    """
    if not attrib_names:
        return

    batch_data = []
    # Inheriting children share the same values, compute SG data once
    # per entity type to avoid reading the SG schema for every child.
    sg_data_cache = {}

    def get_inherited_attrib_names(ay_entity, parent_names):
        # `ownAttrib` holds all attributes, None when inherited.
        own_attrib = ay_entity.get("own_attributes")
        if own_attrib is None:
            own_attrib = ay_entity["ownAttrib"]

        return {
            name for name in parent_names
            if own_attrib.get(name) is None
        }

    def add_to_batch(ay_entity, names):
        attribs = ay_entity["attrib"]
        sg_id = attribs.get(SHOTGRID_ID_ATTRIB)
        sg_type = attribs.get(SHOTGRID_TYPE_ATTRIB)
        if not sg_id or not sg_type:
            return

        cache_key = (sg_type, frozenset(names))
        if cache_key not in sg_data_cache:
            sg_data_cache[cache_key] = get_sg_custom_attributes_data(
                sg_session,
                {name: attribs.get(name) for name in names},
                sg_type,
                custom_attribs_map,
            )

        if sg_data_cache[cache_key]:
            batch_data.append({
                "request_type": "update",
                "entity_type": sg_type,
                "entity_id": int(sg_id),
                "data": sg_data_cache[cache_key],
            })

    # folder id -> attributes it inherits from the changed folder
    inherited_by_folder_id = {folder_id: set(attrib_names)}
    while inherited_by_folder_id:
        folder_ids = list(inherited_by_folder_id)

        for task in ayon_api.get_tasks(
            project_name,
            folder_ids=folder_ids,
            own_attributes=True
        ):
            inh_attr_names = get_inherited_attrib_names(
                task,
                inherited_by_folder_id[task["folderId"]]
            )
            if inh_attr_names:
                add_to_batch(task, inh_attr_names)

        children_inherited = {}
        for folder in ayon_api.get_folders(
            project_name,
            parent_ids=folder_ids,
            own_attributes=True
        ):
            inh_attr_names = get_inherited_attrib_names(
                folder,
                inherited_by_folder_id[folder["parentId"]]
            )
            if inh_attr_names:
                children_inherited[folder["id"]] = inh_attr_names
                add_to_batch(folder, inh_attr_names)

        inherited_by_folder_id = children_inherited

    if batch_data:
        sg_session.batch(batch_data)
        log.info(
            f"Updated {len(batch_data)} ShotGrid entities "
            f"inheriting {attrib_names}."
        )


def remove_sg_entity_from_ayon_event(
    ayon_event: Dict,
    sg_session: shotgun_api3.Shotgun
):
    """Try to remove a Shotgrid entity from an AYON event.

    Args:
        ayon_event (dict): The `meta` key from a Shotgrid Event.
        sg_session (shotgun_api3.Shotgun): The Shotgrid API session.
    """
    ay_id = ayon_event["payload"]["entityData"]["id"]
    log.debug(f"Removing Shotgrid entity: {ayon_event['payload']}")

    sg_id = ayon_event["payload"]["entityData"]["attrib"].get("shotgridId")

    if not sg_id:
        ay_entity_path = ayon_event["payload"]["entityData"]["path"]
        log.warning(
            f"Entity '{ay_entity_path}' does not have a "
            "ShotGrid ID to remove."
        )
        return

    entity_data = ayon_event["payload"]["entityData"]
    sg_type = (
        entity_data["attrib"].get("shotgridType")
        or entity_data.get("folderType")
    )

    if sg_type == "AssetCategory":
        log.info(
            f"AssetCategory '{entity_data.get('name')}' has no entity in "
            "Shotgrid, nothing to remove."
        )
        return

    try:
        sg_id = int(sg_id)
    except (TypeError, ValueError):
        log.warning(
            f"Entity '{entity_data.get('path')}' has an invalid ShotGrid "
            f"ID '{sg_id}', looking it up by its AYON ID."
        )
        sg_id = None

    if sg_id:
        sg_entity = sg_session.find_one(
            sg_type,
            filters=[["id", "is", sg_id]]
        )
    else:
        sg_entity = sg_session.find_one(
            sg_type,
            filters=[[CUST_FIELD_CODE_ID, "is", ay_id]]
        )

    if not sg_entity:
        log.warning(
            f"Unable to find AYON entity with id '{ay_id}' in Shotgrid.")
        return

    sg_id = sg_entity["id"]

    try:
        sg_session.delete(sg_type, int(sg_id))
        log.info(f"Retired Shotgrid entity: {sg_type} <{sg_id}>")
    except Exception:
        log.error(
            f"Unable to delete {sg_type} <{sg_id}> in Shotgrid!",
            exc_info=True
        )
