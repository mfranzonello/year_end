"""Unit tests for cloud provider-to-provider media migration."""

from unittest import TestCase
from unittest.mock import Mock, patch

from pandas import DataFrame

from repositories.cloud_migrate import (
    migrate_google_drive_cloud, transfer_google_file_to_onedrive,
)


def candidate_plan() -> DataFrame:
    """Return one transferable file with migration-plan metadata."""
    plan = DataFrame([{
        "folder_id": "database-id",
        "folder_name": "Participant",
        "project_year": 2026,
        "media_type": "smartphone",
        "source_file_id": "source-file",
        "source_created_timestamp": "2026-01-01 00:00:00",
        "file_id": "database-file",
        "destination_folder_id": "destination-folder",
        "file_name": "clip.mp4",
        "file_size": 5,
        "status": "candidate",
    }])
    plan.attrs["folder_count"] = 1
    plan.attrs["mapped_folder_count"] = 1
    return plan


class GoogleDriveCloudMigrationTests(TestCase):
    @patch("repositories.cloud_migrate.discover_google_drive_migration")
    def test_absent_empty_folder_stays_quiet_but_new_contributions_warn(self, discover):
        for status, should_warn in (
            ("empty_source_without_destination", False),
            ("missing_destination_location", True),
        ):
            with self.subTest(status=status):
                plan = candidate_plan()
                plan.loc[0, "status"] = status
                discover.return_value = plan
                ui = Mock()

                migrate_google_drive_cloud(Mock(), "smartphone", 2026, ui, dry_run=True)

                warned = any("Migration warning:" in call.args[0] for call in ui.add_update.call_args_list)
                self.assertEqual(warned, should_warn)

    @patch("repositories.cloud_migrate.update_file_locations")
    @patch("repositories.cloud_migrate.transfer_google_file_to_onedrive")
    @patch("repositories.cloud_migrate.discover_google_drive_migration")
    def test_apply_warns_for_unavailable_folder_and_copies_healthy_candidate(
        self, discover, transfer, update_locations
    ):
        plan = candidate_plan()
        plan.loc[1] = {
            "folder_id": "unavailable-folder", "folder_name": "Unavailable",
            "project_year": 2026, "media_type": "smartphone",
            "status": "unavailable_destination_location",
        }
        discover.return_value = plan
        transfer.return_value = {"id": "copied-file", "createdDateTime": "2026-01-02T00:00:00Z"}
        ui = Mock()

        result = migrate_google_drive_cloud(Mock(), "smartphone", 2026, ui, dry_run=False)

        self.assertEqual(result["status"].tolist(), ["copied", "unavailable_destination_location"])
        transfer.assert_called_once_with("source-file", "clip.mp4", 5, "destination-folder")
        self.assertEqual(len(update_locations.call_args.args[1]), 2)
        self.assertTrue(any("Migration warning: skipped 1" in call.args[0] for call in ui.add_update.call_args_list))

    @patch("repositories.cloud_migrate.update_file_locations")
    @patch("repositories.cloud_migrate.discover_google_drive_migration")
    def test_missing_database_identity_does_not_write_nan(self, discover, update_locations):
        """Unmatched plan rows must not send pandas missing values to UUID columns."""
        plan = candidate_plan()
        plan.loc[0, "status"] = "already_present"
        missing = plan.iloc[0].to_dict()
        missing["file_id"] = float("nan")
        plan.loc[1] = missing
        discover.return_value = plan

        migrate_google_drive_cloud(
            Mock(), "smartphone", 2026, Mock(), dry_run=False,
        )

        locations = update_locations.call_args.args[1]
        self.assertEqual(len(locations), 1)
        self.assertEqual(locations.iloc[0]["file_id"], "database-file")

    @patch("repositories.cloud_migrate.transfer_google_file_to_onedrive")
    @patch("repositories.cloud_migrate.discover_google_drive_migration")
    def test_dry_run_reports_without_transferring(self, discover, transfer):
        discover.return_value = candidate_plan()

        result = migrate_google_drive_cloud(
            Mock(), "smartphone", 2026, Mock(), dry_run=True,
        )

        self.assertEqual(result.iloc[0]["status"], "would_copy")
        transfer.assert_not_called()

    @patch("repositories.cloud_migrate.update_file_locations")
    @patch("repositories.cloud_migrate.transfer_google_file_to_onedrive")
    @patch("repositories.cloud_migrate.discover_google_drive_migration")
    def test_apply_streams_a_candidate(self, discover, transfer, update_locations):
        discover.return_value = candidate_plan()
        transfer.return_value = {
            "id": "destination-file",
            "createdDateTime": "2026-01-02T00:00:00Z",
        }

        result = migrate_google_drive_cloud(
            Mock(), "smartphone", 2026, Mock(), dry_run=False,
        )

        self.assertEqual(result.iloc[0]["status"], "copied")
        self.assertEqual(result.iloc[0]["destination_item_id"], "destination-file")
        transfer.assert_called_once_with(
            "source-file", "clip.mp4", 5, "destination-folder",
        )
        self.assertEqual(len(update_locations.call_args.args[1]), 2)


class CloudFileTransferTests(TestCase):
    @patch("repositories.cloud_migrate.cancel_onedrive_upload_session")
    @patch("repositories.cloud_migrate.upload_onedrive_chunk")
    @patch("repositories.cloud_migrate.download_google_drive_file_range")
    @patch("repositories.cloud_migrate.create_onedrive_upload_session")
    def test_streams_a_file_without_writing_it_locally(
        self, create_session, download_range, upload_chunk, cancel_session
    ):
        create_session.return_value = {"uploadUrl": "https://upload.example/session"}
        download_range.return_value = b"video"
        upload_chunk.return_value = {"id": "onedrive-file"}

        result = transfer_google_file_to_onedrive(
            "google-file", "clip.mp4", 5, "destination-folder",
        )

        self.assertEqual(result["id"], "onedrive-file")
        download_range.assert_called_once_with("google-file", 0, 4)
        upload_chunk.assert_called_once_with(
            "https://upload.example/session", b"video", 0, 5,
        )
        cancel_session.assert_not_called()
