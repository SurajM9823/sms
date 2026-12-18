"""Decode and optimize library images before any permanent storage write."""
from io import BytesIO
from pathlib import Path
import warnings
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image, ImageOps, UnidentifiedImageError, features
from .workspace_api import InvalidRequest

IMAGE_FORMATS = {'.jpg': 'JPEG', '.jpeg': 'JPEG', '.png': 'PNG', '.webp': 'WEBP', '.avif': 'AVIF'}


def optimize_document_image(upload):
    suffix = Path(upload.name).suffix.lower()
    if suffix not in IMAGE_FORMATS:
        return upload
    if not features.check('avif'):
        raise InvalidRequest('Image optimization is unavailable on this server. Install the AVIF-enabled Pillow dependency.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            upload.seek(0)
            with Image.open(upload) as image:
                if image.format != IMAGE_FORMATS[suffix]:
                    raise InvalidRequest('The image content does not match its file extension.')
                if image.width * image.height > 40_000_000:
                    raise InvalidRequest('Choose an image with no more than 40 million pixels.')
                if getattr(image, 'n_frames', 1) != 1:
                    raise InvalidRequest('Animated images are not supported in the document library. Upload a still image.')
                image.verify()
            upload.seek(0)
            with Image.open(upload) as image:
                image.load()
                oriented = ImageOps.exif_transpose(image)
                mode = 'RGBA' if 'A' in oriented.getbands() or 'transparency' in oriented.info else 'RGB'
                converted = oriented.convert(mode)
                edge = max(256, min(int(getattr(settings, 'DOCUMENT_IMAGE_MAX_EDGE', 2560)), 8192))
                converted.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                # Do not copy EXIF/GPS, embedded comments or other original metadata.
                converted.info.clear()
                encoded = BytesIO()
                converted.save(encoded, format='AVIF', quality=max(1, min(int(getattr(settings, 'DOCUMENT_AVIF_QUALITY', 60)), 100)),
                               speed=6, max_threads=2, subsampling='4:4:4')
        return SimpleUploadedFile(Path(upload.name).stem + '.avif', encoded.getvalue(), content_type='image/avif')
    except InvalidRequest:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise InvalidRequest('This image is damaged or cannot be safely converted to AVIF.') from None
    finally:
        upload.seek(0)
