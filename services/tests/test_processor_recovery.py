"""Processor queue recovery, without AYON or ShotGrid connections."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


class StopProcessing(BaseException):
    """Stop the service's infinite loop without its error handler retrying."""


class ProcessorRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        dependencies = {
            "ayon_api": self.api,
            "shotgun_api3": Mock(),
            "validate": Mock(),
            "utils": Mock(),
        }
        path = (Path(__file__).parents[1]
                / "processor" / "processor" / "processor.py")
        spec = importlib.util.spec_from_file_location("processor_under_test", path)
        self.module = importlib.util.module_from_spec(spec)
        common_path = path.parents[2] / "shotgrid_common" / "service_base.py"
        common_spec = importlib.util.spec_from_file_location(
            "service_base", common_path
        )
        common = importlib.util.module_from_spec(common_spec)
        dependencies["service_base"] = common
        with patch.dict("sys.modules", dependencies):
            common_spec.loader.exec_module(common)
            spec.loader.exec_module(self.module)
        self.processor = self.module.ShotgridProcessor.__new__(
            self.module.ShotgridProcessor
        )
        self.handler = Mock(__name__="sync_projects")
        self.processor.handlers_map = {"sync-from-shotgrid": [self.handler]}
        self.processor.sg_polling_frequency = 10
        self.api.get_event.return_value = {
            "id": "source",
            "payload": {"action": "sync-from-shotgrid"},
            "summary": {},
        }

    def run_events(self, *events):
        self.api.enroll_event_job.side_effect = [*events, StopProcessing()]
        with patch.object(self.module.time, "sleep"), self.assertRaises(StopProcessing):
            self.processor.start_processing()

    def test_interrupted_job_is_failed_without_running_handler(self):
        self.run_events({
            "id": "interrupted", "dependsOn": "source", "status": "in_progress"
        })

        self.handler.process_event.assert_not_called()
        self.api.get_event.assert_not_called()
        self.api.update_event.assert_called_once_with(
            "interrupted",
            status="failed",
            description="Processor interrupted while processing this event.",
        )

    def test_pending_retry_and_next_event_are_processed(self):
        self.run_events(
            {"id": "interrupted", "dependsOn": "source", "status": "in_progress"},
            {"id": "interrupted", "dependsOn": "source", "status": "pending"},
            {"id": "next", "dependsOn": "next-source", "status": "pending"},
        )

        self.assertEqual(self.handler.process_event.call_count, 2)
        self.assertEqual(
            [(call.args[0], call.kwargs["status"])
             for call in self.api.update_event.call_args_list],
            [("interrupted", "failed"), ("interrupted", "in_progress"),
             ("interrupted", "finished"), ("next", "in_progress"),
             ("next", "finished")],
        )

    def test_handler_exception_still_fails_pending_job(self):
        self.handler.process_event.side_effect = RuntimeError("sync failed")
        self.run_events({
            "id": "pending", "dependsOn": "source", "status": "pending"
        })

        self.assertEqual(
            [call.kwargs["status"]
             for call in self.api.update_event.call_args_list],
            ["in_progress", "failed"],
        )


if __name__ == "__main__":
    unittest.main()
