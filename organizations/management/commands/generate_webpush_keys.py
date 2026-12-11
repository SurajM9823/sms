import base64
import os
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Write a new VAPID key pair to a private env file. Never overwrite existing keys.'

    def add_arguments(self, parser):
        parser.add_argument('--output', required=True)
        parser.add_argument('--subject', required=True, help='mailto: address for the push-service administrator')

    def handle(self, *args, **options):
        if not options['subject'].startswith('mailto:') or '@' not in options['subject'] or any(c in options['subject'] for c in '\r\n'):
            raise CommandError('Use a mailto: administrator email.')
        key = ec.generate_private_key(ec.SECP256R1())
        private = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip('=')
        path = Path(options['output']).resolve()
        try:
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
                handle.write(f'WEBPUSH_PUBLIC_KEY={encode(public)}\nWEBPUSH_PRIVATE_KEY={encode(private)}\nWEBPUSH_SUBJECT={options["subject"]}\n')
        except OSError as error: raise CommandError(f'Cannot create key file: {error.strerror}')
        self.stdout.write(f'Keys written to {path}. Merge into the server environment and restart web/worker services. Keep this file private.')
