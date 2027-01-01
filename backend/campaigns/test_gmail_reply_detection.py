from base64 import urlsafe_b64decode
from email import message_from_bytes
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from campaigns.gmail_service import _is_reply_from_recipient, send_gmail


def _message(labels=None, sender='Lead <lead@acme.test>'):
    headers = [] if sender is None else [{'name': 'From', 'value': sender}]
    return {'labelIds': labels or ['INBOX'], 'payload': {'headers': headers}}


class IsReplyFromRecipientTests(SimpleTestCase):
    account_email = 'sender@acme.test'

    def test_genuine_reply_counts(self):
        self.assertTrue(_is_reply_from_recipient(_message(), self.account_email))

    def test_sent_draft_and_trash_messages_are_not_replies(self):
        for label in ['SENT', 'DRAFT', 'TRASH']:
            with self.subTest(label=label):
                message = _message(labels=['INBOX', label])
                self.assertFalse(_is_reply_from_recipient(message, self.account_email))

    def test_missing_from_header_is_not_a_reply(self):
        self.assertFalse(_is_reply_from_recipient(_message(sender=None), self.account_email))

    def test_empty_from_header_is_not_a_reply(self):
        for sender in ['', '   ', 'Lead <>']:
            with self.subTest(sender=repr(sender)):
                self.assertFalse(
                    _is_reply_from_recipient(_message(sender=sender), self.account_email)
                )

    def test_own_follow_up_is_not_a_reply(self):
        message = _message(sender='sender@acme.test')
        self.assertFalse(_is_reply_from_recipient(message, self.account_email))


class SendGmailMessageIdTests(SimpleTestCase):
    def _sent_message(self, email_address):
        account = MagicMock(email_address=email_address)
        with patch('campaigns.gmail_service._build_service') as build:
            send_gmail(account, 'lead@acme.test', 'Subject', '<p>Hello</p>')
            send = build.return_value.users.return_value.messages.return_value.send
            return message_from_bytes(urlsafe_b64decode(send.call_args.kwargs['body']['raw']))

    def test_message_id_uses_sender_domain(self):
        message = self._sent_message('sender@acme.test')
        self.assertTrue(message['Message-ID'].endswith('@acme.test>'))

    def test_sender_without_at_sign_still_gets_message_id(self):
        message = self._sent_message('sender')
        self.assertTrue(message['Message-ID'])
        self.assertNotIn('@sender>', message['Message-ID'])

    def test_missing_sender_address_still_gets_message_id(self):
        message = self._sent_message(None)
        self.assertTrue(message['Message-ID'])
