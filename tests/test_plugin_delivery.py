import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from player_http import has_player_lease
from player_sources import FORM_CAPABILITY
from plugin_account_intake import require_account_owner
from plugin_bindings import _current
from sayu_api.delivery import delivery_scope
from port_errors import Unsupported
from target_transport import current_reply

sys.path.remove(str(Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu"))


class PluginDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = SimpleNamespace(OWNER_WRITES=("direct",), MODULE_ROUTE="independent", OFFLINE=True)
        self.event = dict(
            actor_id="actor", adapter_id="adapter", message_id="message", conversation_kind="direct"
        )
        self.request = dict(
            event=self.event, owner_action=True, private_image=True, capability_id="direct",
            player_invocation="0" * 32,
        )

    async def test_direct_reply_has_no_player_or_account_authority(self):
        with delivery_scope(self.profile, self.request, player_write=self.fail):
            owner = _current.get()
            self.assertTrue(owner.preferences and owner.uid_read and owner.uid_write)
            self.assertIsNone(owner.subscription_event)
            self.assertIsNotNone(current_reply())
            self.assertFalse(has_player_lease())
            with self.assertRaises(Unsupported):
                require_account_owner("adapter", "actor")
        self.assertFalse(owner.active)
        self.assertIsNone(_current.get())
        self.assertIsNone(current_reply())

    async def test_private_image_and_player_nonce_cannot_promote_a_request(self):
        for changes in (
            dict(capability_id="account"), dict(capability_id=FORM_CAPABILITY),
            dict(owner_action=False), dict(private_image=False),
            dict(event=dict(self.event, group_id="group")),
            dict(event=dict(self.event, conversation_kind="group")),
            dict(event=dict(self.event, actor_id="")), dict(event=dict(self.event, adapter_id="")),
        ):
            with self.subTest(changes=changes):
                with delivery_scope(self.profile, self.request | changes, player_write=self.fail):
                    owner = _current.get()
                    self.assertFalse(owner.preferences or owner.uid_read or owner.uid_write or owner.account_records)
                    self.assertIsNone(current_reply())
                    self.assertFalse(has_player_lease())

    async def test_disabled_and_explicit_account_profiles(self):
        for disabled in (False, ()):
            self.profile.OWNER_WRITES = disabled
            with delivery_scope(self.profile, self.request):
                self.assertFalse(_current.get().uid_read)
                self.assertIsNone(current_reply())
        self.profile.OWNER_WRITES = ("account", FORM_CAPABILITY)
        with self.assertRaises(Unsupported), delivery_scope(
            self.profile, dict(self.request, capability_id=FORM_CAPABILITY)
        ):
            self.fail("unmapped account form admitted")
        request = dict(self.request, capability_id="account")
        with delivery_scope(self.profile, request, player_write=self.fail):
            require_account_owner("adapter", "actor")
            self.assertTrue(has_player_lease())
            with self.assertRaises(Unsupported):
                require_account_owner("adapter", "another")
        self.assertFalse(has_player_lease())
