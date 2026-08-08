# listings/services/photo_service.py
"""
Sanitizes and compresses every listing photo before it's ever written to
disk. An uploaded file named "car.jpg" is untrusted input, not a trusted
image, no matter what its filename or the browser-supplied Content-Type
claims -- both are trivially spoofed. A file with a .jpg extension can
legally contain HTML with a <script> tag, an SVG with embedded JavaScript
(the classic image-based XSS vector -- a browser that opens an SVG
directly, rather than via an <img> tag, will execute a <script> inside
it), or a polyglot crafted to be simultaneously valid as an image and as
something else entirely.

The only check that actually defends against all of that at once is
decoding the file as a genuine raster image via Pillow and re-encoding a
brand-new file built only from the decoded pixel data -- never storing or
re-serving the originally uploaded bytes. That single step also strips
every trace of EXIF/ICC metadata (which can carry GPS location, or
free-text fields some older systems have been XSS'd through) and rejects
SVG for free, with no special-casing needed: Pillow cannot decode SVG at
all, so any SVG upload already fails the "must be a genuine raster image"
check below.
"""
import io

from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image, ImageOps

MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # checked before Pillow ever touches the file
MAX_INPUT_DIMENSION = 8000  # reject outright, before full decode -- guards against a
                             # decompression-bomb-style file that's tiny on disk but
                             # claims enormous pixel dimensions in its header
MAX_OUTPUT_DIMENSION = 1600  # long edge after compression -- plenty for a listing photo
JPEG_QUALITY = 82
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

# Archival settings for compress_for_archive() below -- deliberately
# smaller/lower-quality than the settings above. A closed auction's photos
# only need to stay recognizable for reference (past-auctions browsing,
# dispute evidence), not full-resolution -- shrinking them well after the
# fact is a real, ongoing storage-cost saving, not a one-time cleanup.
ARCHIVE_MAX_DIMENSION = 800
ARCHIVE_JPEG_QUALITY = 65


class InvalidPhotoError(Exception):
    """Raised when an uploaded file isn't a genuine, decodable image in an
    allowed format, or exceeds the size/dimension caps. Callers (see
    listings.services.listing_service.submit_listing) should turn this
    into a user-facing ListingSubmissionError, never let it surface as a
    500 -- a rejected photo is an expected, recoverable outcome, not a
    server error."""


def process_uploaded_photo(uploaded_file) -> ContentFile:
    """Validate, sanitize, and compress one uploaded photo.

    Returns a brand-new ContentFile containing a freshly re-encoded JPEG --
    never the original uploaded bytes, regardless of the input format.
    Raises InvalidPhotoError for anything that isn't a genuine, decodable
    raster image within the size/dimension caps; that check (actually
    decoding the file) is what does the real work here, not the filename
    or the browser-supplied Content-Type, both of which are trivially
    spoofed and are never trusted anywhere in this function.
    """
    if uploaded_file.size > MAX_UPLOAD_BYTES:
        raise InvalidPhotoError(f"Photo is too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)}MB).")

    # Pass 1: verify() checks the file is structurally sound WITHOUT fully
    # decoding pixel data -- cheap, and catches truncated/corrupt files (or
    # outright non-images) before anything more expensive runs. It leaves
    # the Image object unusable afterward, so the file has to be reopened
    # fresh below for the actual work.
    try:
        Image.open(uploaded_file).verify()
    except Exception:
        raise InvalidPhotoError("This file isn't a valid image.")

    uploaded_file.seek(0)
    try:
        image = Image.open(uploaded_file)
    except Exception:
        raise InvalidPhotoError("This file isn't a valid image.")

    if image.format not in ALLOWED_FORMATS:
        raise InvalidPhotoError("Only JPEG, PNG, and WEBP photos are allowed.")

    # .size reads header dimensions without a full decode -- checked before
    # .load()/exif_transpose()/convert() below, which do force one, so a
    # bomb-style file (small on disk, enormous once decoded) is rejected
    # before that expensive decode ever runs.
    if max(image.size) > MAX_INPUT_DIMENSION:
        raise InvalidPhotoError("Image dimensions are too large.")

    try:
        image.load()
    except Exception:
        raise InvalidPhotoError("This file isn't a valid image.")

    # Bakes EXIF orientation into the actual pixels (many phone photos rely
    # on this tag instead of storing pixels the right way up already) --
    # done BEFORE the metadata carrying that tag gets discarded below,
    # otherwise stripping EXIF would silently rotate photos sideways.
    image = ImageOps.exif_transpose(image)
    image = image.convert("RGB")

    if max(image.size) > MAX_OUTPUT_DIMENSION:
        image.thumbnail((MAX_OUTPUT_DIMENSION, MAX_OUTPUT_DIMENSION), Image.Resampling.LANCZOS)

    # Re-encoding into a fresh buffer built only from decoded pixel data --
    # carrying no EXIF/ICC/comment metadata and none of the original
    # file's bytes -- is what actually neutralizes anything hidden in the
    # original upload. This is the step that matters, not the format
    # allowlist or the extension on the output filename below.
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    buffer.seek(0)

    original_name = getattr(uploaded_file, "name", "photo") or "photo"
    safe_name = f"{original_name.rsplit('.', 1)[0]}.jpg"
    return ContentFile(buffer.read(), name=safe_name)


def compress_for_archive(photo) -> bool:
    """Re-compress an ALREADY-STORED ListingPhoto at smaller archival
    settings -- called only by listings.management.commands.compress_old_media,
    never at upload time. The source file here is our own previously
    re-encoded JPEG (already went through process_uploaded_photo() once,
    at upload), not untrusted user input -- so this skips that function's
    validation/sanitization pass entirely and just does the resize +
    re-save, then marks compressed_at so a re-run doesn't redo the work.

    Returns False (does nothing) if this photo is already at or below the
    archival dimension -- a photo uploaded small to begin with doesn't
    need "compressing" into looking worse for no storage benefit.
    """
    photo.image.open()
    try:
        image = Image.open(photo.image)
        image.load()
    finally:
        photo.image.close()

    if max(image.size) <= ARCHIVE_MAX_DIMENSION:
        photo.compressed_at = timezone.now()
        photo.save(update_fields=["compressed_at"])
        return False

    image = image.convert("RGB")
    image.thumbnail((ARCHIVE_MAX_DIMENSION, ARCHIVE_MAX_DIMENSION), Image.Resampling.LANCZOS)

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=ARCHIVE_JPEG_QUALITY, optimize=True)
    buffer.seek(0)

    original_name = photo.image.name.rsplit("/", 1)[-1]
    safe_name = f"{original_name.rsplit('.', 1)[0]}.jpg"
    photo.image.save(safe_name, ContentFile(buffer.read()), save=False)
    photo.compressed_at = timezone.now()
    photo.save(update_fields=["image", "compressed_at"])
    return True
