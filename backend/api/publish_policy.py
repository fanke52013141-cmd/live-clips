"""HTTP translation for the main site's publication policy."""
from fastapi import HTTPException

from backend.services.publish_policy import PUBLISH_DISABLED_MESSAGE, external_publish_enabled


def check_external_publish() -> None:
    if not external_publish_enabled():
        raise HTTPException(status_code=403, detail=PUBLISH_DISABLED_MESSAGE)
