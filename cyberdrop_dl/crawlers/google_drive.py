# SPDX-License-Identifier: GPL-3.0
#
# Licensed under GPL-3.0 as detailed in the root LICENSE file
#
# The code in this file has been adapted from an MIT-licensed source.
# See the MIT License section below for details.
#
# Original code from https://github.com/wkentaro/gdown by Kentaro Wada (wkentaro)
#
# ----------------------------------------------------------------------
# MIT License
# ----------------------------------------------------------------------
#
# Copyright (c) 2015 Kentaro Wada
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, ClassVar

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedDomains, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.network.headers import content_disposition_filename
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.config.crawlers import GoogleDriveConfig
    from cyberdrop_dl.url_objects import ScrapeItem


# This versions numbers and restrictions are not documented and may actually be wrong
# These values are just from personal experience
_KNOWN_FILE_ID_VERSIONS = 0, 1
_DRIVE_ID_LEN = 28  # v0 uses 28, v1 uses 33
_DOCS_ID_LEN = 44  # v1 uses 44. I have not seen v0 doc URL
_DOCS_URL = AbsoluteHttpURL("https://docs.google.com")
_DOC_FORMATS: dict[str, tuple[str, ...]] = {
    "spreadsheets": ("xlsx", "ods", "html", "csv", "tsv"),
    "presentation": ("pptx", "odp"),
    "document": ("docx", "odt", "rtf", "txt", "epub", "pdf", "md", "zip"),
}


def _valid_formats_string() -> str:
    string = ""
    sep = "\n  - "
    for doc, formats in sorted(_DOC_FORMATS.items()):
        default, *others = formats
        string += f"\n\n{doc}:{sep}"
        string += sep.join(sorted((f"{default} (default)", *others)))
    return string


class GoogleDriveCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Files": (
            "/file/d/<file_id>",
            "/download?id=<file_id>",
        ),
        "Folders": (
            "/drive/folders/<folder_id>",
            "/embeddedfolderview/<folder_id>",
            "/embeddedfolderview?id=<folder_id>",
        ),
        "Docs": "/document/d/<file_id>",
        "Sheets": "/spreadsheets/d/<file_id>",
        "Slides": "/presentation/d/<file_id>",
        "**NOTE**": (
            "You can download sheets, slides and docs in a custom format by using it as a query param.\n"
            "ex: https://docs.google.com/document/d/1ZzEzJbemBMPm46O2q5VcGNoPbqDu9AhhUc2djQbvbTY?format=ods\n"
            f"Valid Formats:{_valid_formats_string()}"
        ),
    }
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = "drive.google", "docs.google", "drive.usercontent.google.com"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://drive.google.com")
    DOMAIN: ClassVar[str] = "drive.google"
    FOLDER_DOMAIN: ClassVar[str] = "GoogleDrive"

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        url = scrape_item.url

        def next_to(name: str) -> str | None:
            with contextlib.suppress(ValueError, IndexError):
                return url.parts[url.parts.index(name) + 1]

        if query_id := url.query.get("id"):
            if "embeddedfolderview" in url.parts:
                await self.folder(scrape_item, query_id)
            else:
                await self.file(scrape_item, query_id)

        elif folder_id := (next_to("folders") or next_to("embeddedfolderview")):
            await self.folder(scrape_item, folder_id)

        elif file_id := next_to("d"):
            doc = first if (first := url.parts[1]) in _DOC_FORMATS else None
            await self.file(scrape_item, file_id, doc)

        else:
            raise ValueError

    @error_handling_wrapper
    async def folder(self, scrape_item: ScrapeItem, folder_id: str) -> None:
        embeded_folder_url = (self.PRIMARY_URL / "embeddedfolderview").with_query(id=folder_id)
        soup = await self.request_soup(embeded_folder_url)

        folder_name = await css.aselect_text(soup, "title")
        title = self.create_title(folder_name, folder_id)
        scrape_item.setup_as_album(title, album_id=folder_id)

        sleep = aio.periodic_sleep(100)
        urls = await self.extr_urls(soup, "div.flip-entry-info > a[href]")
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item))
            await sleep()

    @error_handling_wrapper
    async def file(self, scrape_item: ScrapeItem, file_id: str = "", doc: str | None = None) -> None:
        version = int(file_id[0])
        if version not in _KNOWN_FILE_ID_VERSIONS:
            msg = f"{scrape_item.url} has an unknown file_id {version = }. Falling back to download as normal file"
            self.log.warning(msg)
            await self._drive_file(scrape_item, file_id)

        elif len(file_id) < _DRIVE_ID_LEN:
            msg = f"{scrape_item.url} has an invalid file_id. Needs to be at least {_DRIVE_ID_LEN} long"
            self.log.error(msg)
            raise ScrapeError.unknown_url()

        elif len(file_id) < _DOCS_ID_LEN:
            await self._drive_file(scrape_item, file_id)

        else:
            await self._docs_file(scrape_item, file_id, doc)

    async def _drive_file(self, scrape_item: ScrapeItem, file_id: str) -> None:
        scrape_item.url = self.PRIMARY_URL / "file/d" / file_id
        export_url = (self.PRIMARY_URL / "uc").with_query(id=file_id, export="download", confirm="True")
        await self._file(scrape_item, export_url)

    @error_handling_wrapper
    async def _docs_file(self, scrape_item: ScrapeItem, file_id: str, doc: str | None) -> None:
        if not doc:
            open_url = (_DOCS_URL / "open").with_query(id=file_id)
            url = await self.request_redirect(open_url)
            if (first := url.parts[1]) in _DOC_FORMATS:
                doc = first

        if not doc:
            raise ScrapeError(422, "Unable to identify google docs file type")

        q_format = scrape_item.url.query.get("format")
        proper_format = _get_proper_doc_format(doc, q_format, self.config.crawlers.google_drive)
        if q_format and q_format != proper_format:
            msg = f"{scrape_item.url} with {q_format = } is not valid. Falling back to {proper_format}"
            self.log.warning(msg)

        scrape_item.url = (_DOCS_URL / doc / "d" / file_id).with_query(format=proper_format)
        export_url = (_DOCS_URL / doc / "export").with_query(id=file_id, format=proper_format)
        await self._file(scrape_item, export_url)

    @error_handling_wrapper
    async def _file(self, scrape_item: ScrapeItem, export_url: AbsoluteHttpURL) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        link, name = await self._get_file_info(export_url)
        filename, ext = self.get_filename_and_ext(name)
        await self.handle_file(scrape_item.url, scrape_item, name, ext, debrid_link=link, custom_filename=filename)

    async def _get_file_info(self, export_url: AbsoluteHttpURL) -> tuple[AbsoluteHttpURL, str]:
        # Use POST request to bypass "file is too large to scan. Would you still like to download this file" warning
        method = "GET" if export_url.host == _DOCS_URL.host else "POST"

        async with self.request(export_url, method=method) as resp:
            assert resp.ok
            assert "html" not in resp.content_type

        return resp.url, content_disposition_filename(resp.headers)


def _get_proper_doc_format(doc: str, query_format: str | None, config: GoogleDriveConfig) -> str:
    if query_format:
        valid_formats = _DOC_FORMATS[doc]
        if query_format in valid_formats:
            return query_format

    match doc:
        case "spreadsheets":
            return config.default_formats.sheets
        case "presentation":
            return config.default_formats.slides
        case "document":
            return config.default_formats.docs
        case _:
            raise ValueError(doc)
