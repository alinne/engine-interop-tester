"""Checks on authenticated Engine projections for a single published ISO read.

Only Engine assigns privileges. These checks can refuse an unexpected connection
or role, never authorize an operation or issue a credential.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re
import uuid


# Independent pins of the generated templates. A reader never follows a changed
# projection even if the old operation ID and placeholder survive.
_ROUTES = {
    "inspect": ("media.artifacts.inspect", "GET", "668759e8e165f219a4e25f5f3a93d523f4fb5a4a0d50cc1358d0ba4d61732aeb"),
    "dicomCatalog": ("media.dicom.verified-catalog.read", "POST",
                     "cf6a5cdc1af9a26877f3daa06a308fe67a36c94f1bbc357cd78825e1a0ced4b8"),
    "dicomFrame": ("media.dicom.verified-frame.read", "POST",
                   "e1a46c401c7f0eb6680c1290b7b90d6c6a85fbbc1a1a793824d4b9d118445f79"),
}
# Keep the published-artifact profiles aligned with EngineDicomHTTPAuthenticationProfile
# and ProtectedAppHostSessionProfile. This check never opens an app-host session.
_READERS = {
    "dicomCatalog": ("isolated-dicom-catalog", "DicomCatalogReader", "media-artifact.dicom-catalog.read"),
    "dicomFrame": ("isolated-dicom-frame", "DicomFrameReader", "media-artifact.dicom-frame.read"),
}
_RESERVED_PRINCIPALS = {"isolated-iso-publisher", *(profile[0] for profile in _READERS.values())}
_RESERVED_ROLES = {"mediaartifactpublisher", "dicomselectedoriginalreader",
                   *(profile[1].casefold() for profile in _READERS.values())}
_MEDICAL_SCOPES = {profile[2] for profile in _READERS.values()}


def reviewed(slot, operation):
    identity, method, digest = _ROUTES[slot]
    path = operation.get("path")
    return (operation.get("visibility") == "stable" and operation.get("method") == method
            and operation.get("operationId") == identity and isinstance(path, str) and path.isascii()
            and hashlib.sha256(path.encode("ascii")).hexdigest() == digest)


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).digest()


@dataclass(frozen=True, repr=False)
class Identity:
    instance: uuid.UUID
    session: bytes
    principal: bytes
    role: bytes
    scopes: tuple[bytes, ...]
    lifetime: tuple[bytes, bytes]


def _label(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and not re.search(
        r"[\s\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)


def _time(value):
    # Match the Engine DateTimeOffset wire shape. fromisoformat alone normalizes
    # impossible offsets and accepts missing components.
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?"
            r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))", value):
        raise ValueError
    return datetime.fromisoformat(value)


def observe(slot, reply):
    """Reduce one fresh WhoAmI response to opaque, action-local comparison values."""
    try:
        principal, session, role = reply["principal"], reply["sessionId"], reply["role"]
        scopes, raw_instance = reply["scopes"], reply["instanceId"]
        if (not all(_label(value) for value in (principal, session, role, raw_instance))
                or not isinstance(scopes, list) or not scopes or not all(map(_label, scopes))
                or len(set(scopes)) != len(scopes)):
            return None
        # Older DTOs allow no instance binding. This mode requires the host's
        # instance ID because it compares independently issued sessions.
        instance = uuid.UUID(raw_instance)
        if not instance.int or str(instance) != raw_instance.lower():
            return None
        now = datetime.now(timezone.utc)
        issued = _time(reply["issuedAtUtc"])
        if not issued <= now < _time(reply["expiresAtUtc"]):
            return None
        if reply.get("lastUsedAtUtc") is not None and not issued <= _time(reply["lastUsedAtUtc"]) <= now:
            return None
        if slot == "inspect":
            if (principal.casefold() in _RESERVED_PRINCIPALS or role.casefold() in _RESERVED_ROLES
                    or "media-artifact.read" not in scopes
                    or any(scope.casefold() in _MEDICAL_SCOPES for scope in scopes)):
                return None
        else:
            expected_principal, expected_role, scope = _READERS[slot]
            if principal != expected_principal or role != expected_role or scopes != [scope]:
                return None
        # Keep the full wire precision, including the optional seventh digit.
        return Identity(instance, _digest(session), _digest(principal), _digest(role),
                        tuple(sorted(map(_digest, scopes))),
                        (_digest(reply["issuedAtUtc"]), _digest(reply["expiresAtUtc"])))
    except (ValueError, KeyError, OverflowError):
        return None


class ReaderBindings:
    """Compare before/after observations within this read only, never across account changes."""

    def __init__(self):
        self._observed = {}

    def matches(self, slot, observation):
        if not isinstance(observation, Identity):
            return False
        if slot in self._observed:
            return self._observed[slot] == observation
        if any(previous.instance != observation.instance or previous.session == observation.session
               or previous.principal == observation.principal for previous in self._observed.values()):
            return False
        self._observed[slot] = observation
        return True
