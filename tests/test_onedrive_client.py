"""Unit tests for OneDrive folder lookup and sharing-link helpers."""

from unittest import TestCase
from unittest.mock import patch
from io import BytesIO
import json
from urllib.error import HTTPError

from integrations.microsoft.onedrive.client import (
    GraphMissingRedirectError, GraphRequestError, UPLOAD_FRAGMENT_GRANULARITY, _get_url, _patch, create_upload_session,
    find_folder_id, get_or_create_share_link, get_share_link, list_child_folders,
    list_children, list_descendant_files, upload_chunk,
)


class JsonResponse:
    """Small context-managed HTTP response used by upload tests."""

    def __init__(self, payload: dict, status: int):
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def getcode(self):
        return self.status


def redirect_error(location: str) -> HTTPError:
    """Return the method-preserving redirect shape emitted by Graph."""
    return HTTPError(
        "https://graph.microsoft.com/v1.0/subscriptions/id",
        308,
        "Permanent Redirect",
        {"Location": location},
        BytesIO(),
    )


class GetRetryTests(TestCase):
    """Transient read failures retry without hiding permanent provider failures."""

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.time.sleep")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_gateway_timeout_recovers(self, urlopen, sleep, _graph_url):
        urlopen.side_effect = [
            HTTPError("https://graph.microsoft.com/v1.0/item", 504, "timeout", {}, BytesIO()),
            JsonResponse({"value": []}, 200),
        ]
        result = _get_url("https://graph.microsoft.com/v1.0/item", access_token="token")
        self.assertEqual(result, {"value": []})
        sleep.assert_called_once_with(1)
        self.assertEqual(urlopen.call_count, 2)

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.time.sleep")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_throttling_obeys_retry_after(self, urlopen, sleep, _graph_url):
        urlopen.side_effect = [
            HTTPError("https://graph.microsoft.com/v1.0/item", 429, "busy", {"Retry-After": "7"}, BytesIO()),
            JsonResponse({"id": "item"}, 200),
        ]
        _get_url("https://graph.microsoft.com/v1.0/item", access_token="token")
        sleep.assert_called_once_with(7)

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.time.sleep")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_retry_exhaustion_preserves_http_cause(self, urlopen, sleep, _graph_url):
        errors = [HTTPError("https://graph.microsoft.com/v1.0/item", 504, "timeout", {}, BytesIO()) for _ in range(3)]
        for error in errors:
            self.addCleanup(error.close)
        urlopen.side_effect = errors
        with self.assertRaises(GraphRequestError) as result:
            _get_url("https://graph.microsoft.com/v1.0/item", access_token="token")
        self.assertIs(result.exception.__cause__, errors[-1])
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.time.sleep")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_missing_and_forbidden_items_are_not_retried(self, urlopen, sleep, _graph_url):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                error = HTTPError("https://graph.microsoft.com/v1.0/item", status, "unavailable", {}, BytesIO())
                self.addCleanup(error.close)
                urlopen.side_effect = error
                urlopen.reset_mock()
                with self.assertRaises(GraphRequestError):
                    _get_url("https://graph.microsoft.com/v1.0/item", access_token="token")
                urlopen.assert_called_once()
        sleep.assert_not_called()


class PatchRedirectTests(TestCase):
    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_missing_redirect_location_has_a_recoverable_error(self, urlopen, _graph_url):
        urlopen.side_effect = HTTPError(
            "https://graph.microsoft.com/v1.0/subscriptions/id", 308,
            "Permanent Redirect", {}, BytesIO(),
        )
        with self.assertRaises(GraphMissingRedirectError):
            _patch("/subscriptions/id", {}, access_token="token")
        self.assertEqual(urlopen.call_count, 1)

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_follows_one_same_origin_redirect_and_preserves_patch(self, urlopen, _graph_url):
        urlopen.side_effect = [
            redirect_error("https://graph.microsoft.com/v1.0/subscriptions/new-id"),
            JsonResponse({"id": "new-id"}, 200),
        ]

        result = _patch(
            "/subscriptions/old-id",
            {"expirationDateTime": "2026-10-01T00:00:00Z"},
            access_token="token",
        )

        self.assertEqual(result, {"id": "new-id"})
        redirected_request = urlopen.call_args_list[1].args[0]
        self.assertEqual(redirected_request.full_url, "https://graph.microsoft.com/v1.0/subscriptions/new-id")
        self.assertEqual(redirected_request.get_method(), "PATCH")
        self.assertEqual(redirected_request.get_header("Authorization"), "Bearer token")

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_rejects_redirect_to_another_host(self, urlopen, _graph_url):
        urlopen.side_effect = redirect_error("https://example.com/steal-token")

        with self.assertRaisesRegex(GraphRequestError, "unexpected PATCH redirect"):
            _patch("/subscriptions/id", {}, access_token="token")

        self.assertEqual(urlopen.call_count, 1)

    @patch("integrations.microsoft.onedrive.client._graph_url", return_value="https://graph.microsoft.com/v1.0")
    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_rejects_a_second_redirect(self, urlopen, _graph_url):
        urlopen.side_effect = [
            redirect_error("/v1.0/subscriptions/second"),
            redirect_error("/v1.0/subscriptions/third"),
        ]

        with self.assertRaisesRegex(GraphRequestError, "redirected more than once"):
            _patch("/subscriptions/first", {}, access_token="token")


class FindFolderIdTests(TestCase):
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get")
    def test_finds_nested_folder_and_encodes_path(self, graph_get, _get_token):
        graph_get.return_value = {"id": "folder-id", "name": "Final Photos", "folder": {}}

        result = find_folder_id(r"Year End\Final Photos")

        self.assertEqual(result, "folder-id")
        graph_get.assert_called_once_with(
            "/me/drive/root:/Year%20End/Final%20Photos?$select=id,name,folder",
            access_token="token",
        )

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get", return_value={"id": "file-id", "name": "photo.jpg"})
    def test_rejects_a_file_path(self, _graph_get, _get_token):
        with self.assertRaisesRegex(GraphRequestError, "not a folder"):
            find_folder_id("photo.jpg")


class ResumableUploadTests(TestCase):
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._post")
    def test_creates_a_fail_on_conflict_upload_session(self, graph_post, _get_token):
        graph_post.return_value = {"uploadUrl": "https://upload.example/session"}

        result = create_upload_session("folder/id", "My clip.mp4")

        self.assertEqual(result["uploadUrl"], "https://upload.example/session")
        graph_post.assert_called_once_with(
            "/me/drive/items/folder%2Fid:/My%20clip.mp4:/createUploadSession",
            {
                "item": {
                    "@microsoft.graph.conflictBehavior": "fail",
                    "name": "My clip.mp4",
                },
            },
            access_token="token",
        )

    @patch("integrations.microsoft.onedrive.client.urlopen")
    def test_uploads_a_non_final_320_kib_fragment(self, urlopen):
        urlopen.return_value = JsonResponse(
            {"nextExpectedRanges": [f"{UPLOAD_FRAGMENT_GRANULARITY}-"]},
            202,
        )
        content = b"x" * UPLOAD_FRAGMENT_GRANULARITY

        result = upload_chunk(
            "https://upload.example/session",
            content,
            0,
            UPLOAD_FRAGMENT_GRANULARITY + 1,
        )

        self.assertEqual(
            result["nextExpectedRanges"],
            [f"{UPLOAD_FRAGMENT_GRANULARITY}-"],
        )
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.get_header("Content-range"),
            f"bytes 0-{UPLOAD_FRAGMENT_GRANULARITY - 1}/{UPLOAD_FRAGMENT_GRANULARITY + 1}",
        )

    def test_rejects_a_misaligned_non_final_fragment(self):
        with self.assertRaisesRegex(ValueError, "multiple of 320 KiB"):
            upload_chunk("https://upload.example/session", b"x", 0, 2)


class GetOrCreateShareLinkTests(TestCase):
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get", return_value={"value": []})
    def test_get_only_returns_none_without_creating_a_link(self, _graph_get, _get_token):
        self.assertIsNone(get_share_link("folder-id"))

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get")
    def test_get_only_ignores_an_inherited_edit_link(self, graph_get, _get_token):
        graph_get.return_value = {"value": [{
            "inheritedFrom": {"id": "parent-id"},
            "link": {"type": "edit", "scope": "anonymous", "webUrl": "https://parent"},
        }]}

        self.assertIsNone(get_share_link("folder-id"))

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._post")
    @patch("integrations.microsoft.onedrive.client._get")
    def test_returns_an_existing_link_without_creating_one(self, graph_get, graph_post, _get_token):
        graph_get.return_value = {
            "value": [{"link": {"type": "edit", "scope": "anonymous", "webUrl": "https://existing"}}]
        }

        result = get_or_create_share_link("folder-id")

        self.assertEqual(result, "https://existing")
        graph_post.assert_not_called()

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._post")
    @patch("integrations.microsoft.onedrive.client._get", return_value={"value": []})
    def test_creates_an_anonymous_edit_link_when_missing(self, _graph_get, graph_post, _get_token):
        graph_post.return_value = {"link": {"webUrl": "https://created"}}

        result = get_or_create_share_link("folder/id")

        self.assertEqual(result, "https://created")
        graph_post.assert_called_once_with(
            "/me/drive/items/folder%2Fid/createLink",
            {"type": "edit", "scope": "anonymous"},
            access_token="token",
        )

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._post", return_value={"link": {}})
    @patch("integrations.microsoft.onedrive.client._get", return_value={"value": []})
    def test_rejects_a_create_response_without_a_url(self, _graph_get, _graph_post, _get_token):
        with self.assertRaisesRegex(GraphRequestError, "without returning a URL"):
            get_or_create_share_link("folder-id")

    @patch("integrations.microsoft.onedrive.client.time.sleep")
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._post")
    @patch("integrations.microsoft.onedrive.client._get", return_value={"value": []})
    def test_retries_a_transient_sharing_failure(
        self, _graph_get, graph_post, _get_token, sleep
    ):
        graph_post.side_effect = [
            GraphRequestError('HTTP 400: {"code":"sharingFailed"}'),
            {"link": {"webUrl": "https://created"}},
        ]

        result = get_or_create_share_link("folder-id")

        self.assertEqual(result, "https://created")
        self.assertEqual(graph_post.call_count, 2)
        sleep.assert_called_once_with(1)


class ListChildFoldersTests(TestCase):
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get_url")
    @patch("integrations.microsoft.onedrive.client._get")
    def test_returns_folders_from_all_pages(self, graph_get, graph_get_url, _get_token):
        graph_get.return_value = {
            "value": [
                {"id": "first", "name": "First", "folder": {}},
                {"id": "file", "name": "video.mp4", "file": {}},
            ],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/next",
        }
        graph_get_url.return_value = {
            "value": [{"id": "second", "name": "Second", "folder": {}}]
        }

        result = list_child_folders("year-id")

        self.assertEqual([folder["id"] for folder in result], ["first", "second"])
        graph_get_url.assert_called_once_with(
            "https://graph.microsoft.com/v1.0/next", access_token="token"
        )

    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._get_url")
    @patch("integrations.microsoft.onedrive.client._get")
    def test_list_children_keeps_files_and_folders(
        self, graph_get, _graph_get_url, _get_token
    ):
        graph_get.return_value = {"value": [
            {"id": "folder", "name": "Folder", "folder": {}},
            {"id": "file", "name": "video.mp4", "size": 10, "file": {}},
        ]}

        result = list_children("parent")

        self.assertEqual([item["id"] for item in result], ["folder", "file"])
        self.assertIn("createdDateTime", graph_get.call_args.args[0])


class ListDescendantFilesTests(TestCase):
    @patch("integrations.microsoft.onedrive.client.get_access_token", return_value="token")
    @patch("integrations.microsoft.onedrive.client._list_children")
    def test_returns_relative_parent_for_nested_files(self, list_children, _get_token):
        list_children.side_effect = [
            [
                {"id": "root-file", "name": "root.mp4", "size": 10, "file": {}},
                {"id": "nested", "name": "Nested", "folder": {}},
            ],
            [{"id": "nested-file", "name": "inside.mov", "size": 20, "file": {}}],
        ]

        result = list_descendant_files("participant")

        self.assertIsNone(result[0]["relative_parent"])
        self.assertEqual(result[1]["relative_parent"], "Nested")
        self.assertEqual(
            [call.args for call in list_children.call_args_list],
            [("participant", "token"), ("nested", "token")],
        )
