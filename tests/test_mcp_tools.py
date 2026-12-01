import unittest
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

from radiostudio.ui.main_window import RadioStudio


class MCPApplicationToolTests(unittest.TestCase):
    def _catalog_harness(self, rows):
        library = Mock()
        library.catalog_tracks.return_value = rows
        harness = SimpleNamespace(music_library=library)
        harness._mcp_catalog_rows = MethodType(RadioStudio._mcp_catalog_rows, harness)
        harness._mcp_track_index = MethodType(RadioStudio._mcp_track_index, harness)
        harness._mcp_track_path = MethodType(RadioStudio._mcp_track_path, harness)
        harness._mcp_track_id = RadioStudio._mcp_track_id
        harness._mcp_public_track = RadioStudio._mcp_public_track
        return harness

    def test_catalog_results_are_paginated_and_do_not_include_local_paths(self):
        path = r"C:\Music\album\song.mp3"
        harness = self._catalog_harness([{
            "path": path, "title": "Song", "artist": "Artist", "album": "Album",
            "genre": "Rock", "year": "2020", "duration": 182.0,
            "tags": ["radio"], "collection_names": [], "group_names": [],
        }])

        result = RadioStudio._handle_mcp_tool(
            harness, "search_library", {"offset": 0, "limit": 1})

        self.assertEqual(result["total"], 1)
        self.assertEqual(len(result["tracks"]), 1)
        self.assertNotIn("path", result["tracks"][0])
        self.assertNotIn(path, repr(result))
        self.assertTrue(result["tracks"][0]["track_id"].startswith("track_"))

    def test_track_mutation_uses_the_pre_resolved_path_without_rescanning_catalog(self):
        path = r"C:\Music\song.mp3"
        harness = self._catalog_harness([])
        harness.music_library.is_enabled_track_path.return_value = True
        harness._mcp_track_path = MethodType(RadioStudio._mcp_track_path, harness)

        resolved = RadioStudio._mcp_track_path(harness, RadioStudio._mcp_track_id(path), {
            "_resolved_track_paths": {RadioStudio._mcp_track_id(path): path}})

        self.assertEqual(resolved, path)
        harness.music_library.catalog_tracks.assert_not_called()
        harness.music_library.is_enabled_track_path.assert_called_once_with(path)

    def test_metadata_tool_only_saves_internal_overrides(self):
        path = r"C:\Music\song.mp3"
        harness = self._catalog_harness([{"path": path, "title": "Old"}])
        harness.music_library.save_metadata.return_value = {"target": "internal", "pending": False}
        harness.tracks = []
        harness.current_index = -1
        harness.library_panel = SimpleNamespace(refresh_catalog=Mock())
        harness.autodj_panel = SimpleNamespace(refresh_programs=Mock())
        harness.autodj_last_signature = ("old",)
        harness.refresh_playlist = Mock()
        harness.fill_autodj_queue = Mock()
        track_id = RadioStudio._mcp_track_id(path)

        result = RadioStudio._handle_mcp_tool(
            harness, "update_track_metadata", {"track_id": track_id, "fields": {"title": "New"}})

        harness.music_library.save_metadata.assert_called_once_with(
            path, {"title": "New"}, target="internal", active=False)
        self.assertEqual(result["target"], "internal")
        self.assertIsNone(harness.autodj_last_signature)
        harness.fill_autodj_queue.assert_called_once_with(bypass_throttle=True)

    def test_rotation_group_change_refreshes_autodj_queue(self):
        path = r"C:\Music\song.mp3"
        harness = self._catalog_harness([{"path": path, "title": "Song"}])
        harness.music_library.rotation_groups.return_value = [{"id": "group-1", "name": "Rock"}]
        harness.music_library.set_track_rotation_groups.return_value = None
        harness.library_panel = SimpleNamespace(
            refresh_organization=Mock(), refresh_catalog=Mock())
        harness.autodj_panel = SimpleNamespace(refresh_programs=Mock())
        harness.autodj_last_signature = ("old",)
        harness.fill_autodj_queue = Mock()
        track_id = RadioStudio._mcp_track_id(path)

        result = RadioStudio._handle_mcp_tool(harness, "set_track_rotation_groups", {
            "track_id": track_id, "group_ids": ["group-1"]})

        self.assertTrue(result["updated"])
        harness.music_library.set_track_rotation_groups.assert_called_once_with(
            path, ["group-1"])
        harness.autodj_panel.refresh_programs.assert_called_once_with()
        self.assertIsNone(harness.autodj_last_signature)
        harness.fill_autodj_queue.assert_called_once_with(bypass_throttle=True)

    def test_empty_autodj_program_id_creates_a_new_program(self):
        library = Mock()
        library.libraries.return_value = []
        library.collections.return_value = []
        library.rotation_groups.return_value = []
        library.unique_tags.return_value = []
        harness = SimpleNamespace(
            music_library=library,
            autodj_programs=[],
            autodj_panel=SimpleNamespace(refresh_programs=Mock()),
            autodj_last_signature=("old",),
            save_state=Mock(),
            fill_autodj_queue=Mock(),
        )

        result = RadioStudio._handle_mcp_tool(harness, "save_autodj_program", {
            "program": {"id": "", "name": "  Late show  ", "start": "22:00",
                        "end": "23:00", "days": [0]}})

        self.assertEqual(len(harness.autodj_programs), 1)
        self.assertEqual(harness.autodj_programs[0]["name"], "Late show")
        self.assertTrue(harness.autodj_programs[0]["id"])
        self.assertEqual(result["program"]["id"], harness.autodj_programs[0]["id"])
        harness.save_state.assert_called_once_with()
        harness.autodj_panel.refresh_programs.assert_called_once_with()
        harness.fill_autodj_queue.assert_called_once_with(bypass_throttle=True)

    def test_rotation_group_tool_updates_the_requested_group(self):
        library = Mock()
        library.rotation_groups.return_value = [{"id": "group-1", "name": "Old"}]
        library.save_rotation_group.return_value = "group-1"
        harness = SimpleNamespace(
            music_library=library,
            library_panel=SimpleNamespace(refresh_organization=Mock()),
            autodj_panel=SimpleNamespace(refresh_libraries=Mock()),
            autodj_last_signature=("old",),
            fill_autodj_queue=Mock(),
        )

        result = RadioStudio._handle_mcp_tool(harness, "create_rotation_group", {
            "group_id": "group-1", "name": "New", "weight": 2.5})

        library.save_rotation_group.assert_called_once_with(
            "New", 2.5, group_id="group-1")
        self.assertEqual(result["group_id"], "group-1")
        self.assertIsNone(harness.autodj_last_signature)
        harness.fill_autodj_queue.assert_called_once_with(bypass_throttle=True)

    def test_rotation_group_tool_rejects_unknown_group_id(self):
        library = Mock()
        library.rotation_groups.return_value = []
        harness = SimpleNamespace(music_library=library)

        with self.assertRaisesRegex(ValueError, "não existe"):
            RadioStudio._handle_mcp_tool(harness, "create_rotation_group", {
                "group_id": "missing", "name": "New"})

        library.save_rotation_group.assert_not_called()


if __name__ == "__main__":
    unittest.main()
