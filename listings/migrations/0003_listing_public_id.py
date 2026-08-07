# listings/migrations/0003_listing_public_id.py
"""
Adds Listing.public_id in three steps, the pattern Django's own
makemigrations questioner points at for a unique field with a callable
default on a table that already has rows (seed_demo_data.py had already
been run): add it nullable, backfill every existing row with its own
uuid4(), then tighten to NOT NULL + UNIQUE. Doing this as one AddField
with unique=True would try to give every existing row the SAME default
value and immediately violate the unique constraint.
"""
import uuid

from django.db import migrations, models


def backfill_public_id(apps, schema_editor):
    """AddField with a callable default only calls that callable ONCE and
    uses the single resulting value as a literal SQL DEFAULT -- every
    existing row ends up with the exact SAME uuid, not a per-row unique
    one (a well-known Django migration gotcha, the whole reason
    makemigrations refused to auto-generate this without asking). Every
    row -- not just ones matching some filter, they ALL currently share
    that one duplicate value -- needs its own fresh uuid4() here before
    the next operation can add the unique constraint."""
    Listing = apps.get_model("listings", "Listing")
    for listing in Listing.objects.all():
        listing.public_id = uuid.uuid4()
        listing.save(update_fields=["public_id"])


class Migration(migrations.Migration):

    dependencies = [
        ("listings", "0002_listing_rejection_reason_alter_listing_approved_by"),
    ]

    operations = [
        migrations.AddField(
            model_name="listing",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, null=True),
        ),
        migrations.RunPython(backfill_public_id, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="listing",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True, db_index=True),
        ),
    ]
