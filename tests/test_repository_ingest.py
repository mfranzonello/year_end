"""Unit tests for source-provider repository metadata ingestion."""

from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from pandas import DataFrame

from repositories.ingest import (
    discover_google_drive_migration, ingest_google_drive_folder_shares,
    match_discovered_file_locations,
)
from integrations.google.google_drive.client import GoogleDriveRequestError
from integrations.microsoft.onedrive.client import GraphRequestError


class GoogleDriveFolderShareIngestionTests(TestCase):
    @patch("repositories.ingest.update_folder_locations_and_shares")
    @patch("repositories.ingest.get_or_create_google_drive_share_link", return_value="https://share")
    @patch("repositories.ingest.list_google_drive_child_folders")
    @patch("repositories.ingest.find_google_drive_folder_id", return_value="year-id")
    @patch("repositories.ingest.fetch_project_folders")
    def test_apply_ensures_and_persists_matched_folder_shares(
        self, fetch_folders, find_year, list_children, _create_share, update_shares
    ):
        fetch_folders.return_value = DataFrame([{
            "folder_id": "database-id",
            "folder_name": "Participant 2026",
            "project_year": 2026,
            "media_type": "smartphone",
        }])
        list_children.return_value = [
            {"id": "provider-id", "name": "Participant 2026"},
            {"id": "unmatched-id", "name": "Not in database"},
        ]

        result = ingest_google_drive_folder_shares(
            Mock(), "Videos", "smartphone", "YIR Clips", 2026, dry_run=False
        )

        self.assertEqual(result["repository_item_id"].tolist(), ["provider-id"])
        self.assertEqual(result["share_url"].tolist(), ["https://share"])
        find_year.assert_called_once_with("Videos/YIR Clips/2026")
        update_shares.assert_called_once()
        self.assertEqual(update_shares.call_args.args[2], "Google Drive")
        self.assertFalse(update_shares.call_args.kwargs["is_canonical"])


class GoogleDriveMigrationDiscoveryTests(TestCase):
    @patch("repositories.ingest.fetch_file_location_candidates", return_value=DataFrame())
    @patch("repositories.ingest.list_onedrive_descendant_files")
    @patch("repositories.ingest.list_google_drive_descendant_files")
    @patch("repositories.ingest.fetch_folder_transfer_locations")
    def test_flattened_filename_match_ignores_source_and_destination_subfolders(
        self, fetch_locations, google, onedrive, _logical
    ):
        """A previously flattened copy must not be uploaded again on the next run."""
        fetch_locations.return_value = DataFrame([{
            "folder_id": "database-id", "folder_name": "Participant",
            "source_item_id": "source-folder", "destination_item_id": "destination-folder",
        }])
        for source_parent, destination_parent in (("Trip", None), (None, "Archive"), ("Trip", "Archive")):
            with self.subTest(source_parent=source_parent, destination_parent=destination_parent):
                google.return_value = [{
                    "id": "source", "name": "clip.mp4", "size": "10",
                    "relative_parent": source_parent, "createdTime": "2026-01-01T00:00:00Z",
                }]
                onedrive.return_value = [{
                    "id": "destination", "name": "CLIP.MP4", "size": 11,
                    "relative_parent": destination_parent,
                    "createdDateTime": "2026-01-02T00:00:00Z",
                }]
                result = discover_google_drive_migration(Mock(), "smartphone", 2026)
                self.assertEqual(result.iloc[0]["status"], "already_present")
                self.assertEqual(result.iloc[0]["destination_file_id"], "destination")

        onedrive.return_value.append({**onedrive.return_value[0], "id": "other-destination"})
        result = discover_google_drive_migration(Mock(), "smartphone", 2026)
        self.assertEqual(result.iloc[0]["status"], "duplicate_destination_name")
        self.assertNotIn("destination_file_id", result.columns)

    @patch("repositories.ingest.fetch_file_location_candidates")
    @patch("repositories.ingest.list_onedrive_descendant_files")
    @patch("repositories.ingest.list_google_drive_descendant_files")
    @patch("repositories.ingest.fetch_folder_transfer_locations")
    def test_uses_mapped_ids_and_identifies_candidate_files(
        self, fetch_locations, list_google_files, list_onedrive_files, fetch_files
    ):
        fetch_files.return_value = DataFrame([{
            "file_id": "existing-db", "folder_id": "database-id",
            "folder_name": "Participant", "file_name": "existing.mov",
            "subfolder_name": None,
        }])
        fetch_locations.return_value = DataFrame([{
            "folder_id": "database-id",
            "folder_name": "Participant",
            "project_year": 2026,
            "media_type": "smartphone",
            "source_item_id": "google-folder",
            "destination_item_id": "onedrive-folder",
        }])
        list_google_files.return_value = [
            {
                "id": "new", "name": "new.mp4", "size": "10",
                "createdTime": "2026-01-01T00:00:00Z",
                "capabilities": {"canDownload": True},
            },
            {
                "id": "existing", "name": "existing.mov", "size": "20",
                "createdTime": "2026-01-01T00:00:00Z",
                "capabilities": {"canDownload": True},
            },
            {"id": "text", "name": "notes.txt", "size": "2"},
        ]
        list_onedrive_files.return_value = [
            {"id": "destination", "name": "existing.mov", "size": 20,
             "createdDateTime": "2026-01-02T00:00:00Z"},
        ]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(
            dict(zip(result["file_name"], result["status"])),
            {"existing.mov": "already_present", "new.mp4": "candidate"},
        )
        self.assertEqual(result.attrs["folder_count"], 1)
        self.assertEqual(result.attrs["mapped_folder_count"], 1)
        self.assertEqual(result.loc[result["file_name"] == "existing.mov", "file_id"].iloc[0], "existing-db")
        list_google_files.assert_called_once_with("google-folder")
        list_onedrive_files.assert_called_once_with("onedrive-folder")

    @patch("repositories.ingest.fetch_file_location_candidates", return_value=DataFrame())
    @patch("repositories.ingest.list_onedrive_descendant_files")
    @patch("repositories.ingest.list_google_drive_descendant_files")
    @patch("repositories.ingest.fetch_folder_transfer_locations")
    def test_filename_match_wins_even_when_provider_sizes_differ(
        self, fetch_locations, list_google_files, list_onedrive_files, _fetch_files
    ):
        fetch_locations.return_value = DataFrame([{
            "folder_id": "database-id", "folder_name": "Participant",
            "project_year": 2026, "media_type": "smartphone",
            "source_item_id": "google-folder",
            "destination_item_id": "onedrive-folder",
        }])
        list_google_files.return_value = [{
            "id": "source", "name": "clip.mp4", "size": "10",
            "createdTime": "2026-01-01T00:00:00Z",
            "capabilities": {"canDownload": True},
        }]
        list_onedrive_files.return_value = [
            {"id": "destination", "name": "clip.mp4", "size": 11,
             "createdDateTime": "2026-01-02T00:00:00Z"},
        ]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result.iloc[0]["status"], "already_present")


class UnavailableFolderDiscoveryTests(TestCase):
    """A missing cloud folder must not stop discovery for healthy participants."""

    def setUp(self):
        self.fetch_locations = self.enterContext(patch("repositories.ingest.fetch_folder_transfer_locations"))
        self.enterContext(patch("repositories.ingest.fetch_file_location_candidates", return_value=DataFrame()))
        self.google = self.enterContext(patch("repositories.ingest.list_google_drive_descendant_files"))
        self.onedrive = self.enterContext(patch("repositories.ingest.list_onedrive_descendant_files"))
        self.fetch_locations.return_value = DataFrame([
            {
                "folder_id": folder, "folder_name": folder,
                "project_year": 2026, "media_type": "smartphone",
                "source_item_id": f"google-{folder}",
                "destination_item_id": f"onedrive-{folder}",
            }
            for folder in ("unavailable", "healthy")
        ])
        self.google.return_value = [{
            "id": "source-file", "name": "clip.mp4", "size": "10",
            "createdTime": "2026-01-01T00:00:00Z",
        }]
        self.onedrive.return_value = []

    def provider_error(self, error_type, status: int):
        """Preserve the real client's HTTP exception cause without matching text."""
        error = error_type("Provider request failed")
        error.__cause__ = HTTPError("https://example.test/item", status, "failed", {}, None)
        self.addCleanup(error.__cause__.close)
        return error

    def test_missing_destination_does_not_stop_other_folders(self):
        self.onedrive.side_effect = [self.provider_error(GraphRequestError, 404), []]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result["status"].tolist(), ["unavailable_destination_location", "candidate"])
        self.assertEqual(result.iloc[1]["destination_folder_id"], "onedrive-healthy")
        self.assertEqual(result.attrs["mapped_folder_count"], 2)

    def test_absent_empty_destination_is_not_provisioned(self):
        self.fetch_locations.return_value.loc[0, "destination_item_id"] = None
        self.google.side_effect = [[], self.google.return_value]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result["status"].tolist(), ["empty_source", "candidate"])
        self.onedrive.assert_called_once_with("onedrive-healthy")

    def test_empty_source_does_not_probe_a_stale_destination_id(self):
        self.google.side_effect = [[], self.google.return_value]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result["status"].tolist(), ["empty_source", "candidate"])
        self.onedrive.assert_called_once_with("onedrive-healthy")

    def test_new_video_without_destination_is_reported_and_other_folders_continue(self):
        self.fetch_locations.return_value.loc[0, "destination_item_id"] = None

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result["status"].tolist(), ["missing_destination_location", "candidate"])
        self.onedrive.assert_called_once_with("onedrive-healthy")

    def test_missing_source_does_not_stop_other_folders(self):
        self.google.side_effect = [
            self.provider_error(GoogleDriveRequestError, 404), self.google.return_value,
        ]

        result = discover_google_drive_migration(Mock(), "smartphone", 2026)

        self.assertEqual(result["status"].tolist(), ["unavailable_source_location", "candidate"])
        self.onedrive.assert_called_once_with("onedrive-healthy")

    def test_auth_and_server_errors_still_fail(self):
        for provider, error_type in ((self.google, GoogleDriveRequestError), (self.onedrive, GraphRequestError)):
            for status in (401, 403, 429, 500):
                with self.subTest(provider=error_type.__name__, status=status):
                    provider.side_effect = self.provider_error(error_type, status)
                    with self.assertRaises(error_type):
                        discover_google_drive_migration(Mock(), "smartphone", 2026)
                    provider.side_effect = None

    def test_error_message_alone_cannot_hide_a_failure(self):
        self.onedrive.side_effect = GraphRequestError("Unexpected payload mentions HTTP 404")

        with self.assertRaises(GraphRequestError):
            discover_google_drive_migration(Mock(), "smartphone", 2026)


class FileLocationMatchingTests(TestCase):
    def test_matches_discovery_rows_without_a_separate_provider_scan(self):
        logical = DataFrame([{
            "file_id": "file-id", "folder_name": "Participant",
            "file_name": "clip.mp4", "subfolder_name": "Trip",
        }])
        discovered = DataFrame([{
            "folder_name": "Participant", "file_name": "clip.mp4",
            "subfolder_name": "Trip", "repository_item_id": "provider-file",
            "created_timestamp": "2025-03-04 05:06:07",
        }])

        result = match_discovered_file_locations(
            logical, discovered, "OneDrive", is_canonical=True,
        )

        self.assertEqual(result.iloc[0]["file_id"], "file-id")
        self.assertEqual(result.iloc[0]["repository_item_id"], "provider-file")
