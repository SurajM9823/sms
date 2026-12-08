# Sparrow SMS settings

React Settings now contains SMS Gateway, Roles & Permissions, and General & Holidays. Organization details remain in the Django workspace; React no longer edits Company Profile or User Management. Roles and holiday behavior are unchanged for now. Printed organization details come from the Django organization record.

## Set up

1. Deploy the backend first with updated `requirements.txt` (`cryptography`) and apply migration `0005_smsgateway_smstestattempt`. The existing `deploy/update.sh` installs dependencies and applies migrations.
2. Rebuild/redeploy the frontend (`npm ci`, `npm run build`).
3. Sign in as the organization owner and open Settings > SMS Gateway.
4. Enter the sender identity approved for your Sparrow account and its API token. Enable live SMS and save.
5. Check Sparrow credits to verify the saved token. This action does not send an SMS.
6. To test sending, enter a recipient you intend to contact and click Send test SMS. This is a real, chargeable provider request. A successful response means Queued, not confirmed handset delivery.

Configuration is organization-wide. Only the organization owner can save/remove credentials, check balance, send tests, or read test history. Branch users can see the sanitized configuration only. Changing a custom role's name or local role checkboxes does not grant access. All endpoints enforce the same organization scope as the branch/employee APIs.

## API

Base URL: `/api/workspace/sms/`. Use session cookies and `X-CSRFToken` on PATCH/POST, obtained from `/api/auth/csrf/`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `settings/` | Sanitized settings: provider, provider_name, api_endpoint, sender_id, enabled, has_token, can_manage, updated_at |
| PATCH | `settings/` | Save sender ID, enabled flag and optionally replace/remove token |
| POST | `credits/` | Check saved Sparrow token; returns credits_available and credits_consumed as numeric strings |
| POST | `test/` | Explicit single-recipient test send, with a unique request_id |
| GET | `attempts/` | Owner-only, organization-scoped test history, with standard server pagination |

Settings request:

```json
{
  "sender_id": "YourApprovedID",
  "token": "your-token-entered-only-on-save",
  "enabled": true,
  "clear_token": false
}
```

Omitting `token`, or sending an empty string, preserves the existing secret. `clear_token: true` removes it and disables sending. Replacement and removal cannot be combined. Enabling SMS requires both token and sender ID. The endpoint is fixed HTTPS; it cannot be replaced by an arbitrary HTTP URL. Saving configuration never sends a message.

Test request:

```json
{
  "recipient": "9841000000",
  "message": "An intentional test from our organization",
  "request_id": "a0e9d645-9137-4a78-b921-1bc0f829de38"
}
```

One Nepal mobile number is accepted; an optional +977 prefix is normalized. Message length is limited to 1000 characters. A request ID is unique within the organization, and reusing it with the same payload returns the existing attempt without re-sending. Reusing it with a different payload returns 409. Outcomes are Sending, Queued, Failed, or Unknown. Network failures and ambiguous responses are recorded as Unknown because the provider may have accepted the message. There is no automatic retry. The frontend reuses the request ID after a lost response and asks users to check Sparrow before starting another test after an uncertain outcome.

## Credential handling

The API token is encrypted with Fernet in the database and is never returned by the API, put in React browser storage, or exposed in provider error messages. A dedicated stable `SMS_CREDENTIAL_KEY` is optional. Generate one on the server with:

```sh
.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Keep it in the protected production environment file and back it up securely with your deployment secrets. If unset, encryption derives from `DJANGO_SECRET_KEY`; changing that secret requires re-entering the saved Sparrow token. If using a dedicated SMS key, changing that key also requires re-entering the token. Do not put provider tokens or encryption keys in Git or frontend Vite environment variables.

Sparrow v2 sending uses an HTTPS form POST with token/from/to/text. Credit checks use the provider's documented GET endpoint. HTTP redirects are not followed, requests time out after 15 seconds, responses are bounded, and raw provider response text/URLs are not returned to clients. Known Sparrow errors map to safe messages for invalid token, sender, server IP allowlist, inactive/expired account, invalid recipient and insufficient credit.

Only settings test sends are connected here. Bulk campaigns, birthday automation, and delivery callbacks are not enabled by this change; existing SMS Management operational flows remain demo/local until separately integrated. Test history is stored separately from that demo history. Automated checks mock the provider and do not send real SMS.

Provider references: [Sparrow send API](https://docs.sparrowsms.com/sms/outgoing_sendsms/), [Sparrow credits API](https://docs.sparrowsms.com/sms/outgoing_credits/).
