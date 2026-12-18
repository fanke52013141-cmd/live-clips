"""Main-site publication is opt-in. This is independent of SliceStudio's dry run."""
import os

PUBLISH_DISABLED_MESSAGE = (
    "服务器未开启对外发布，不能投稿、排期或重试。本地导出仍可使用。"
    "已提交到平台的排期不会自动取消。"
)


class ExternalPublishDisabled(RuntimeError):
    """Non-retryable policy decision, including for work accepted before shutdown."""


def external_publish_enabled() -> bool:
    # Accounts, client parameters and a scheduled date never constitute consent.
    return os.getenv("AUTOCLIP_ENABLE_EXTERNAL_PUBLISH") == "1"


def require_external_publish() -> None:
    if not external_publish_enabled():
        raise ExternalPublishDisabled(PUBLISH_DISABLED_MESSAGE)
