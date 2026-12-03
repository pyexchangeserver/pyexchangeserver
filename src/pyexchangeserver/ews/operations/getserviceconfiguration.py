"""GetServiceConfiguration ([MS-OXWCONFIG] §3.1.4.1) — a static "off" client configuration.

The Outlook-for-Mac / macOS EWS clients probe this op at startup. The answer is the envelope the
specification gives (§4.2): ``m:GetServiceConfigurationResponse`` carries ``ResponseClass`` and
``m:ResponseCode`` itself, and its ``m:ResponseMessages`` holds ONE
``m:ServiceConfigurationResponseMessageType`` per requested configuration name (that is the
element's literal name in the schema), each holding exactly the one configuration it answers --
``m:MailTipsConfiguration`` / ``m:UnifiedMessagingConfiguration`` /
``m:ProtectionRulesConfiguration`` / ``m:PolicyNudgeRulesConfiguration`` in the MESSAGES namespace,
whose children are ``t:`` members of the types schema. (The first version of this handler put one
``GetServiceConfigurationResponseMessage`` around ``t:`` stanzas, which no client reading by the
real names could find.)

What is reported is the honest state of this server: MailTips disabled (there is no MailTips
engine, ``GetMailTips`` is not implemented), no Unified Messaging, no protection rules, no DLP
policy-nudge rules. The server's own mail domains are listed as the organisation's internal
domains. Every member the schema makes mandatory is present, so the answer is schema-valid, and a
client that reads it gets "off" for each feature instead of failing to parse.

``m:RequestedConfiguration`` lists ``m:ConfigurationName`` elements (their type is an XML list, so
one element may name several); an absent or empty list means "MailTips" -- the macOS/Outlook
startup probe's actual ask. A name outside the schema's four draws an Error message of its own
rather than being skipped. ``m:ActingAs`` (the mailbox the settings are for) is not used: the
answer does not vary by mailbox.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...store import User, UserAddress
from ..soap import first_child, local_name, response_head
from .base import EwsContext, operation

#: How often, in whole hours, a client should ask for protection rules again
#: ([MS-OXWCONFIG] ProtectionRulesServiceConfiguration RefreshInterval).
_PROTECTION_RULES_REFRESH_HOURS = 24


def local_domains(session: Session) -> list[str]:
    """The distinct domains of every active user's addresses (primary and aliases), sorted."""
    addresses = [
        *session.scalars(select(User.primary_address).where(User.is_active.is_(True))),
        *session.scalars(
            select(UserAddress.address)
            .join(User, User.id == UserAddress.user_id)
            .where(User.is_active.is_(True))
        ),
    ]
    domains = {a.rsplit("@", 1)[1].strip().lower() for a in addresses if "@" in a}
    return sorted(domain for domain in domains if domain)


def _internal_domains(session: Session) -> str:
    """``t:InternalDomains``: a ``t:Domain`` per local domain (subdomains are not included)."""
    domains = "".join(
        f'<t:Domain Name={quoteattr(domain)} IncludeSubdomains="false"/>'
        for domain in local_domains(session)
    )
    return f"<t:InternalDomains>{domains}</t:InternalDomains>"


def _mail_tips(session: Session) -> str:
    # t:MailTipsServiceConfiguration: the sequence is fixed and every member mandatory.
    return (
        "<m:MailTipsConfiguration>"
        "<t:MailTipsEnabled>false</t:MailTipsEnabled>"
        "<t:MaxRecipientsPerGetMailTipsRequest>100</t:MaxRecipientsPerGetMailTipsRequest>"
        "<t:MaxMessageSize>26214400</t:MaxMessageSize>"
        "<t:LargeAudienceThreshold>25</t:LargeAudienceThreshold>"
        "<t:ShowExternalRecipientCount>true</t:ShowExternalRecipientCount>"
        f"{_internal_domains(session)}"
        "<t:PolicyTipsEnabled>false</t:PolicyTipsEnabled>"
        "<t:LargeAudienceCap>200</t:LargeAudienceCap>"
        "</m:MailTipsConfiguration>"
    )


def _unified_messaging(_session: Session) -> str:
    return (
        "<m:UnifiedMessagingConfiguration>"
        "<t:UmEnabled>false</t:UmEnabled>"
        "<t:PlayOnPhoneDialString></t:PlayOnPhoneDialString>"
        "<t:PlayOnPhoneEnabled>false</t:PlayOnPhoneEnabled>"
        "</m:UnifiedMessagingConfiguration>"
    )


def _protection_rules(session: Session) -> str:
    return (
        f'<m:ProtectionRulesConfiguration RefreshInterval="{_PROTECTION_RULES_REFRESH_HOURS}">'
        "<t:Rules/>"
        f"{_internal_domains(session)}"
        "</m:ProtectionRulesConfiguration>"
    )


def _policy_nudges(_session: Session) -> str:
    return "<m:PolicyNudgeRulesConfiguration/>"


#: t:ServiceConfigurationType's four names -> the configuration element that answers each.
_CONFIGURATION_BY_NAME = {
    "MailTips": _mail_tips,
    "UnifiedMessagingConfiguration": _unified_messaging,
    "ProtectionRules": _protection_rules,
    "PolicyNudges": _policy_nudges,
}


def _requested_configuration_names(request: Element) -> tuple[str, ...]:
    """The requested configuration names in order, defaulting to MailTips alone.

    Each ``ConfigurationName`` is an XML list (whitespace-separated names), in whatever namespace
    the client wrote the element (the specification's example puts it in the messages namespace,
    some clients use ``t:``).
    """
    requested = first_child(request, "RequestedConfiguration")
    names: list[str] = []
    if requested is not None:
        for child in requested:
            if local_name(child.tag) == "ConfigurationName" and child.text:
                names.extend(child.text.split())
    return tuple(dict.fromkeys(names)) or ("MailTips",)


def _message(name: str, session: Session) -> str:
    build = _CONFIGURATION_BY_NAME.get(name)
    if build is None:
        head = response_head(
            "Error", "ErrorInvalidRequest", f"{name!r} is not a service configuration name."
        )
        return (
            '<m:ServiceConfigurationResponseMessageType ResponseClass="Error">'
            f"{head}</m:ServiceConfigurationResponseMessageType>"
        )
    return (
        '<m:ServiceConfigurationResponseMessageType ResponseClass="Success">'
        f"{response_head('Success', 'NoError')}"
        f"{build(session)}"
        "</m:ServiceConfigurationResponseMessageType>"
    )


@operation("GetServiceConfiguration")
def handle_get_service_configuration(ctx: EwsContext) -> str:
    messages = "".join(
        _message(name, ctx.session) for name in _requested_configuration_names(ctx.request)
    )
    return (
        '<m:GetServiceConfigurationResponse ResponseClass="Success">'
        f"{response_head('Success', 'NoError')}"
        f"<m:ResponseMessages>{messages}</m:ResponseMessages>"
        "</m:GetServiceConfigurationResponse>"
    )
