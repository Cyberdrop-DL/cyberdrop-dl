from __future__ import annotations

from typing import ClassVar

from cyberdrop_dl.crawlers._kvs import KernelVideoSharingCrawler, KVSThumbGenerator
from cyberdrop_dl.url_objects import AbsoluteHttpURL


@KVSThumbGenerator("320x180")
class XMegaDriveCrawler(KernelVideoSharingCrawler):
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.xmegadrive.com")
    DOMAIN: ClassVar[str] = "xmegadrive"
    FOLDER_DOMAIN: ClassVar[str] = "XMegaDrive"
