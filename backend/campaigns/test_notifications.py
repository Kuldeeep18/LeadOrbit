from datetime import datetime, timedelta
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch

from campaigns.notifications import send_notification


class NotificationTests(TestCase):
    def test_created_at_includes_utc_offset(self):
        firebase_admin = ModuleType("firebase_admin")
        firebase_admin.firestore = Mock()
        client = firebase_admin.firestore.client.return_value
        notifications = (
            client.collection.return_value.document.return_value.collection.return_value
        )

        with (
            patch.dict("sys.modules", {"firebase_admin": firebase_admin}),
            patch("campaigns.notifications._init_firebase", return_value=True),
        ):
            send_notification("example-org", "campaign_started", {"count": 1})

        notifications.add.assert_called_once()
        written = notifications.add.call_args.args[0]
        self.assertEqual(datetime.fromisoformat(written["created_at"]).utcoffset(), timedelta(0))
