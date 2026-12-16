import json
import itertools
import collections
import shotgun_api3
from typing import Dict, List, Union, Any

import ayon_api
from ayon_api.entity_hub import (
    TaskEntity,
    FolderEntity,
)

from constants import (
    CUST_FIELD_CODE_ID,
    CUST_FIELD_CODE_SYNC,
    SHOTGRID_ID_ATTRIB,
    SHOTGRID_TYPE_ATTRIB,
)

from utils import (
    get_sg_entities,
    get_sg_entity_as_ay_dict,
    get_sg_custom_attributes_data,
    create_new_sg_entity,
    upload_ay_reviewable_to_sg,
    get_sg_status_code,
    get_sg_statuses,
)

from utils import get_logger

from .update_from_ayon import sync_sg_playlist_from_ayon_event


log = get_logger(__file__)


def match_ayon_hierarchy_in_shotgrid(
    entity_hub: ayon_api.entity_hub.EntityHub,
    sg_project: Dict,
    sg_session: shotgun_api3.Shotgun,
    sg_enabled_entities: List[str],
    project_code_field: str,
    custom_attribs_map: Dict[str, str],
    addon_settings: Dict[str, Any],
):
    """Replicate an AYON project into Shotgrid.

    This function creates a "deck" which we keep increasing while traversing
    the AYON project and finding new children, this is more efficient than
    creating a dictionary with the whole AYON project structure since we
    `popleft` the elements when processing them.

    Args:
        entity_hub (ayon_api.entity_hub.EntityHub): The AYON EntityHub.
        sg_project (dict): The Shotgrid project.
        sg_session (shotgun_api3.Shotgun): The Shotgrid session.
        project_code_field (str): The Shotgrid project code field.
        sg_enabled_entities (list): List of Shotgrid entities to be enabled.
        custom_attribs_map (dict): Dictionary of extra attributes to
            store in the SG entity.
        addon_settings (dict): The addon settings.
    """
    log.info("Getting AYON entities.")
    entity_hub.fetch_hierarchy_entities()

    # Force resolve all attrib values.
    # (entity_hub only holds non-inherited attribute values).
    resolved_attribs_by_id = {
        entity["id"]: entity["attrib"]
        for entity in itertools.chain(
            ayon_api.get_folders(
                entity_hub.project_name, fields={"id", "attrib"}),
            ayon_api.get_tasks(
                entity_hub.project_name, fields={"id", "attrib"}),
        )
    }

    log.info("Getting Shotgrid entities.")
    sg_ay_dicts, sg_ay_dicts_parents = get_sg_entities(
        sg_session,
        sg_project,
        sg_enabled_entities,
        project_code_field,
        custom_attribs_map,
        addon_settings=addon_settings,
    )
    compatibility_settings = addon_settings.get("compatibility_settings", {})
    default_task_type = compatibility_settings.get("default_task_type")

    ay_entity_deck = collections.deque()

    # Append the AYON project's direct children into processing queue
    for ay_entity_child in entity_hub._entities_by_parent_id[
            entity_hub.project_name]:
        ay_entity_deck.append((
            get_sg_entity_as_ay_dict(
                sg_session,
                "Project",
                sg_project["id"],
                project_code_field,
                default_task_type,
                custom_attribs_map=custom_attribs_map
            ),
            ay_entity_child
        ))

    ay_project_sync_status = "Synced"
    processed_ids = set()

    all_sg_statuses = {}

    while ay_entity_deck:
        (sg_ay_parent_entity, ay_entity) = ay_entity_deck.popleft()
        log.debug(f"Processing entity: '{ay_entity}'")

        sg_ay_dict = None

        # Skip entities that are not tasks or folders
        if ay_entity.entity_type not in ["task", "folder", "version"]:
            log.warning(
                f"Entity '{ay_entity.name}' is not a task, folder or version, "
                f"skipping..."
            )
            # even the folder is not synced, we need to process its children
            _add_items_to_queue(
                entity_hub, ay_entity_deck, ay_entity, sg_ay_parent_entity
            )
            continue

        # only sync folders with type in sg_enabled_entities and tasks
        if (
            ay_entity.entity_type == "folder"
            and ay_entity.folder_type not in sg_enabled_entities
        ):
            log.warning(
                f"Entity '{ay_entity.name}' is not enabled in "
                "Shotgrid, skipping..."
            )
            # even the folder is not synced, we need to process its children
            _add_items_to_queue(
                entity_hub, ay_entity_deck, ay_entity, sg_ay_parent_entity
            )
            continue

        sg_entity_id = ay_entity.attribs.get(SHOTGRID_ID_ATTRIB, None)
        sg_entity_type = ay_entity.attribs.get(SHOTGRID_TYPE_ATTRIB, "")
        sg_dict_id = f"{sg_entity_type}_{sg_entity_id}"

        # AssetCategory folders hold the category name as their ShotGrid
        # ID, check them before the ID is read as a number.
        if sg_entity_type == "AssetCategory":
            log.warning(
                f"Entity '{ay_entity.name}' is an AssetCategory, skipping..."
            )
            # even the folder is not synced, we need to process its children
            _add_items_to_queue(
                entity_hub, ay_entity_deck, ay_entity, sg_ay_parent_entity
            )
            continue

        if sg_entity_id and sg_entity_id == "removed":
            # if SG entity is removed then it is marked as "removed"
            log.info(
                f"Entity '{ay_entity.name}' was removed from "
                "ShotGrid, skipping..."
            )
            continue
        elif sg_entity_id:
            sg_entity_id = int(sg_entity_id)

        # make sure we don't process the same entity twice
        if sg_dict_id in processed_ids:
            msg = (
                f"Entity {sg_entity_id} already processed, skipping..."
                f"Sg Ay Dict: {sg_ay_dict} - "
                f"SG Ay Parent Entity: {sg_ay_parent_entity}"
            )
            log.warning(msg)
            continue

        # entity was already synced before and we need to update it
        if sg_entity_id and sg_dict_id in sg_ay_dicts:
            sg_ay_dict = sg_ay_dicts[sg_dict_id]
            log.info(
                f"Entity already exists in Shotgrid {sg_ay_dict['name']}")

            if sg_ay_dict["data"][CUST_FIELD_CODE_ID] != ay_entity.id:
                # QUESTION: Can this situation even occur?
                log.warning(
                    "Shotgrid record for AYON id does not match..."
                    f"SG: {sg_ay_dict['data'][CUST_FIELD_CODE_ID]} - "
                    f"AYON: {ay_entity.id}"
                )
                try:
                    log.info("Updating SG entity with AYON id...")
                    sg_session.update(
                        sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB],
                        sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB],
                        {
                            CUST_FIELD_CODE_ID: ay_entity.id,
                            CUST_FIELD_CODE_SYNC: "Synced",
                        },
                    )
                except Exception:
                    log.error(
                        f"Unable to update SG entity {sg_ay_dict['name']}",
                        exc_info=True
                    )
                    ay_project_sync_status = "Failed"

            attrib_values = {}
            if sg_entity_type in all_sg_statuses:
                sg_statuses = all_sg_statuses[sg_entity_type]
            else:
                sg_statuses = get_sg_statuses(sg_session, sg_entity_type)
                all_sg_statuses[sg_entity_type] = sg_statuses.copy()

            sg_status_code = get_sg_status_code(
                entity_hub.project_entity, ay_entity.status, sg_statuses
            )
            if sg_status_code:
                attrib_values["status"] = sg_status_code

            # Resolved values for folders and tasks, versions do not
            # inherit attributes so their own values are complete.
            if ay_entity.id in resolved_attribs_by_id:
                attrib_values.update(resolved_attribs_by_id[ay_entity.id])
            else:
                attrib_values.update(ay_entity.attribs.to_dict())

            # Ensure name still matching folder/task label or name
            data_to_update = {}
            try:
                name = ay_entity.label or ay_entity.get_name()

            except NotImplementedError:
                pass

            else:
                if name != sg_ay_dict.get("name"):
                    sg_name_field = "content" if sg_entity_type == "Task" else "code"
                    data_to_update = {sg_name_field: name}

            data_to_update.update(
                get_sg_custom_attributes_data(
                    sg_session,
                    attrib_values,
                    sg_entity_type,
                    custom_attribs_map
                )
            )
            if data_to_update:
                log.info("Syncing custom attributes on entity.")
                sg_session.update(
                    sg_entity_type,
                    sg_entity_id,
                    data_to_update
                )

        # entity was not synced before and need to be created
        if not sg_entity_id or not sg_ay_dict:
            sg_parent_entity = sg_session.find_one(
                sg_ay_parent_entity["attribs"][SHOTGRID_TYPE_ATTRIB],
                filters=[[
                    "id",
                    "is",
                    int(sg_ay_parent_entity["attribs"][SHOTGRID_ID_ATTRIB])
                ]]
            )

            sg_ay_dict = create_new_sg_entity(
                ay_entity,
                sg_session,
                sg_project,
                sg_parent_entity,
                sg_enabled_entities,
                project_code_field,
                custom_attribs_map,
                addon_settings,
                entity_hub.project_name
            )

            if not sg_ay_dict:
                log.warning(f"AYON entity {ay_entity} not found in SG, "
                            "couldn't be created.")
                continue

            sg_entity_id = sg_ay_dict["attribs"][SHOTGRID_ID_ATTRIB]
            sg_dict_id = f'{sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB]}_{sg_entity_id}'
            sg_ay_dicts[sg_dict_id] = sg_ay_dict
            sg_parent_id = f'{sg_ay_parent_entity["attribs"][SHOTGRID_TYPE_ATTRIB]}_{sg_parent_entity["id"]}'
            sg_ay_dicts_parents[sg_parent_id].add(sg_dict_id)

            # add new Shotgrid ID and type to existing AYON entity
            ay_entity.attribs.set(
                SHOTGRID_ID_ATTRIB,
                sg_entity_id
            )
            ay_entity.attribs.set(
                SHOTGRID_TYPE_ATTRIB,
                sg_ay_dict["attribs"][SHOTGRID_TYPE_ATTRIB]
            )

            if ay_entity.entity_type == "version":
                upload_ay_reviewable_to_sg(
                    sg_session,
                    entity_hub,
                    ay_entity.id,
                )


        if not sg_ay_dict:
            log.warning(f"AYON entity {ay_entity} not found in SG, ignoring it")
            continue

        # add processed entity to the set for duplicity tracking
        processed_ids.add(sg_dict_id)

        _add_items_to_queue(entity_hub, ay_entity_deck, ay_entity, sg_ay_dict)

    try:
        # committing changes on project children
        entity_hub.commit_changes()
    except Exception:
        log.error("Unable to commit all entities to AYON!", exc_info=True)

    # Sync project attributes from AYON to ShotGrid
    data_to_update = {
        CUST_FIELD_CODE_ID: entity_hub.project_name,
        CUST_FIELD_CODE_SYNC: ay_project_sync_status
    }
    data_to_update |= get_sg_custom_attributes_data(
        sg_session,
        entity_hub.project_entity.attribs.to_dict(),
        "Project",
        custom_attribs_map,
    )
    sg_session.update(
        "Project",
        sg_project["id"],
        data_to_update
    )

    entity_hub.project_entity.attribs.set(
        SHOTGRID_ID_ATTRIB,
        sg_project["id"]
    )

    entity_hub.project_entity.attribs.set(
        SHOTGRID_TYPE_ATTRIB,
        "Project"
    )

    # committing changes on project entity
    entity_hub.commit_changes()

    # Sync AYON playlists
    entity_lists = ayon_api.get_entity_lists(
        entity_hub.project_name,
        fields=["id", "label", "entityType", "allAttrib"],
    )
    for entity_list in entity_lists:
        if entity_list.get("entityType") != "version":
            log.debug(f"Entity list {entity_list['id']} is not a version entity.")
            continue

        all_attrib = entity_list.get("allAttrib")
        if isinstance(all_attrib, str):
            all_attrib = json.loads(all_attrib)
        sg_id = (all_attrib or {}).get("sg_id")
        topic = "entity_list.changed" if sg_id else "entity_list.created"

        sync_sg_playlist_from_ayon_event(
            {
                "topic": topic,
                "summary": {
                    "id": entity_list["id"],
                    "entity_type": "version",
                    "label": entity_list["label"],
                },
            },
            sg_session,
            entity_hub,
            sg_project,
        )


def _add_items_to_queue(
    entity_hub: ayon_api.entity_hub.EntityHub,
    ay_entity_deck: collections.deque,
    ay_entity: Union[TaskEntity, FolderEntity],
    sg_ay_dict: Dict
):
    """Helper method to add children of an entity to the processing queue.

    Args:
        entity_hub (ayon_api.entity_hub.EntityHub): The AYON EntityHub.
        ay_entity_deck (collections.deque): The AYON entity deck.
        ay_entity (Union[TaskEntity, FolderEntity]): The AYON entity.
        sg_ay_dict (Dict): The Shotgrid AYON entity dictionary.
    """
    # Add children entity
    for ay_entity_child in entity_hub._entities_by_parent_id.get(
                ay_entity.id, []
            ):
        ay_entity_deck.append((sg_ay_dict, ay_entity_child))

    # Add direct children version underneath
    versions = ayon_api.get_versions(entity_hub.project_name)
    for version in versions:
        product_entity = entity_hub.get_product_by_id(version["productId"])

        if product_entity.parent.id == ay_entity.id:

            # only sync non-hero versions
            if version["version"] < 0:
                log.info(f"Skip hero version entity processing from AYON '{version['id']}'. ")
                continue

            ay_entity_deck.append(
                (
                    sg_ay_dict,
                    entity_hub.get_version_by_id(version["id"])
                )
            )
