# listings/management/commands/compress_old_media.py
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...models import ListingPhoto
from ...services.photo_service import compress_for_archive

# A closed listing's photos only need to stay recognizable for reference
# (past-auctions browsing, dispute evidence) after this long -- not full
# listing-quality. Matches ARCHIVE_MAX_DIMENSION/ARCHIVE_JPEG_QUALITY in
# photo_service.py for the actual settings.
ARCHIVE_AFTER_DAYS = 30


class Command(BaseCommand):
    """Intended to run once a day (see render.yaml/deploy/), not every
    minute like the close/expire/release jobs -- this is storage-cost
    housekeeping, not something a member is waiting on.

    Only touches photos on a listing that's genuinely finished --
    closed_sold or closed_unsold, where closing_time is a real, meaningful
    "when did this stop being active" timestamp -- AND has been closed for
    at least ARCHIVE_AFTER_DAYS. Deliberately excludes cancelled listings:
    a cancelled listing's closing_time can still be in the future (it was
    withdrawn/revoked before ever reaching it), so it isn't a reliable age
    signal there. A live listing's photos are never touched here regardless
    of how old the listing itself is. compressed_at being null is what
    makes this safe to run daily without redoing work each time.
    """
    help = f"Re-compress photos on listings closed for {ARCHIVE_AFTER_DAYS}+ days to save storage."

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=ARCHIVE_AFTER_DAYS)
        photos = (
            ListingPhoto.objects.filter(
                compressed_at__isnull=True,
                listing__status__in=["closed_sold", "closed_unsold"],
                listing__closing_time__lte=cutoff,
            )
            .select_related("listing")
        )

        compressed = 0
        skipped = 0
        for photo in photos:
            if compress_for_archive(photo):
                compressed += 1
            else:
                skipped += 1

        self.stdout.write(self.style.SUCCESS(
            f"Compressed {compressed} photo(s), skipped {skipped} already small enough."
        ))
