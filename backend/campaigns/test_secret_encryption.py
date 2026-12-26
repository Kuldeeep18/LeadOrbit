from importlib import import_module

from django.apps import apps
from django.db import connection
from django.test import TestCase, override_settings

from campaigns.models import ConnectedEmailAccount
from tenants.models import Organization


@override_settings(MAILBOX_CREDENTIALS_ENCRYPTION_KEY='test-only-encryption-key')
class SecretEncryptionTests(TestCase):
    def raw(self, obj, field, value=None, write=False):
        quote = connection.ops.quote_name
        table = quote(obj._meta.db_table)
        column = quote(obj._meta.get_field(field).column)
        pk = quote(obj._meta.pk.column)
        prepared_pk = obj._meta.pk.get_db_prep_value(obj.pk, connection)
        with connection.cursor() as cursor:
            if write:
                cursor.execute(f'UPDATE {table} SET {column} = %s WHERE {pk} = %s', [value, prepared_pk])
            cursor.execute(f'SELECT {column} FROM {table} WHERE {pk} = %s', [prepared_pk])
            return cursor.fetchone()[0]

    def test_storage_and_forward_migrations(self):
        org = Organization.objects.create(name='Test', gemini_api_key='gemini-test', webhook_secret='webhook-test')
        account = ConnectedEmailAccount.objects.create(organization=org, email_address='test@example.com', access_token='access-test', refresh_token='refresh-test')
        cases = [(org, 'gemini_api_key', 'gemini-test'), (org, 'webhook_secret', 'webhook-test'), (account, 'access_token', 'access-test'), (account, 'refresh_token', 'refresh-test')]
        for obj, field, secret in cases:
            self.assertTrue(self.raw(obj, field).startswith('enc::'))
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), secret)
            self.raw(obj, field, secret, write=True)
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), secret)

        migrations = [
            import_module('tenants.migrations.0006_encrypt_secrets'),
            import_module('campaigns.migrations.0021_encrypt_secrets'),
        ]
        editor = connection.schema_editor()
        for migration in migrations:
            migration.encrypt_existing(apps, editor)
        before = [self.raw(obj, field) for obj, field, _ in cases]
        for migration in migrations:
            migration.encrypt_existing(apps, editor)
        self.assertEqual(before, [self.raw(obj, field) for obj, field, _ in cases])
        for obj, field, secret in cases:
            self.assertTrue(self.raw(obj, field).startswith('enc::'))
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), secret)

    def test_empty_and_null_values(self):
        org = Organization.objects.create(name='Empty')
        account = ConnectedEmailAccount.objects.create(organization=org, email_address='empty@example.com')
        for obj, field, expected in [(org, 'gemini_api_key', None), (org, 'webhook_secret', ''), (account, 'access_token', ''), (account, 'refresh_token', None)]:
            self.assertEqual(self.raw(obj, field), expected)
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), expected)
