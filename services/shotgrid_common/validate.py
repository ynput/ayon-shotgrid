""" Validation
"""
import collections
import requests

import ayon_api
from ayon_api.entity_hub import EntityHub


import constants
from utils import get_logger, get_sg_project_enabled_entities


def check_project_disabled_entities(
    ay_project,
    sg_project,
    enabled_entities,
    sg_session,
):
    """ Ensure enabled SG entities are compatibles for a given project.
    """
    disabled_entities = []
    ay_entities = [
        folder["name"]
        for folder in ay_project.project_entity.folder_types
        if folder["name"] in enabled_entities
    ]

    sg_entities = [
        entity_name
        for entity_name, _ in get_sg_project_enabled_entities(
            sg_session,
            sg_project,
            enabled_entities
        )
    ]

    disabled_entities = [
        ay_entity
        for ay_entity in ay_entities
        if ay_entity not in sg_entities
    ]

    if disabled_entities:
        # This must be done manually and cannot be changed from the API yet.
        # https://community.shotgridsoftware.com/t/set-project-configuration-via-python/15416
        return (
            f"Unable to sync project {sg_project}, you need "
            f"to manually enable the following entities in Shotgrid: {disabled_entities}. "
            "This is done via Project > Project Actions > Tracking Settings."
        )

    return None


def _validate_project_statuses_mapping(
    ay_project,
    sg_project,
    enabled_entities,
    sg_session,
    log
):
    """ Ensure statuses are compatibles between SG and AYON
        for a a specific project.
    """
    report = []

    # Ayon statuses
    ay_project_entity =  EntityHub(ay_project["name"])
    ay_project_statuses = [
        status for status in ay_project_entity.project_entity.statuses
    ]

    # SG statuses for entities/folder
    for entity in enabled_entities:
        try:
            status_data = sg_session.schema_field_read(
                entity, project_entity=sg_project,
            )["sg_status_list"]["properties"]

        except KeyError:
            report.append(
                f'{ay_project["name"]}.{entity}: '
                "does not support statuses in Flow."
            )
            continue

        statuses = status_data["valid_values"]["value"]
        disabled_statuses = status_data["hidden_values"]["value"]
        sg_statuses = [
            status for status in statuses
            if status not in disabled_statuses
        ]

        entity_type = (
            entity.lower()
            if entity in ("Version", "Note", "Task") else "folder"
        )

        syncable_statuses = []
        for ay_status in ay_project_statuses:
            if entity_type not in ay_status.get_scope():
                continue

            for sg_status in sg_statuses:
                if ay_status.short_name.lower() == sg_status.lower():
                    syncable_statuses.append(sg_status)

        if syncable_statuses:
            report.append(
                f'{ay_project["name"]}.{entity}: '
                f"only {syncable_statuses} statuses will be synced, "
                "every other statuses will be ignored.",
            )
        else:
            report.append(
                f'{ay_project["name"]}.{entity}: '
                "no common statuses found in Flow and AYON "
                "statuses will not sync."
            )

    return report


def validate_sg_url(sg_url, verify=True):
    """ Ensure provided shotgrid_server URL is valid.

    Args:
        sg_url (str): The Flow site URL.
        verify (bool): Verify the TLS certificate, disabled together with
            the 'shotgrid_no_ssl_validation' setting.
    """
    try:
        resp = requests.get(sg_url, timeout=30, verify=verify)
        if not resp.ok:
            raise RuntimeError(
                f"Issue reaching {sg_url}: {resp.reason}"
            )

    except Exception as error:
        raise ValueError(f"Unreachable URL: {sg_url}") from error


def validate_projects_sync(
    sg_session,
    enabled_entities,
    log=None
):
    """ Validate overhall project configuration.
    """
    log = log or get_logger(__file__)
    errors = []
    reports = {}
    all_ay_projects = ayon_api.get_projects()

    for ay_project in all_ay_projects:

        project_name = ay_project["name"]
        report = []
        reports[project_name] = report

        if not ay_project["attrib"].get(constants.SHOTGRID_ID_ATTRIB):
            report.append("AY Project is not set up to sync with SG.")
            continue

        sg_project_id = int(ay_project["attrib"][constants.SHOTGRID_ID_ATTRIB])
        sg_project = sg_session.find_one(
            "Project",
            [["id", "is", sg_project_id]],
            fields=["code", "name", "sg_ayon_auto_sync"],
        )

        if not sg_project:
            report.append(
                "AY Project is supposed to sync with SG. "
                f"However associated project cannot be found in SG (id: {sg_project_id})"
            )
            continue

        error = check_project_disabled_entities(
            EntityHub(project_name),
            sg_project,
            enabled_entities,
            sg_session,
        )

        if error:
            errors.append(error)
            continue

        # Autosync
        if sg_project.get("sg_ayon_auto_sync") and ay_project["attrib"].get("shotgridPush"):
            report.append(
                "AY project is properly setup to sync with Flow automatically.",
            )

        elif sg_project.get("sg_ayon_auto_sync"):
            report.append(
                "AY project will received updates from Flow automatically, "
                "but it will not push anything back. Enable 'shotgunPush' attribute "
                "of the project anatomy to enable that.",
            )

        elif ay_project["attrib"].get("shotgridPush"):
            report.append(
                "AY Project will send updates to Flow automatically, "
                "but it will not pull anything back. Enable 'sg_ayon_auto_sync' field "
                "of the Flow project to enabled that."
            )

        else:
            report.append(
                "AY Project is not setup to push nor pull updates from/to Flow "
                "automatically. Sync must be triggered manually."
            )

        # Check statuses compatibility
        status_report = _validate_project_statuses_mapping(
            ay_project,
            sg_project,
            enabled_entities,
            sg_session,
            log,
        )

        if status_report:
            report.extend(status_report)

    if reports:
        for project_name, report in reports.items():
            message = f"AYON Project {project_name}: "
            message += "\n - ".join(report)
            log.debug(message)

    if errors:
        errors.insert(0, "Project setup validation failed:")
        raise ValueError("\n".join(errors))


def validate_custom_attribs_map(
    sg_session,
    custom_attribs_map,
    log=None
):
    """ Ensure the custom attribute mapping between AYON and Flow is OK.
    """
    log = log or get_logger(__file__)
    errors = []
    report = []
    sg_schemas = {}

    AY_SG_TYPE_MAPPING = {
        value["name"]: key
        for key, value in constants.AYON_SHOTGRID_ATTRIBUTES_MAP.items()
    }

    # SG has 2 different types for date while AYON got only 1
    AY_SG_TYPE_MAPPING["date"] = AY_SG_TYPE_MAPPING["date_time"]

    reversed_type_mapping = collections.defaultdict(list)
    for key, value in AY_SG_TYPE_MAPPING.items():
        reversed_type_mapping[value].append(key)

    all_mapped_sgs = [entry["sg"] for entry in custom_attribs_map]
    all_mapped_ays = [entry["ayon"] for entry in custom_attribs_map]

    duplicate_sgs = [
        item for item, count in collections.Counter(all_mapped_sgs).items()
        if item and count > 1
    ]
    duplicate_ays = [
        item for item, count in collections.Counter(all_mapped_ays).items()
        if item and count > 1
    ]

    if duplicate_ays:
        errors.append(
            f"Found duplicate settings for AYON attribute(s): {duplicate_ays}. "
            "Cannot sync 2 different Flow fields to the same AYON attribute.\n"
            "Adjust your custom attribute mapping."
        )

    if duplicate_sgs:
        errors.append(
            f"Found duplicate settings for SG field(s): {duplicate_sgs}. "
            "Cannot sync 2 different AYON attribute to the same Flow field.\n"
            "Adjust your custom attribute mapping."
        )

    attrs_data = ayon_api.get_attributes_schema().get("attributes", [])
    attrs_data_map = {attr["name"]: attr for attr in attrs_data}

    for entry in custom_attribs_map:

        if not entry["sg"]:
            report.append(
                f'AYON attribute {entry["ayon"]} will not be mapped to Flow '
                f'(no SG field set) for entities {entry["scope"]}.'
            )
            continue

        if not entry["scope"]:
            report.append(
                f'AYON attribute {entry["ayon"]} will not be mapped to Flow '
                "(empty scope)."
            )
            continue

        # Ensure that the mapped field exist for each scope
        # in both AYON and SG with specified type.
        for scope in entry["scope"]:

            if scope not in sg_schemas:
                sg_schemas[scope] = sg_session.schema_field_read(scope)

            fields_options = (f'{entry["sg"]}', f'sg_{entry["sg"]}')
            for field_attempt in fields_options:
                if field_attempt in list(sg_schemas[scope]):
                    field_schema = sg_schemas[scope][field_attempt]

                    if not field_schema["editable"]["value"]:
                        errors.append(
                            f"SG field {scope}.{field_attempt} "
                            "is set as non-editable."
                        )

                    conformed_field_type = AY_SG_TYPE_MAPPING.get(
                        field_schema["data_type"]["value"],
                        "unknown"
                    )

                    # Configuration is trying to sync an AYON attribute type we
                    # do not expect to be synced over Flow. Flag it to the user
                    # as consequences are pretty unpredictable.
                    if entry["type"] not in AY_SG_TYPE_MAPPING.values():
                        report.append(
                            f"Attempt to sync a non-standard AYON attribute {scope}."
                            f'{entry["ayon"]}[type={entry["type"]}] to {scope}.{field_attempt} '
                            f"[type={conformed_field_type}]."
                            "This may lead to issues and/or inconsistent results."
                        )

                    # The AYON attribute is fine. Its counterpart exists in Flow, but not in
                    # a data type we anticipated, this is likely something wrong with the Flow
                    # field configuration.
                    # E.g. syncing AYON attribute to a custom multi_entity Flow field.
                    elif conformed_field_type == "unknown":
                        expected_types = reversed_type_mapping[entry["type"]]
                        errors.append(
                            f'Cannot sync AYON {scope}.{entry["ayon"]} to Flow {scope}.{field_attempt}. '
                            f"Flow field is not of data type: {expected_types}.\n"
                            "Adjust either Flow field configuration or the AYON mapping settings."
                        )

                    # Both AYON attribute and Flow field data types are standard,
                    # but they do not match (e.g. syncing a number to a string).
                    elif conformed_field_type != entry["type"]:
                        errors.append(
                            f'Cannot sync AYON {scope}.{entry["ayon"]} to '
                            f"Flow field {scope}.{field_attempt} (invalid type). "
                            f'Expected Flow data type "{entry["type"]}" got "{conformed_field_type}".\n'
                            "Adjust either Flow field configuration or the AYON mapping settings."
                        )

                    # List/Enum attribute: check available values match between AYON and Flow
                    elif entry["type"] == "list":
                        field_props = field_schema.get("properties", {})
                        available_flow_values = field_props.get("valid_values", {}).get("value")

                        attr = attrs_data_map.get(entry["ayon"], {}).get("data", {})
                        available_ayon_values = [value["value"] for value in attr.get("enum", [])]

                        if set(available_ayon_values) != set(available_flow_values):
                            errors.append(
                                f"Cannot sync AYON {scope}.{entry['ayon']} to "
                                f"Flow field {scope}.{field_attempt} (enum values do not match).\n"
                                f"Available AYON values: {available_ayon_values}\n"
                                f"Available Flow values: {available_flow_values}"
                            )

                    break

            else:
                report.append(
                    f'{scope}.{entry["sg"]}: field does not exists in Flow.'
                )

    if report:
        message = "Custom AYON attributes mapping to Flow fields:\n - "
        message += "\n - ".join(report)
        log.debug(message)

    if errors:
        errors.insert(0, "Settings validation failed:")
        raise ValueError("\n - ".join(errors))
