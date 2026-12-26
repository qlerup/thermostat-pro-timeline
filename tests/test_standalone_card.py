"""Resource conflict regression tests without a running Home Assistant."""
import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock


class StandaloneCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "custom_components/thermostat_timeline/frontend.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"_check_standalone_card", "_get_lovelace_resources", "_ensure_lovelace_resource_retry"}
        tree.body = [node for node in tree.body if (
            isinstance(node, ast.ImportFrom) and node.module in {"__future__", "urllib.parse"}
            or isinstance(node, ast.Assign) and node.targets[0].id != "_LOGGER"
            or getattr(node, "name", "") in names
        )]
        self.ir = Mock()
        self.register = AsyncMock()
        ns = dict(ir=self.ir, DOMAIN="thermostat_timeline", _ensure_lovelace_resource=self.register)
        exec(compile(tree, str(path), "exec"), ns)
        self.check = ns["_ensure_lovelace_resource_retry"]
        self.items = [{"url": "/local/thermostat-pro-timeline.js?v=35"}]
        self.resources = SimpleNamespace(async_items=lambda: self.items)
        self.hass = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=self.resources)})

    async def test_yaml_warns_without_writing_resources(self):
        for prefix in ("/hacsfiles", "https://ha.example/local/community", "/local"):
            old = {"url": prefix + "/lovelace-thermostat-pro-timeline/thermostat-pro-timeline.js?hacstag=300"}
            self.items.append(old)
            await self.check(self.hass, 1)
            self.ir.async_create_issue.assert_called_once()
            self.assertEqual(self.ir.async_create_issue.call_args.kwargs["translation_key"], "standalone_card")
            self.assertEqual(self.items.pop(), old)
            self.ir.reset_mock()
        self.register.assert_not_awaited()

    async def test_storage_changes_clear_warning_and_keep_bundled_card(self):
        res = self.resources
        res.loaded = False
        res.store = object()
        res.async_load = AsyncMock()
        res.async_create_item = res.async_update_item = AsyncMock()
        res.async_add_listener = Mock()
        entry = Mock()
        await self.check(self.hass, 1, entry)
        self.ir.async_create_issue.assert_not_called()
        res.async_load.assert_awaited_once()
        self.register.assert_awaited_once_with(self.hass)
        entry.async_on_unload.assert_called_once_with(res.async_add_listener.return_value)
        changed = res.async_add_listener.call_args.args[0]
        self.items.append({"url": "/hacsfiles/lovelace-thermostat-pro-timeline/thermostat-pro-timeline.js"})
        await changed()
        self.ir.async_create_issue.assert_called_once()
        self.items.pop()
        self.ir.reset_mock()
        await changed()
        self.ir.async_delete_issue.assert_called_once_with(self.hass, "thermostat_timeline", "standalone_card")
