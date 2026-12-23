"""
Main SAPI client for Blue Billywig.

Usage::

    from bb_sapi import SapiClient

    client = SapiClient(
        base_url="https://mypublication.bbvms.com",
        shared_secret="123-0123456789abcdef0123456789abcdef",
    )

    # Analytics
    body = client.analytics.views("mediaclip", "2026-01-01", "2026-03-31")

    # Generic entity operations
    clip = client.get("mediaclip", "12345")
    results = client.list("mediaclip", limit=10, sort="createddate DESC")
"""
from __future__ import annotations

import time
from typing import Any, Optional

import requests

from bb_sapi._types import JsonDicts, StrList
from bb_sapi.auth import HotpAuth
from bb_sapi.entities.analytics import Analytics
from bb_sapi.entities.lineitem import LineItem
from bb_sapi.entities.mediaclip import MediaClip
from bb_sapi.exceptions import (
    SapiAnalyticsError,
    SapiAuthError,
    SapiClientError,
    SapiError,
    SapiHTTPError,
    SapiNotFoundError,
    SapiServerError,
)
from bb_sapi.upload import TusUploader, UploadResult, UploadStatus

# Analytics base path (separate subdomain/path from regular SAPI)
_ANALYTICS_PATH = "/sapi/analytics"
_JWT_TTL = 3300  # re-fetch JWT ~55 minutes before 1-hour expiry

# The entity names that SAPI serves with its playlist controller. An update of
# one creates a new playlist when the body has no id, whatever the URL says.
_PLAYLIST_ENTITIES = frozenset({"playlist", "mediacliplist", "cliplist", "preset"})


class SapiClient:
    """
    Synchronous Blue Billywig SAPI client.

    Args:
        base_url:      Publication base URL, e.g. ``"https://mypub.bbvms.com"``.
        shared_secret: HOTP shared secret in ``"{id}-{hex_secret}"`` format.
        timeout:       HTTP request timeout in seconds (default 30).
        session:       Optional :class:`requests.Session` (e.g. for testing).
    """

    def __init__(
        self,
        base_url: str,
        shared_secret: str,
        *,
        timeout: int = 30,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._auth = HotpAuth(shared_secret)
        self._timeout = timeout
        self._session = session or requests.Session()
        self._session.headers.update({"Accept": "application/json"})

        # JWT cache
        self._jwt: Optional[str] = None
        self._jwt_fetched_at: float = 0.0

        # Sub-clients
        self.analytics = Analytics(self)
        self.mediaclip = MediaClip(self)
        self.lineitem = LineItem(self)
        self._uploader = TusUploader(self)

    # ------------------------------------------------------------------
    # Generic entity operations
    # ------------------------------------------------------------------


    @property
    def base_url(self) -> str:
        """The publication base URL, without a trailing slash."""
        return self._base_url

    def get(
        self,
        entity: str,
        entity_id: str | int,
        *,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Fetch a single entity by ID."""
        return self._sapi_request("GET", f"/sapi/{entity}/{entity_id}", params=params)

    def list(
        self,
        entity: str,
        *,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        sort: Optional[str] = None,
        filters: Optional[dict[str, str]] = None,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """
        List entities with optional filtering, sorting, and pagination.

        Args:
            entity:  Entity type, e.g. ``"mediaclip"``.
            limit:   Maximum number of results.
            offset:  Number of results to skip.
            sort:    Sort expression, e.g. ``"createddate DESC"``.
            filters: Additional filter key-value pairs.
            params:  Raw extra query parameters (merged last).
        """
        p: dict[str, str] = {}
        if limit is not None:
            p["limit"] = str(limit)
        if offset is not None:
            p["offset"] = str(offset)
        if sort is not None:
            p["sort"] = sort
        if filters:
            p.update(filters)
        if params:
            p.update(params)
        return self._sapi_request("GET", f"/sapi/{entity}", params=p)

    def search(
        self,
        query: str,
        *,
        entity_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        fields: Optional[str] = None,
        filters: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """
        Full-text search across entity types.

        Args:
            query:       Solr query string, e.g. ``"*:*"`` or ``"id:12345"``.
            entity_type: Restrict to a single entity class (e.g. ``"MediaClip"``).
            limit:       Maximum results.
            offset:      Results to skip.
            fields:      Comma-separated fields to return.
            filters:     Additional filter key-value pairs.
        """
        p: dict[str, str] = {"q": query}
        if entity_type:
            p["className[]"] = entity_type
        if limit is not None:
            p["limit"] = str(limit)
        if offset is not None:
            p["offset"] = str(offset)
        if fields:
            p["fields"] = fields
        if filters:
            p.update(filters)
        return self._sapi_request("GET", "/papi/search", params=p)

    def create(
        self,
        entity: str,
        data: dict[str, Any],
        *,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Create a new entity (POST to ``/sapi/{entity}/new``)."""
        return self._sapi_request("POST", f"/sapi/{entity}/new", json=data, params=params)

    def update(
        self,
        entity: str,
        entity_id: str | int,
        data: dict[str, Any],
        *,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """
        Update an existing entity (PUT to ``/sapi/{entity}/{id}``).

        SAPI does not keep every field that is left out. For a playlist, send
        at least ``listtype``, ``status``, ``cat`` and the contents (``items``
        or the query) with every update; for a channel, send ``status`` (see
        the README).
        """
        if entity in _PLAYLIST_ENTITIES:
            data = {**data, "id": str(entity_id)}
        return self._sapi_request("PUT", f"/sapi/{entity}/{entity_id}", json=data, params=params)

    def delete(
        self,
        entity: str,
        entity_id: str | int,
        *,
        purge: bool = False,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """
        Delete an entity.

        Args:
            purge: For mediaclips, permanently purge instead of soft-delete.
        """
        p: dict[str, str] = {}
        if purge:
            p["purge"] = "true"
        if params:
            p.update(params)
        return self._sapi_request("DELETE", f"/sapi/{entity}/{entity_id}", params=p or None)

    def action(
        self,
        entity: str,
        entity_id: str | int,
        action_name: str,
        *,
        method: str = "GET",
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Call an action on a specific entity (``/sapi/{entity}/{id}/{action}``)."""
        return self._sapi_request(
            method, f"/sapi/{entity}/{entity_id}/{action_name}", json=data, params=params
        )

    def entity_action(
        self,
        entity: str,
        action_name: str,
        *,
        method: str = "GET",
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Call an entity-level action without ID (``/sapi/{entity}/{action}``)."""
        return self._sapi_request(
            method, f"/sapi/{entity}/{action_name}", json=data, params=params
        )

    def versions(self, entity: str, entity_id: str | int) -> JsonDicts:
        """
        Return the version history for any entity that supports it, newest first.

        Most SAPI entities support ``/sapi/{entity}/{id}/versions``, including
        ``lineitem``, ``mediaclip``, ``playout``, ``player``, etc.

        Each entry contains at least ``id``, ``date``, and ``isLatest``.
        """
        body = self.action(entity, entity_id, "versions")
        if isinstance(body, list):
            return body
        items = body.get("items")
        if items is None:
            raise SapiError(
                f"Unexpected versions response for {entity}/{entity_id}: "
                f"expected list or dict with 'items', got {type(body).__name__} "
                f"with keys: {list(body.keys()) if isinstance(body, dict) else '?'}"
            )
        return items

    def raw_request(
        self,
        path: str,
        *,
        method: str = "GET",
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """Arbitrary SAPI request for any endpoint not covered above."""
        return self._sapi_request(method, path, json=data, params=params)

    # ------------------------------------------------------------------
    # TUS file uploads
    # ------------------------------------------------------------------

    def upload_file(
        self,
        file_path: str,
        *,
        title: Optional[str] = None,
        use_type: Optional[str] = None,
        mediaclip_id: Optional[str | int] = None,
        on_progress=None,
    ) -> "UploadResult":
        """
        Upload a file (image, video, audio, subtitle, document) via TUS.

        Does NOT create a mediaclip entity first. Useful for creatives,
        thumbnails, and subtitle files. For full mediaclip creation use
        :meth:`create_mediaclip`.

        Args:
            file_path:    Path to the local file.
            title:        Display name to set on ``mediaclip_id`` once the
                          upload lands. Requires ``mediaclip_id``.
            use_type:     ``"commercial"`` (creative) or ``"editorial"``
                          (content), set on ``mediaclip_id`` once the upload
                          lands. Requires ``mediaclip_id``.
            mediaclip_id: Attach the uploaded file to an existing MediaClip.
            on_progress:  Optional ``(bytes_uploaded, total_bytes)`` callback.

        Returns:
            :class:`~bb_sapi.upload.UploadResult`

        Raises:
            SapiError: If ``title`` or ``use_type`` is given without
                ``mediaclip_id`` — there would be no entity to set them on.
        """
        return self._uploader.upload_file(
            file_path,
            title=title,
            use_type=use_type,
            mediaclip_id=mediaclip_id,
            on_progress=on_progress,
        )

    def create_mediaclip(
        self,
        file_path: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[StrList] = None,
        use_type: str = "editorial",
        status: str = "draft",
        extra_fields: Optional[dict[str, Any]] = None,
        on_progress=None,
    ) -> "UploadResult":
        """
        Full mediaclip creation workflow: create entity → TUS → S3 → complete.

        Args:
            file_path:    Path to the local media file.
            title:        Display title (defaults to filename without extension).
            description:  Optional description.
            tags:         Optional list of tags.
            use_type:     ``"editorial"`` (content) or ``"commercial"`` (creative).
            status:       Status applied once the upload lands: ``"draft"``
                          (default) or ``"published"``. The clip is always
                          created as a draft first, so a failed upload cannot
                          leave a published clip with no media.
            extra_fields: Additional fields for the mediaclip entity. These
                          override every derived and explicit field above,
                          except ``status``, which is refused: pass ``status``.
            on_progress:  Optional ``(bytes_uploaded, total_bytes)`` callback.

        Returns:
            :class:`~bb_sapi.upload.UploadResult` including ``mediaclip_id``.
        """
        return self._uploader.create_mediaclip(
            file_path,
            title=title,
            description=description,
            tags=tags,
            use_type=use_type,
            status=status,
            extra_fields=extra_fields,
            on_progress=on_progress,
        )

    def upload_status(self, tus_upload_id: str) -> "UploadStatus":
        """
        Report how much of an in-flight TUS upload S3 already holds.

        Use it to resume an interrupted upload without re-sending parts that
        already landed.
        """
        return self._uploader.upload_status(tus_upload_id)

    def sign_part(self, tus_upload_id: str, part_number: int) -> str:
        """Get a fresh presigned URL for one part, e.g. after the original expired."""
        return self._uploader.sign_part(tus_upload_id, part_number)

    def abort_upload(self, tus_upload_id: str) -> None:
        """
        Abort an upload and release the S3 parts already stored for it.

        Failed uploads abort themselves; call this to clean up after a crash,
        or when an error message tells you to.
        """
        return self._uploader.abort_upload(tus_upload_id)

    # ------------------------------------------------------------------
    # JWT / Bearer auth (for /v1 endpoints such as ad-stats)
    # ------------------------------------------------------------------

    def get_jwt(self, *, force_refresh: bool = False) -> str:
        """
        Obtain a JWT for Bearer-auth on ``/v1`` endpoints (e.g. ad-stats API).

        The token is cached and auto-refreshed after ~55 minutes.
        """
        if not force_refresh and self._jwt and (time.time() - self._jwt_fetched_at) < _JWT_TTL:
            return self._jwt

        body = self._sapi_request("GET", "/sapi/auth/token")
        token = body.get("token") or body.get("jwt") or body.get("access_token")
        if not token:
            raise SapiAuthError(
                0,
                f"Unexpected JWT response — expected 'token'/'jwt'/'access_token' key, "
                f"got keys: {list(body.keys())}",
            )
        self._jwt = token
        self._jwt_fetched_at = time.time()
        return self._jwt

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _sapi_request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, str]] = None,
        json: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Send an authenticated request to the regular SAPI and return parsed JSON."""
        url = self._base_url + path
        headers = self._auth.headers()
        resp = self._session.request(
            method,
            url,
            params=params,
            json=json,
            headers=headers,
            timeout=self._timeout,
        )
        return self._handle_response(resp)

    def _analytics_request(
        self,
        path: str,
        params: dict[str, str],
    ) -> dict[str, Any]:
        """
        Send an authenticated request to the analytics API.

        The analytics endpoint is ``{base_url}/sapi/analytics/{path}``.
        Errors are signalled by ``{"success": false, "error": "..."}`` bodies.
        """
        url = f"{self._base_url}{_ANALYTICS_PATH}/{path}"
        headers = self._auth.headers()
        resp = self._session.get(
            url,
            params=params,
            headers=headers,
            timeout=self._timeout,
        )
        body = self._handle_response(resp)
        if not body.get("success", True):
            raise SapiAnalyticsError(body.get("error", repr(body)))
        return body

    @staticmethod
    def _handle_response(resp: requests.Response) -> dict[str, Any]:
        status = resp.status_code
        url = resp.url

        if status in (401, 403):
            raise SapiAuthError(status, "Unauthorized" if status == 401 else "Forbidden", url)
        if status == 404:
            raise SapiNotFoundError(status, "Not Found", url)
        if status >= 400:
            # The body is not guaranteed to be a JSON object — a bare array or
            # scalar would make .get() raise and mask the real HTTP error.
            try:
                body = resp.json()
                msg = (body.get("error") if isinstance(body, dict) else None) or resp.text
            except ValueError:
                msg = resp.text
            if status < 500:
                raise SapiClientError(status, msg, url)
            raise SapiServerError(status, msg, url)

        try:
            return resp.json()
        except ValueError as exc:
            content_type = resp.headers.get("Content-Type", "unknown")
            raise SapiHTTPError(
                status,
                f"Non-JSON response (Content-Type: {content_type}): {resp.text[:500]}",
                url,
            ) from exc
