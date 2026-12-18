# Per-user Google Drive access

SISTER supports connecting a separate Google Drive account for each signed-in user. The personal connection is separate from the shared company Drive credentials used by report sharing and unit dossiers.

## Configure Google OAuth

1. Enable the Google Drive API in the Google Cloud project used by the app.
2. Configure an OAuth consent screen and create a Web application OAuth client.
3. Add these authorized redirect URIs to the OAuth Web client:

   ```text
   http://localhost:8025/auth/google/drive/callback
   http://127.0.0.1:8025/auth/google/drive/callback
   https://sister-service-flkilot47q-ew.a.run.app/auth/google/drive/callback
   ```

   Local and staging profiles use the local callback while started with `scripts/start.sh` (default port 8025). The production callback uses the Cloud Run service URL. Register any custom domain callback separately if production is opened through a custom domain.

4. Configure the client ID and secret in the SISTER environment (prefer the environment-specific SISTER names):

   ```text
   SISTER_GOOGLE_DRIVE_CLIENT_ID=...
   SISTER_GOOGLE_DRIVE_CLIENT_SECRET=...
   SISTER_GOOGLE_DRIVE_REDIRECT_URI=https://<sister-host>/auth/google/drive/callback
   SISTER_GOOGLE_DRIVE_TOKEN_SECRET=...
   ```

   `SISTER_GOOGLE_DRIVE_TOKEN_SECRET` must be the same in every profile connected to the shared database. It encrypts user refresh tokens independently of each environment's session secret. If the SISTER-specific client settings are absent, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are used. The existing company Drive refresh token is not used for personal connections.

5. Apply the Alembic migration before deploying the app:

   ```text
   20261218_user_google_drive_oauth
   ```

## User flow and API

- Visit `/settings/google-drive` while signed in to connect or disconnect the account.
- `GET /auth/google/drive/connect` starts Google's consent flow.
- `GET /auth/google/drive/status` reports the current user's connection state and granted scopes.
- `POST /settings/google-drive/disconnect` revokes the grant and removes its local token record. Browser forms include SISTER's CSRF token.

The requested scopes are `openid`, `email`, and `https://www.googleapis.com/auth/drive.file`. The Drive scope is limited to files created by SISTER or explicitly opened/shared with it; this does not grant blanket access to all existing Drive files.

OAuth refresh tokens are encrypted at rest using `SISTER_GOOGLE_DRIVE_TOKEN_SECRET`. Drive code should obtain a user's refreshed credentials through `get_google_drive_credentials(request, user_id)` in `sister.google_drive_oauth`; it returns `None` when that user has not connected Drive.

```python
from googleapiclient.discovery import build

from sister.google_drive_oauth import get_google_drive_credentials

credentials = await get_google_drive_credentials(request, str(user.id))
if credentials is None:
    # Ask the user to visit /settings/google-drive first.
    ...
drive = build("drive", "v3", credentials=credentials)
```
