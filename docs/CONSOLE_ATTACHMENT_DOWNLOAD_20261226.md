# Console Attachment Download

Tracking: [Pocket Ops #43](https://admin.pocketone.app/?ticket=43).

## Root Cause

The Console rendered archived attachment metadata but used the global
`GET /app/v2/artifacts/{media_id}` route for downloads and image previews.
Borrowed browser tokens intentionally cannot access that route. Production
logs and an authenticated public-relay request both returned
`403 SCOPE_FORBIDDEN` for the delivered campaign ZIP.

## Contract

- Remote Console maps the existing artifact URL to
  `GET /app/v2/sessions/{id}/attachments?media_id=...`.
- The existing replay grant protects this route, including token expiration,
  device revocation, grant expiration and relay audience binding.
- The artifact must appear in a retained card's `body.attachments` and belong
  to the store's canonical media session. Knowing a media ID is not sufficient.
- Raw media inventory and global artifact downloads remain forbidden to
  borrowed browser tokens. No filesystem roots are widened.
- The handler serves the archived blob, not a caller-supplied source path.
- Responses use `Content-Disposition: attachment`, `Cache-Control: no-store`
  and `X-Content-Type-Options: nosniff`.
- Each explicit download revalidates access. Inline image cache keys include
  the session. Local clients retain their existing artifact route.
- Existing browser tabs need a page refresh to load the new JavaScript.

## Verification

- `tests/test_session_attachments.py`: exact archived ZIP bytes, missing source,
  cross-session denial, forged card membership, removed cards, arbitrary paths,
  missing/expired/revoked authentication, stale grants, relay audience,
  missing blob and canonical delegation identity.
- `tests/console_attachment_download.test.cjs`: session URL mapping, fresh
  download authorization, image cache scope, hostile URL rejection, local
  compatibility and download errors.
- Regression: session reports, media archive, all Console Python tests and
  all `tests/console*.test.cjs` tests.
- Production acceptance requires authenticated public-relay download with
  SHA-256 matching the original ZIP, ZIP integrity success, and unauthenticated
  denial. A localhost-only check is not acceptance.
