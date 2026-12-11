"""Sparrow v2 adapter. Fixed HTTPS destinations; no secrets in returned errors."""
import base64
import hashlib
import json
from decimal import Decimal, InvalidOperation
from urllib import request, error, parse
from django.conf import settings
from cryptography.fernet import Fernet, InvalidToken

SEND_URL = 'https://api.sparrowsms.com/v2/sms/'
CREDIT_URL = 'https://api.sparrowsms.com/v2/credit/'
ERRORS = {
    1000: 'Sparrow rejected a required parameter.',
    1001: 'Sparrow rejected the server IP. Check the IP allowlist in your Sparrow account.',
    1002: 'Sparrow rejected the API token. Replace it and try again.',
    1003: 'The Sparrow account is inactive.', 1004: 'The Sparrow account is inactive.',
    1005: 'The Sparrow account has expired.', 1006: 'The Sparrow account has expired.',
    1007: 'Sparrow rejected the recipient number.', 1008: 'Sparrow rejected the sender ID. Use your approved identity.',
    1010: 'Sparrow rejected an empty message.', 1011: 'Sparrow found no valid recipient.',
    1012: 'No Sparrow SMS credits are available.', 1013: 'Insufficient Sparrow SMS credits.',
}


class CredentialsError(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, detail, uncertain=False):
        self.detail, self.uncertain = detail, uncertain
        super().__init__(detail)


def cipher():
    key = settings.SMS_CREDENTIAL_KEY
    if not key:
        key = base64.urlsafe_b64encode(hashlib.sha256(('sms-gateway:v1:' + settings.SECRET_KEY).encode()).digest())
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except (ValueError, TypeError):
        raise CredentialsError('The server SMS encryption key is invalid. Contact the administrator.') from None


def encrypt_token(token):
    return cipher().encrypt(token.encode()).decode()


def decrypt_token(encrypted):
    try:
        return cipher().decrypt(encrypted.encode()).decode()
    except (InvalidToken, UnicodeError):
        raise CredentialsError('The saved token cannot be decrypted. Enter the Sparrow API token again.') from None


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def provider_request(url, *, token, fields=None):
    sending = fields is not None
    if sending:
        req = request.Request(url, data=parse.urlencode({'token': token, **fields}).encode(), headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}, method='POST')
    else:
        req = request.Request(url + '?' + parse.urlencode({'token': token}), headers={'Accept': 'application/json'}, method='GET')
    try:
        opener = request.build_opener(NoRedirect())
        try:
            response = opener.open(req, timeout=15)
        except error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            code = int(data.get('response_code', 0))
            if code != 200:
                detail = ERRORS.get(code, 'Sparrow returned an unrecognized response. Check your account in the Sparrow portal before retrying.')
                raise ProviderError(detail, uncertain=sending and code not in ERRORS)
            if not 200 <= response.status < 300:
                raise ValueError
            return data
    except ProviderError:
        raise
    except (error.URLError, TimeoutError, OSError, ValueError, TypeError):
        detail = 'The Sparrow request could not be confirmed.'
        if sending:
            detail += ' It may have been queued. Check the Sparrow portal before sending again.'
        else:
            detail += ' Check connectivity and your Sparrow account, then retry.'
        raise ProviderError(detail, uncertain=sending) from None


def credits(token):
    data = provider_request(CREDIT_URL, token=token)
    try:
        available, consumed = Decimal(str(data['credits_available'])), Decimal(str(data['credits_consumed']))
        if not available.is_finite() or not consumed.is_finite() or available < 0 or consumed < 0:
            raise ValueError
        return {'credits_available': str(available), 'credits_consumed': str(consumed)}
    except (KeyError, ValueError, InvalidOperation):
        raise ProviderError('Sparrow returned an invalid credit balance.') from None


def send(token, sender_id, recipient, message):
    data = provider_request(SEND_URL, token=token, fields={'from': sender_id, 'to': recipient, 'text': message})
    try:
        count = int(data['count'])
        if not 0 < count <= 100 * len(recipient.split(',')):
            raise ValueError
        return count
    except (KeyError, ValueError, TypeError):
        raise ProviderError('The Sparrow response did not confirm queue acceptance. Check the Sparrow portal before sending again.', uncertain=True) from None
