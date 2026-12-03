"""Provision ([MS-ASCMD] 2.2.1.14, [MS-ASPROV]) — device policy handshake.

We run the standard two-phase handshake but issue a *permissive* policy that
requires no device password and never *demand* provisioning: an absent or zero
policy key on later commands is always accepted (the most client-compatible
stance; the research notes iOS copes with a server that never demands
provisioning). The one narrow enforcement — a presented non-zero key we did
not issue draws Status 144 (see transport.stale_policy_key) — only ever
affects clients that provisioned and hold a stale key, which is exactly the
re-provision signal they expect. Phase 1 returns a temporary key + the policy
doc; phase 2 (the client's acknowledgement, carrying a PolicyKey) returns the
permanent key.
"""

from __future__ import annotations

import json
import secrets

from ..wbxml import Element
from .base import EasContext, command

PROVISION_NS = "Provision"
SETTINGS_NS = "Settings"
POLICY_TYPE = "MS-EAS-Provisioning-WBXML"

# Permissive EAS provision settings, in [MS-ASPROV] 2.2.2.28 token order. The
# load-bearing one is DevicePasswordEnabled=0 (no PIN forced on the device).
_PERMISSIVE_SETTINGS: tuple[tuple[str, str], ...] = (
    ("DevicePasswordEnabled", "0"),
    ("AlphanumericDevicePasswordRequired", "0"),
    ("PasswordRecoveryEnabled", "0"),
    ("AttachmentsEnabled", "1"),
    ("MaxDevicePasswordFailedAttempts", "8"),
    ("AllowSimpleDevicePassword", "1"),
    ("AllowStorageCard", "1"),
    ("AllowCamera", "1"),
    ("RequireDeviceEncryption", "0"),
    ("AllowWiFi", "1"),
    ("AllowTextMessaging", "1"),
    ("AllowPOPIMAPEmail", "1"),
    ("AllowBluetooth", "2"),
    ("AllowHTMLEmail", "1"),
    ("MaxEmailAgeFilter", "0"),
    ("AllowBrowser", "1"),
)


def _new_policy_key() -> str:
    return str(secrets.randbelow(2**31) + 1)  # nonzero 31-bit


def _permissive_doc() -> Element:
    doc = Element(PROVISION_NS, "EASProvisionDoc")
    for name, value in _PERMISSIVE_SETTINGS:
        doc.add(Element(PROVISION_NS, name, text=value))
    return doc


def _policy_element(request: Element | None, tag: str) -> str | None:
    """The text of Policies/Policy/<tag> in the request, if present."""
    if request is None:
        return None
    policies = request.find("Policies")
    policy = policies.find("Policy") if policies is not None else None
    element = policy.find(tag) if policy is not None else None
    return element.text if element is not None else None


def _status_only(status: str) -> Element:
    """A Provision error response: root Status, nothing else."""
    response = Element(PROVISION_NS, "Provision")
    response.add(Element(PROVISION_NS, "Status", text=status))
    return response


def _store_device_information(ctx: EasContext) -> bool:
    if ctx.request is None:
        return False
    devinfo = ctx.request.find("DeviceInformation")
    if devinfo is None:
        return False
    fields_container = devinfo.find("Set") or devinfo
    info = {c.tag: c.text for c in fields_container.children if c.text is not None}
    ctx.device.device_info = json.dumps(info)
    return True


@command("Provision")
def handle_provision(ctx: EasContext) -> Element:
    ack_key = _policy_element(ctx.request, "PolicyKey")
    if ack_key is None and _policy_element(ctx.request, "PolicyType") is None:
        # Initial request without provision:PolicyType -> protocol error:
        # global Status 2, nothing else ([MS-ASPROV] 3.2.5.1.1).
        return _status_only("2")
    if ack_key is None and (ctx.request is None or ctx.request.find("DeviceInformation") is None):
        # The initial (phase-1) request must carry settings:DeviceInformation
        # from protocol 14.1 on -> common Status 165 ([MS-ASCMD] R4954,
        # MSASCMD_S21_TC03). The acknowledgement phase is exempt.
        return _status_only("165")
    if ack_key is not None and _policy_element(ctx.request, "Status") == "4":
        # Acknowledgement Status 4 = "device is externally managed"
        # ([MS-ASPROV] 2.2.2.54.2); we don't allow externally managed devices
        # to sync -> common Status 145 ([MS-ASCMD] R4917, MSASCMD_S21_TC14).
        return _status_only("145")
    had_device_info = _store_device_information(ctx)

    response = Element(PROVISION_NS, "Provision")
    if had_device_info:
        di = response.add(Element(SETTINGS_NS, "DeviceInformation"))
        di.add(Element(SETTINGS_NS, "Status", text="1"))
    response.add(Element(PROVISION_NS, "Status", text="1"))

    policies = response.add(Element(PROVISION_NS, "Policies"))
    policy = policies.add(Element(PROVISION_NS, "Policy"))
    policy.add(Element(PROVISION_NS, "PolicyType", text=POLICY_TYPE))
    policy.add(Element(PROVISION_NS, "Status", text="1"))

    key = _new_policy_key()
    ctx.device.policy_key = key
    policy.add(Element(PROVISION_NS, "PolicyKey", text=key))
    if ack_key is None:
        # Phase 1: also send the policy document to be acknowledged.
        policy.add(Element(PROVISION_NS, "Data")).add(_permissive_doc())
    return response
