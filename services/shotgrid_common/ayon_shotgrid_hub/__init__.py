""" Influenced by the `ayon_api.EntityHub` the `AyonShotgridHub` is a class
that provided a valid Project name and code, will perform all the necessary
checks and provide methods to keep an AYON and Shotgrid project in sync.
"""
import os
import collections
import re
import tempfile

from shotgun_api3.lib import mockgun
from shotgun_api3 import  Fault

from constants import (
    AYON_SHOTGRID_ENTITY_TYPE_MAP,
    CUST_FIELD_CODE_AUTO_SYNC,
    CUST_FIELD_CODE_CODE,
    CUST_FIELD_CODE_ID,
    CUST_FIELD_CODE_URL,
    SHOTGRID_ID_ATTRIB,
    SHOTGRID_TYPE_ATTRIB
)

from .match_shotgrid_hierarchy_in_ayon import match_shotgrid_hierarchy_in_ayon
from .match_ayon_hierarchy_in_shotgrid import match_ayon_hierarchy_in_shotgrid

from .update_from_shotgrid import (
    create_ay_entity_from_sg_event,
    update_ayon_entity_from_sg_event,
    remove_ayon_entity_from_sg_event,
    sync_ay_entity_list_from_sg_event,
)
from .update_from_ayon import (
    create_sg_entity_from_ayon_event,
    update_sg_entity_from_ayon_event,
    remove_sg_entity_from_ayon_event,
    sync_sg_playlist_from_ayon_event
)

from utils import (
    MENTION_LINK_REGEX,
    create_ay_fields_in_sg_project,
    get_comment_file_name,
    get_comment_sync_state,
    create_ay_fields_in_sg_entities,
    create_sg_entities_in_ay,
    get_sg_project_by_name,
    get_sg_user_id,
    upload_ay_reviewable_to_sg,
    update_movie_paths,
)

import ayon_api
from ayon_api.entity_hub import EntityHub

import validate
from utils import get_logger
from service_base import BUILTIN_ATTRIBS_MAP


PROJECT_NAME_REGEX = re.compile("^[a-zA-Z0-9_]+$")


class AyonShotgridHub:
    """A Hub to manage a Project in both AYON and Shotgrid

    Provided a correct project name and code, we attempt to initialize both APIs
    and ensures that both platforms have the required elements to synchronize a
    project across them.

    The Shotgrid credentials must have enough permissions to add fields to
    entities and create entities/projects.

    Args:
        sg_connection (shotgun_api3.Shotgun): The Shotgrid connection.
        project_name (str):The project name, cannot contain spaces.
        project_code (str): The project code (3 letter code).
        sg_project_code_field (str): The field in the Shotgrid Project entity
            that represents the project code.
        custom_attribs_map (dict): A dictionary mapping AYON attributes to
            Shotgrid fields, without the `sg_` prefix.
        custom_attribs_types (dict): A dictionary mapping AYON attribute types
            to Shotgrid field types.
    """

    log = get_logger(__file__)

    def __init__(self,
        sg_connection,
        project_name,
        project_code,
        sg_project_code_field=None,
        custom_attribs_map=None,
        custom_attribs_types=None,
        sg_enabled_entities=None,
    ):
        try:
            self.settings = ayon_api.get_service_addon_settings(project_name)

        except ayon_api.exceptions.HTTPRequestError:
            self.log.warning(f"Project {project_name} does not exist in AYON.")
            self.settings = ayon_api.get_service_addon_settings()

        except ValueError:
            # automated tests (service not initialized)
            if isinstance(sg_connection, mockgun.Shotgun):
                self.settings = {}
            else:
                raise

        self._sg = sg_connection

        self._ay_project = None
        self._sg_project = None

        if sg_project_code_field:
            self.sg_project_code_field = sg_project_code_field
        else:
            self.sg_project_code_field = "code"

        # add custom attributes from settings, per hub: a shared dict would
        # mix the mappings of different projects
        self.custom_attribs_map = {
            **BUILTIN_ATTRIBS_MAP,
            **(custom_attribs_map or {}),
        }

        self.custom_attribs_types = custom_attribs_types

        if sg_enabled_entities:
            self.sg_enabled_entities = sg_enabled_entities
        else:
            self.sg_enabled_entities = list(AYON_SHOTGRID_ENTITY_TYPE_MAP)

        self.project_name = project_name
        self.project_code = project_code

    def create_sg_attributes(self):
        """Create all AYON needed attributes in Shotgrid."""
        create_ay_fields_in_sg_project(
            self._sg, self.custom_attribs_map, self.custom_attribs_types
        )
        create_ay_fields_in_sg_entities(
            self._sg,
            self.sg_enabled_entities,
            self.custom_attribs_map,
            self.custom_attribs_types
        )

    @property
    def sg_project(self):
        return self._sg_project

    @property
    def entity_hub(self):
        return self._ay_project

    @property
    def project_name(self):
        return self._project_name

    @project_name.setter
    def project_name(self, project_name):
        """Set the project name

        We make sure the name follows the conventions imposed by ayon-backend,
        and if it passes we attempt to find the project in both platfomrs.
        """
        if not PROJECT_NAME_REGEX.match(project_name):
            raise ValueError(f"Invalid Project Name: {project_name}")

        self._project_name = project_name

        # Only a missing project means "does not exist". Other errors (server
        # unreachable, timeouts) are raised, so the event is retried instead
        # of being reported as processed.
        try:
            self._ay_project = EntityHub(project_name)
            self._ay_project.project_entity
        except ValueError:
            # EntityHub reports an unreachable server as "not found" too
            if ayon_api.get(f"projects/{project_name}").status_code != 404:
                raise
            self.log.warning(f"Project {project_name} does not exist in AYON.")
            self._ay_project = None

        custom_fields = [
            self.sg_project_code_field,
            CUST_FIELD_CODE_AUTO_SYNC,
        ]
        for attrib in self.custom_attribs_map.values():
            custom_fields.extend([f"sg_{attrib}", attrib])

        try:
            self._sg_project = get_sg_project_by_name(
                self._sg,
                self.project_name,
                custom_fields=custom_fields
            )
        except ValueError:
            self.log.warning(f"Project {project_name} does not exist in Shotgrid. ")
            self._sg_project = None

    def reset_entity_hub(self):
        """Drop AYON entities loaded so far, they are fetched again on use.

        A hub kept between events would otherwise work with entities as they
        were when first loaded.
        """
        if self._ay_project is not None:
            self._ay_project = EntityHub(self.project_name)

    def create_project(self):
        """Create project in AYON and Shotgrid.
        """
        if self._ay_project is None:
            anatomy_preset_name = self.settings.get("anatomy_preset", None)

            # making sure build in preset is not used
            if anatomy_preset_name == "_":
                anatomy_preset_name = None

            self.log.info(
                f"Creating AYON project {self.project_name}\n"
                f"- project code: {self.project_code}\n"
                f"- anatomy preset: {anatomy_preset_name}\n"
            )
            ayon_api.create_project(
                self.project_name,
                self.project_code,
                preset_name=anatomy_preset_name
            )
            self._ay_project = EntityHub(self.project_name)
            self._ay_project.query_entities_from_server()

        self._ay_project.commit_changes()

        self.create_sg_attributes()
        if self._sg_project is None:
            self.log.info(f"Creating Shotgrid project {self.project_name} ({self.project_code}).")
            self._sg_project = self._sg.create(
                "Project",
                {
                    "name": self.project_name,
                    self.sg_project_code_field: self.project_code,
                    CUST_FIELD_CODE_ID: self.project_name,
                    CUST_FIELD_CODE_CODE: self.project_code,
                    CUST_FIELD_CODE_URL: ayon_api.get_base_url(),
                }
            )
            self._ay_project.project_entity.attribs.set(
                SHOTGRID_ID_ATTRIB,
                self._sg_project["id"]
            )

            self._ay_project.project_entity.attribs.set(
                SHOTGRID_TYPE_ATTRIB,
                "Project"
            )
            self._ay_project.commit_changes()

        self.log.info(f"Project {self.project_name} ({self.project_code}) available in SG and AYON.")

    def synchronize_projects(self, source="ayon"):
        """ Ensure a Project matches in the other platform.

        Args:
            source (str): Either "ayon" or "shotgrid", dictates which one is the
                "source of truth".
        """
        if not self._ay_project or not self._sg_project:
            raise ValueError("""The project is missing in one of the two platforms:
                AYON: {0}
                Shotgrid: {1}""".format(self._ay_project, self._sg_project)
            )

        match source:
            case "ayon":

                error = validate.check_project_disabled_entities(
                    self._ay_project,
                    self._sg_project,
                    self.sg_enabled_entities,
                    self._sg,
                )
                if error:
                    raise ValueError(error)

                match_ayon_hierarchy_in_shotgrid(
                    self._ay_project,
                    self._sg_project,
                    self._sg,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings,
                )

            case "shotgrid":
                create_sg_entities_in_ay(
                    self._ay_project.project_entity,
                    self._sg,
                    self._sg_project,
                    self.sg_enabled_entities,
                )
                self._ay_project.commit_changes()

                match_shotgrid_hierarchy_in_ayon(
                    self._ay_project,
                    self._sg_project,
                    self._sg,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings
                )

            case _:
                raise ValueError(
                    "The `source` argument can only be `ayon` or `shotgrid`."
                )

    def react_to_shotgrid_event(self, sg_event_meta):
        """React to events incoming from Shotgrid

        Whenever there's a `shotgrid.event` spawned by the `leecher` of a change
        in Shotgrid, we pass said event.

        The current scope of what changes and what attributes we care is limited,
        this is to be expanded.

        Args:
            sg_event_meta (dict): The `meta` key of a ShotGrid Event, describing
                what the change encompasses, i.e. a new shot, new asset, etc.
        """
        if not self._ay_project:
            self.log.info(
                f"Ignoring event, AYON project {self.project_name} not found.")
            return

        # revival of Asset with tasks will send first retirement_date changes
        # on tasks, then retirement_date change on Asset AND only then revival
        # of Asset
        if (
            sg_event_meta["type"] == "attribute_change"
            and sg_event_meta["attribute_name"] == "retirement_date"
            and sg_event_meta["new_value"] is None  # eg revival
        ):
            if sg_event_meta["entity_type"].lower() == "asset":
                # do not do updates on not yet existing asset
                return

            self.log.info("Changed 'retirement_date' event to "
                          f"'entity_revival' for Task | "
                          f"{sg_event_meta['entity_id']}.")
            sg_event_meta["type"] = "entity_revival"

        match sg_event_meta["type"]:
            case "new_entity" | "entity_revival":
                self.log.info(
                    f"Creating entity from SG event: {sg_event_meta['type']}"
                    f"| {sg_event_meta['entity_type']} "
                    f"| {sg_event_meta['entity_id']}"
                )
                if sg_event_meta["entity_type"] == "Playlist":
                    sync_ay_entity_list_from_sg_event(
                        sg_event_meta,
                        self._sg_project,
                        self._sg,
                    )
                else:
                    create_ay_entity_from_sg_event(
                        sg_event_meta,
                        self._sg_project,
                        self._sg,
                        self._ay_project,
                        self.sg_enabled_entities,
                        self.sg_project_code_field,
                        self.custom_attribs_map,
                        self.settings
                    )

            case "attribute_change":
                self.log.info(
                    f"Updating entity from SG event: {sg_event_meta['type']} "
                    f"| {sg_event_meta['entity_type']} "
                    f"| {sg_event_meta['entity_id']}"
                )
                if sg_event_meta["entity_type"] == "Playlist":
                    sync_ay_entity_list_from_sg_event(
                        sg_event_meta,
                        self._sg_project,
                        self._sg,
                    )
                else:
                    update_ayon_entity_from_sg_event(
                        sg_event_meta,
                        self._sg_project,
                        self._sg,
                        self._ay_project,
                        self.sg_enabled_entities,
                        self.sg_project_code_field,
                        self.settings,
                        self.custom_attribs_map,
                    )

            case "entity_retirement":
                self.log.info(
                    f"Removing entity from SG event: {sg_event_meta['type']}"
                    f"| {sg_event_meta['entity_type']} "
                    f"| {sg_event_meta['entity_id']}"
                )
                if sg_event_meta["entity_type"] == "Playlist":
                    sync_ay_entity_list_from_sg_event(
                        sg_event_meta,
                        self._sg_project,
                        self._sg,
                    )
                else:
                    remove_ayon_entity_from_sg_event(
                        sg_event_meta,
                        self._sg,
                        self._ay_project,
                        self.sg_project_code_field,
                        self.settings,
                    )

            case _:
                raise ValueError(
                    f"Unable to process event {sg_event_meta['type']}.")

    def react_to_ayon_event(self, ayon_event):
        """React to events incoming from AYON

        Whenever there's a `entity.<entity-type>.<action>` in AYON, where we create,
        update or delete an entity, we attempt to replicate the action in Shotgrid.

        The current scope of what changes and what attributes we care is limited,
        this is to be expanded.

        Args:
            ayon_event (dict): A dictionary describing what
                the change encompases, i.e. a new shot, new asset, etc.
        """
        if not self._sg_project:
            self.log.info(
                "Ignoring event, Shotgrid project does not exist."
            )
            return

        match ayon_event["topic"]:
            case (
                "entity.task.created" |
                "entity.folder.created" |
                "entity.version.created"
            ):
                create_sg_entity_from_ayon_event(
                    ayon_event,
                    self._sg,
                    self._ay_project,
                    self._sg_project,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings
                )

            case "entity.task.deleted" | "entity.folder.deleted":
                remove_sg_entity_from_ayon_event(
                    ayon_event,
                    self._sg,
                )

            case (
                "entity.task.renamed"
                | "entity.folder.renamed"
                | "entity.folder.label_changed"
                | "entity.task.label_changed"
            ):
                update_sg_entity_from_ayon_event(
                    ayon_event,
                    self._sg,
                    self._ay_project,
                    self._sg_project,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings
                )
            case "entity.task.attrib_changed" | "entity.folder.attrib_changed":
                new_attribs = ayon_event["payload"]["newValue"]
                if "attribs" in new_attribs:
                    new_attribs = new_attribs["attribs"]

                # One event can change several attributes, keep the mapped
                mapped_attribs = {
                    key: value
                    for key, value in new_attribs.items()
                    if key in self.custom_attribs_map
                }
                if not mapped_attribs:
                    self.log.warning(
                        f"Updating attributes {list(new_attribs)} from AYON "
                        f"to SG not supported: {self.custom_attribs_map}."
                    )
                    return

                ayon_event = {
                    **ayon_event,
                    "payload": {
                        **ayon_event["payload"],
                        "newValue": mapped_attribs,
                    },
                }
                update_sg_entity_from_ayon_event(
                    ayon_event,
                    self._sg,
                    self._ay_project,
                    self._sg_project,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings,
                )
            case (
                "entity.task.status_changed"
                | "entity.folder.status_changed"
                | "entity.task.tags_changed"
                | "entity.folder.tags_changed"
                | "entity.task.assignees_changed"
                | "entity.version.status_changed"
            ):
                # TODO: for some reason the payload here is not a dict but we know
                # we always want to update the entity
                update_sg_entity_from_ayon_event(
                    ayon_event,
                    self._sg,
                    self._ay_project,
                    self._sg_project,
                    self.sg_enabled_entities,
                    self.sg_project_code_field,
                    self.custom_attribs_map,
                    self.settings,
                )
            case ("reviewable.created"):
                ay_version_id = ayon_event["summary"]["versionId"]
                upload_ay_reviewable_to_sg(
                    self._sg,
                    self._ay_project,  # EntityHub
                    ay_version_id
                )
            case ("flow.version.mediapath"):
                payload = ayon_event["payload"]
                # Backwards compatibility for older events without 'payload' filled.
                # TODO remove in 0.7.0
                if not payload:
                    payload = ayon_event["summary"]
                update_movie_paths(
                    self._sg,
                    self._ay_project,  # EntityHub
                    payload
                )
            case (
                "entity_list.created" |
                "entity_list.changed" |
                "entity_list.deleted"
            ):
                sync_sg_playlist_from_ayon_event(
                    ayon_event,
                    self._sg,
                    self._ay_project,
                    self._sg_project,
                )
            case _:
                raise ValueError(
                    f"Unable to process event {ayon_event['topic']} (unsupported event)."
                )

    def sync_comments(self, activities_after_date):
        """Push AYON comments changed since a date to Shotgrid Notes.

        Every comment is tried. A comment linked to a Note is pushed again
        only when its text or files changed in AYON since the last sync, in
        either direction (see `get_comment_sync_state`).

        Returns:
            int: Number of comments that changed Shotgrid.

        Raises:
            RuntimeError: When some comments failed, after trying all of
                them, so the run is retried instead of moving past them.
        """
        project_activities = list(ayon_api.get_activities(
            self.project_name,
            activity_types={"comment"},
            changed_after=activities_after_date.isoformat(),
        ))
        if not project_activities:
            return 0

        entity_dicts_by_id = self._get_entity_dicts_for_activities(
            project_activities)

        sg_user_id_by_user_name = {}
        synced_comments = 0
        failed_comments = 0
        for activity in project_activities:
            try:
                if self._sync_comment(
                    activity,
                    entity_dicts_by_id,
                    sg_user_id_by_user_name,
                ):
                    synced_comments += 1
            except Exception:
                failed_comments += 1
                self.log.warning(
                    f"Unable to sync comment {activity['activityId']} "
                    "to Shotgrid.",
                    exc_info=True,
                )

        if failed_comments:
            raise RuntimeError(
                f"{failed_comments} of {len(project_activities)} comments "
                f"of {self.project_name} failed to sync to Shotgrid."
            )
        return synced_comments

    def _sync_comment(
        self,
        activity,
        entity_dicts_by_id,
        sg_user_id_by_user_name,
    ):
        """Create or update the Shotgrid Note of one AYON comment.

        Returns:
            bool: Whether Shotgrid was changed.
        """
        activity_id = activity["activityId"]
        activity_data = activity["activityData"]

        # Comments made from Shotgrid Replies are not pushed back.
        if activity_data.get("sg_note_type") == "Reply":
            return False

        orig_sg_id = activity_data.get("sg_note_id")
        if not orig_sg_id:
            entity_dict = entity_dicts_by_id.get(activity["entityId"])
            if not entity_dict:
                self.log.debug(
                    f"Skipping comment {activity_id}, its "
                    f"{activity['entityType']} is not synced to Shotgrid."
                )
                return False

            ayon_username = activity["author"]["name"]
            sg_user_id = self._get_cached_sg_user_id(
                sg_user_id_by_user_name, ayon_username)
            if sg_user_id < 0:
                self.log.debug(
                    f"Author {ayon_username} is not synchronized "
                    "to SG, comment will be left unassigned."
                )
                sg_user_id = None

            return self._create_sg_note(
                self.project_name,
                entity_dict,
                activity,
                sg_user_id_by_user_name,
                author_sg_id=sg_user_id,
            )

        try:
            sg_note_id = int(orig_sg_id)
        except (TypeError, ValueError):
            self.log.debug(
                f"Skipping comment {activity_id}, invalid Note id "
                f"{orig_sg_id!r}."
            )
            return False

        sg_note = None
        if self._sg_project:
            sg_note = self._sg.find_one(
                "Note",
                [
                    ["project", "is", {
                        "type": "Project", "id": self._sg_project["id"]
                    }],
                    ["id", "is", sg_note_id],
                ],
                ["id", "content", CUST_FIELD_CODE_ID, "attachments"],
            )

        # Only write to a Note that names this comment as its own. Older
        # versions stored Reply ids as Note ids, an id alone can point to
        # an unrelated Note.
        if not sg_note or sg_note.get(CUST_FIELD_CODE_ID) != activity_id:
            self.log.debug(
                f"Skipping comment {activity_id}, Note {orig_sg_id} is "
                f"not its Note in Shotgrid project {self.project_name}."
            )
            return False

        synced_state = activity_data.get("sg_synced")
        if synced_state is None:
            # Linked before the sync state was recorded, take the current
            # comment as the synced one instead of guessing what changed.
            self._set_comment_synced_state(
                activity_id,
                activity_data,
                get_comment_sync_state(activity["body"], activity_data),
            )
            return False

        current_file_ids = {
            comment_file["id"]
            for comment_file in activity_data.get("files") or []
        }
        if (
            synced_state["body"] == activity["body"]
            and set(synced_state["files"]) == current_file_ids
        ):
            return False

        return self._update_sg_note(
            activity,
            sg_note,
            synced_state,
            current_file_ids,
            sg_user_id_by_user_name,
        )

    def _update_sg_note(
        self,
        activity,
        sg_note,
        synced_state,
        current_file_ids,
        sg_user_id_by_user_name,
    ):
        """Push the changes of a comment since its last sync to its Note.

        The sync state is recorded with what got through, also when a step
        fails, so the next run continues from there.

        Returns:
            bool: Whether Shotgrid was changed.
        """
        synced_body = synced_state["body"]
        # AYON file id -> Shotgrid Attachment id (None when not known)
        synced_files = dict(synced_state["files"])
        changed = False
        try:
            if activity["body"] != synced_body:
                _, content = self._get_addressings_to(
                    activity["body"], sg_user_id_by_user_name)
                if sg_note["content"] != content:
                    self._sg.update(
                        "Note", sg_note["id"], {"content": content})
                    changed = True
                synced_body = activity["body"]

            # Remove the Attachments of files removed from the comment in
            # AYON since the last sync, by their id: never an Attachment
            # that only shares the file name.
            note_attachment_ids = {
                sg_atchmt["id"]
                for sg_atchmt in sg_note.get("attachments") or []
            }
            for file_id in set(synced_files) - current_file_ids:
                sg_attachment_id = synced_files[file_id]
                if sg_attachment_id in note_attachment_ids:
                    self._sg.delete("Attachment", sg_attachment_id)
                    changed = True
                    self.log.info(
                        f"Deleted attachment {sg_attachment_id} from SG.")
                synced_files.pop(file_id)

            added_files = [
                comment_file
                for comment_file in activity["activityData"].get("files") or []
                if comment_file["id"] not in synced_files
            ]
            if added_files:
                changed = True
                self._upload_comment_files(
                    sg_note["id"],
                    added_files,
                    synced_files,
                    activity["activityData"].get("annotations"),
                )
        finally:
            new_state = {"body": synced_body, "files": synced_files}
            if new_state != synced_state:
                self._set_comment_synced_state(
                    activity["activityId"], activity["activityData"], new_state)
        return changed

    def _upload_comment_files(
        self, sg_note_id, comment_files, uploaded, annotations
    ):
        """Upload comment files to a Note.

        Args:
            sg_note_id (int): The Note id.
            comment_files (list[dict]): Files of the AYON comment.
            uploaded (dict[str, int]): Gets the AYON file id and Shotgrid
                Attachment id of each uploaded file, also when a later
                upload fails.
            annotations (Optional[list[dict]]): Annotations of the comment.
        """
        # Transparent annotations are not synced to SG, they are recorded
        # without an Attachment id so they are not uploaded later.
        transparent_ids = {
            annotation.get("transparent")
            for annotation in annotations or []
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            for comment_file in comment_files:
                if comment_file["id"] in transparent_ids:
                    uploaded[comment_file["id"]] = None
                    continue
                filename = get_comment_file_name(comment_file)
                # own folder per file, two files can share a name
                file_dir = os.path.join(tmp_dir, comment_file["id"])
                os.makedirs(file_dir)
                tmp_file = os.path.join(file_dir, filename)
                ayon_api.download_project_file(
                    self.project_name, comment_file["id"], tmp_file)
                uploaded[comment_file["id"]] = self._sg.upload(
                    "Note", sg_note_id, tmp_file)
                self.log.info(f"Uploaded AYON attachment {filename} to SG.")

    def _set_comment_synced_state(
        self, activity_id, activity_data, state, **data
    ):
        """Record the synced state of a comment.

        Only the keys owned by the sync are sent, AYON merges them into the
        comment data (sending all of it could undo a concurrent change).
        """
        data["sg_synced"] = state
        activity_data.update(data)
        ayon_api.update_activity(
            self.project_name,
            activity_id,
            data=data,
        )

    def _get_entity_dicts_for_activities(self, project_activities):
        """Build a dictionary mapping entity IDs to corresponding entity data.

        Args:
            project_activities (list): A list of project activities containing
                information about entity IDs and types.

        Returns:
            dict: A dictionary where the keys are entity IDs and the values are
            the corresponding entity data (e.g., folder, task, version).
        """
        entity_ids_by_entity_type = collections.defaultdict(set)
        for activity in project_activities:
            entity_id = activity["entityId"]
            entity_type = activity["entityType"]
            entity_ids_by_entity_type[entity_type].add(entity_id)

        entity_dicts_by_id = {}
        for entity_type, entity_ids in entity_ids_by_entity_type.items():
            entities = []
            if entity_type == "folder":
                entities = ayon_api.get_folders(
                    self.project_name, folder_ids=entity_ids
                )
            elif entity_type == "task":
                entities = ayon_api.get_tasks(
                    self.project_name, task_ids=entity_ids
                )
            elif entity_type == "version":
                entities = ayon_api.get_versions(
                    self.project_name, version_ids=entity_ids
                )
            entity_dicts_by_id.update({
                entity["id"]: entity
                for entity in entities
            })
        return entity_dicts_by_id

    def _create_sg_note(
        self,
        project_name,
        entity_dict,
        activity,
        sg_user_id_by_user_name,
        author_sg_id=None,
    ):
        """Create a new note in ShotGrid (SG) and update the activity data.

        This method creates a new note in SG, setting its content, linked
        entities, and author information. After the note is created, it updates
        the corresponding activity data in AYON with the newly created note ID.

        Args:
            project_name (str): The name of the project in SG.
            entity_dict (dict): A dictionary containing information about the
                entity (folder, task, version) to which the note is linked.
            activity (dict): Activity data containing details about the comment,
                including the author, content, and activity ID.
            sg_user_id_by_user_name (dict): A mapping of AYON usernames to
                their corresponding SG user IDs.
            author_sg_id (int): (Optional) The SG user ID of the author of the comment.

        Returns:
            bool: Whether the Note was created.
        """
        if not self._sg_project:
            self.log.warning(
                f"Project {self.project_name} doesn't exist in Shotgrid")
            return False

        sg_project_filter = [
            "project", "is", {"type": "Project", "id": self._sg_project["id"]}
        ]
        # A Note created by a run that failed before linking it, reuse it
        existing_note = self._sg.find_one(
            "Note",
            [sg_project_filter, [CUST_FIELD_CODE_ID, "is", activity["activityId"]]],
            ["id"],
        )
        if existing_note:
            # Its text may be older than the comment: record no text as
            # synced, the next run compares it with the comment.
            self._link_sg_note(activity, existing_note["id"], synced_body=None)
            return True

        note_links = self._get_note_links(entity_dict)

        addressings_to, content = self._get_addressings_to(
            activity["body"], sg_user_id_by_user_name)

        data = {
            "project": {"type": "Project", "id": self._sg_project["id"]},
            "note_links": note_links,
            "subject": content[:50],
            "content": content,
            "addressings_to": addressings_to,
            CUST_FIELD_CODE_ID: activity["activityId"],
        }

        if author_sg_id:
            data["user"] = {"type": "HumanUser", "id": author_sg_id}

        # Create the note
        try:
            result = self._sg.create("Note", data)
        except Fault as e:
            if "[Note.addressings_to]: Value is not legal" in str(e):
                self.log.error(
                    f"Failed to create SG Note for AYON activity "
                    f"{activity['activityId']}: Comment contains link to retired user"
                    f"in SG in '{addressings_to}"
                )
                return False
            raise

        self._link_sg_note(activity, result["id"])
        return True

    def _link_sg_note(self, activity, sg_note_id, synced_body=...):
        """Link a comment to its new Note and upload the comment files.

        The link is recorded first and files once uploaded: a failed upload
        is retried on the next run instead of creating another Note.

        Args:
            synced_body (Optional[str]): Comment text the Note holds,
                the current comment text by default.
        """
        activity_id = activity["activityId"]
        activity_data = activity["activityData"]
        if synced_body is ...:
            synced_body = activity["body"]
        state = {"body": synced_body, "files": {}}
        self._set_comment_synced_state(
            activity_id, activity_data, state, sg_note_id=sg_note_id)

        comment_files = activity_data.get("files") or []
        if not comment_files:
            return

        uploaded = {}
        try:
            self._upload_comment_files(
                sg_note_id,
                comment_files,
                uploaded,
                activity_data.get("annotations"),
            )
        finally:
            if uploaded:
                self._set_comment_synced_state(
                    activity_id,
                    activity_data,
                    {"body": synced_body, "files": uploaded},
                )

    def _get_addressings_to(self, content, sg_user_id_by_user_name):
        """ Extract and generate the list of ShotGrid (SG) `addressings_to`

        This method finds users mentioned as `[Label](user:<username>)` in
        the given content and retrieves their corresponding SG user IDs.

        Args:
            content (str): The note content to search for tagged usernames.
            sg_user_id_by_user_name (dict): A mapping of AYON usernames to
                their corresponding SG user IDs.

        Returns:
            (tuple(list, str)): A list of dictionaries containing SG user IDs
            in the format [{"type": "HumanUser", "id": sg_user_id}, ...]. AND
            cleaned up content, each mention link replaced by its label
            (the link would open a mail client in SG).
        """
        addressings_to = []
        user_names = dict.fromkeys(
            match.group(2) for match in MENTION_LINK_REGEX.finditer(content)
        )
        for user_name in user_names:
            sg_user_id = self._get_cached_sg_user_id(
                sg_user_id_by_user_name, user_name)

            # -1 means the AYON user is not synced to SG
            if not sg_user_id or sg_user_id < 0:
                continue

            addressings_to.append(
                {"type": "HumanUser", "id": sg_user_id}
            )

        content = MENTION_LINK_REGEX.sub(lambda match: match.group(1), content)
        return addressings_to, content

    def _get_cached_sg_user_id(self, sg_user_id_by_user_name, user_name):
        """Retrieve the cached ShotGrid (SG) user ID for the given username.

        Args:
            sg_user_id_by_user_name (dict): A dict {ayon_user_name: sg_user_id}
            user_name (str): The username for which the SG user ID is
                being retrieved.

        Returns:
            int: real sg_user_id or -1 if `user_name` is not synchronized
        """
        sg_user_id = sg_user_id_by_user_name.get(user_name)
        if sg_user_id is None:
            sg_user_id = get_sg_user_id(user_name)
        sg_user_id_by_user_name[user_name] = sg_user_id
        return sg_user_id

    def _get_note_links(self, entity_dict):
        """Generate the note links for a given entity dictionary.

        Note links are associated with the corresponding ShotGrid (SG) entities
        (Shot, Sequence, Asset) if available.

        Args:
            entity_dict (dict): A dictionary representing the AYON entity

        Returns:
            list: A list of note link dictionaries with SG type and its id
        """
        note_links = []
        sg_id = entity_dict["attrib"].get("shotgridId")
        sg_type = entity_dict["attrib"].get("shotgridType")

        sg_entity = None
        if sg_id and sg_type:
            sg_entity = self._sg.find_one(
                sg_type, [["id", "is", int(sg_id)]])
        if sg_entity:
            note_links = [{"type": sg_type, "id": sg_entity["id"]}]
        return note_links
