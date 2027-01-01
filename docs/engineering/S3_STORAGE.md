# Media storage: public (CloudFront) and private (presigned) S3

Bucket `dinebook-media-storage` (`ap-southeast-2`) stays **Block Public Access ON**. One bucket, two prefixes:

| Prefix | What | Who can read | How |
|---|---|---|---|
| `public/` | menu/food images, avatars, restaurant branding + interior images, campaign banners | anyone | `https://<AWS_CLOUDFRONT_DOMAIN>/public/...` (CloudFront + OAC) |
| `private/` | FSSAI, business registration, GST, owner identity documents | admins; the owning manager | backend-authorised, 5-minute presigned URL, or streamed by the admin preview endpoint |
| `dinebook/` | legacy objects from before the split | nobody (until migrated) | run `app/scripts/migrate_media_prefixes.py` |

CloudFront's bucket policy grants only `public/*`, so a known `private/...` key still returns 403 through both CloudFront and S3.

## Code map
- `app/core/storage.py` is the only entry point: `upload_public_file`, `upload_private_file`, `generate_public_url`,
  `generate_private_download_url`, `read_private_file`, `file_exists`, `delete_file`. It owns prefixes,
  folder/key validation (no traversal, no `public/`/`private/` in caller folders), magic-byte MIME checks,
  a 10 MiB hard ceiling and unique `<uuid4 hex>.<ext>` keys.
- `app/core/s3.py` (production) and `app/core/cloudinary.py` (`DEBUG=true`) are thin backends.
- `app/services/restaurant_documents.py` scopes every document lookup to a restaurant the caller is allowed to
  see, then presigns or streams it. A document from another restaurant returns 404.
- The DB stores object **keys** for private documents (`restaurant_documents.file_path = private/...`).
  Public media keeps its existing URL columns (now CloudFront URLs) plus the key in `*_public_id`.
  No schema change was needed.

## Endpoints
- `GET /api/admin/managers/requests/{manager_id}/documents/{document_id}/download-url` (admin) returns `{url, expires_in}`
- `GET /api/admin/managers/requests/{manager_id}/documents/{document_id}/preview` (admin) streams the document inline
- `GET /api/manager/profile/documents/{document_id}/download-url` (owning manager) returns `{url, expires_in}`
- Admin listings return `file_path: null, is_private: true` for private documents. Branding still returns its URL.

## AWS Console setup (one time)

### 1. CloudFront distribution with OAC
1. CloudFront → **Create distribution**.
2. **Origin domain**: pick `dinebook-media-storage.s3.ap-southeast-2.amazonaws.com` (the S3 REST endpoint, not a website endpoint).
3. **Origin access**: *Origin access control settings (recommended)* → **Create new OAC**. Set signing behaviour to
   *Sign requests (recommended)* and origin type to *S3*. Do **not** let the console "update the bucket policy" with a broader
   statement; use the policy below instead.
4. **Default cache behaviour**:
   - Viewer protocol policy: **Redirect HTTP to HTTPS** (or *HTTPS only*).
   - Allowed HTTP methods: **GET, HEAD**.
   - Cache policy: **CachingOptimized**. Keys are unique per upload, so long caching is safe.
5. Default root object: leave empty. WAF and price class are up to you.
6. Create it, then copy the distribution **ARN** and its **domain name** (`dxxxxxxxxxxxx.cloudfront.net`).
7. Optional custom domain (e.g. `media.dinebook.arjun-aj.in`): add it as an alternate domain name, with an ACM certificate
   issued in **us-east-1** and a DNS CNAME pointing at the distribution.

### 2. Bucket policy (S3 → bucket → Permissions → Bucket policy)
Replace `ACCOUNT_ID` and `DISTRIBUTION_ID`. This grants access **only** to that distribution, and **only** for `public/*`.
There is no anonymous `s3:GetObject`, so Block Public Access stays on.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AllowCloudFrontReadPublicPrefixOnly",
      "Effect": "Allow",
      "Principal": { "Service": "cloudfront.amazonaws.com" },
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::dinebook-media-storage/public/*",
      "Condition": {
        "StringEquals": {
          "AWS:SourceArn": "arn:aws:cloudfront::ACCOUNT_ID:distribution/DISTRIBUTION_ID"
        }
      }
    },
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::dinebook-media-storage",
        "arn:aws:s3:::dinebook-media-storage/*"
      ],
      "Condition": { "Bool": { "aws:SecureTransport": "false" } }
    }
  ]
}
```

### 3. Bucket settings to confirm
- **Block Public Access**: all four settings **On**.
- **Object Ownership**: *Bucket owner enforced* (ACLs disabled).
- **Default encryption**: SSE-S3. Uploads also send `ServerSideEncryption=AES256`.
- **CORS**: not needed. Presigned links open as top-level navigations, and images load through CloudFront.

### 4. IAM role `DineBookEC2S3Role`
The existing `PutObject / GetObject / DeleteObject / ListBucket / GetBucketLocation` permissions are enough: presigning,
`HeadObject` and the migration's `CopyObject` all use those actions. If the policy uses `Resource: "*"`, tighten it to
`arn:aws:s3:::dinebook-media-storage` (ListBucket, GetBucketLocation) and `arn:aws:s3:::dinebook-media-storage/*` (object actions).
Presigned URLs are signed with the role's temporary credentials, so a link also dies when those credentials rotate, which can happen before the 5 minutes are up.

## Environment (`.env` on EC2; never committed)
```
DEBUG=false
AWS_REGION=ap-southeast-2
AWS_S3_BUCKET_NAME=dinebook-media-storage
AWS_CLOUDFRONT_DOMAIN=dxxxxxxxxxxxx.cloudfront.net
AWS_PRIVATE_URL_EXPIRY_SECONDS=300
```
`AWS_CLOUDFRONT_DOMAIN` is a bare host without `https://`. With `APP_ENV=production` and S3 storage, the API refuses to start without it, so public URLs are never stored as direct (403) bucket URLs. Leave `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` unset so boto3 uses the instance role.

## Deploy on EC2
```bash
cd ~/DineBookBackend                  # your checkout path
git pull
venv/bin/pip install -r requirements.txt
nano .env                             # add AWS_CLOUDFRONT_DOMAIN / AWS_PRIVATE_URL_EXPIRY_SECONDS; remove AWS access keys
venv/bin/alembic upgrade head         # this change adds no migration; keeps the schema current
sudo systemctl restart dinebook-api   # your API unit name; restart the Celery worker too if enabled
```

Migrate legacy objects and rows. Always dry-run first:
```bash
venv/bin/python -m app.scripts.migrate_media_prefixes           # lists every planned copy
venv/bin/python -m app.scripts.migrate_media_prefixes --apply   # copies objects, rewrites rows, keeps originals
```
Once images and admin document previews are verified, remove the old objects:
```bash
aws s3 rm s3://dinebook-media-storage/dinebook/ --recursive --dryrun   # review, then re-run without --dryrun
```

Deploy the frontend too. Admin "Submitted documents" links now request a download URL instead of using `file_path`.

## Verify
```bash
curl -sI https://dxxxxxxxxxxxx.cloudfront.net/public/<key>.png    # 200
curl -sI https://dxxxxxxxxxxxx.cloudfront.net/private/<key>.pdf   # 403
curl -sI https://dinebook-media-storage.s3.ap-southeast-2.amazonaws.com/private/<key>.pdf   # 403
```
