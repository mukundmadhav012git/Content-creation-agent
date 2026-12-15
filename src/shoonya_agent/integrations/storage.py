"""Media storage: local disk for development, S3 in production (with presigned URLs for review and Instagram)."""

from __future__ import annotations

import shutil
from pathlib import Path


class LocalStorage:
    def __init__(self, media_dir: str, public_base_url: str):
        self.root = Path(media_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.base = public_base_url.rstrip("/")

    def save(self, path: str, key: str) -> str:
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        if Path(path).resolve() != dest:
            shutil.copyfile(path, dest)
        return key

    def url(self, key: str) -> str:
        return f"{self.base}/media/{key}"


class S3Storage:
    def __init__(self, bucket: str, region: str):
        import boto3

        self.bucket = bucket
        self.s3 = boto3.client("s3", region_name=region)

    def save(self, path: str, key: str) -> str:
        content_type = "video/mp4" if key.endswith(".mp4") else "image/jpeg"
        self.s3.upload_file(path, self.bucket, key, ExtraArgs={"ContentType": content_type})
        return key

    def url(self, key: str, expires: int = 86400) -> str:
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
                                              ExpiresIn=expires)
