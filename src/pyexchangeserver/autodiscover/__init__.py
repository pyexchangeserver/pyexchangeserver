"""POX Autodiscover (MS-OXDISCO/MS-OXDSCLI/MS-ASCMD): account-settings discovery."""

from __future__ import annotations

from .pox import (
    SCHEMA_MOBILESYNC,
    SCHEMA_OUTLOOK,
    add_autodiscover_routes,
    build_error_response,
    build_mobilesync_error_response,
    build_mobilesync_response,
    build_outlook_response,
    parse_autodiscover_request,
)

__all__ = [
    "SCHEMA_MOBILESYNC",
    "SCHEMA_OUTLOOK",
    "add_autodiscover_routes",
    "build_error_response",
    "build_mobilesync_error_response",
    "build_mobilesync_response",
    "build_outlook_response",
    "parse_autodiscover_request",
]
