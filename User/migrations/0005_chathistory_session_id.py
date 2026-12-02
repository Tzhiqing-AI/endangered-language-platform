from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('User', '0004_extend_user_model'),
    ]

    operations = [
        migrations.AddField(
            model_name='chathistory',
            name='session_id',
            field=models.CharField(
                blank=True, db_index=True, max_length=64,
                null=True, verbose_name='会话ID',
            ),
        ),
    ]
