from django.db import migrations
import tenants.fields


def encrypt_existing(apps, schema_editor):
    model = apps.get_model('tenants', 'Organization')
    quote = schema_editor.quote_name
    table = quote(model._meta.db_table)
    pk = quote(model._meta.pk.column)
    with schema_editor.connection.cursor() as cursor:
        for name in ["gemini_api_key","webhook_secret"]:
            column = quote(model._meta.get_field(name).column)
            cursor.execute(f"SELECT {pk}, {column} FROM {table} WHERE {column} IS NOT NULL AND {column} <> %s", [''])
            for row_id, value in cursor.fetchall():
                if value.startswith(tenants.fields.ENCRYPTED_VALUE_PREFIX) and tenants.fields._looks_like_fernet_token(value[len(tenants.fields.ENCRYPTED_VALUE_PREFIX):]):
                    if not tenants.fields._is_encrypted_mailbox_credential(value):
                        raise ValueError("Cannot decrypt existing credential with configured key")
                    continue
                encrypted = tenants.fields.encrypt_mailbox_credential(value)
                cursor.execute(f"UPDATE {table} SET {column} = %s WHERE {pk} = %s AND {column} = %s", [encrypted, row_id, value])


class Migration(migrations.Migration):
    dependencies = [('tenants', '0005_organization_custom_tracking_domain_and_more')]
    operations = [
        migrations.AlterField(model_name='organization', name='gemini_api_key', field=tenants.fields.EncryptedTextField(blank=True, null=True)),
        migrations.AlterField(model_name='organization', name='webhook_secret', field=tenants.fields.EncryptedTextField(blank=True, default='')),
        migrations.RunPython(encrypt_existing),
    ]
