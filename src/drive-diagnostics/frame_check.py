"""One opt-in transport check against Engine's published DICOM frame contract.

The Engine owns ISO access, decoding and authorization. This observer keeps the
catalog selection private to one request and projects no media or identifiers.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import unicodedata
from typing import Callable


MAX_FRAME_BYTES = 12 * 1024 * 1024
MAX_REQUEST_BYTES = 8192
_MAX_PIXELS = 8 * 1024 * 1024
_SOP = "1.2.840.10008.5.1.4.1.1.7"
_SYNTAX = "1.2.840.10008.1.2.1"
_PROFILE = "dicom-part10-evrle-sc-uint8-mono2-single-frame-v1"
_UIDS = ("studyInstanceUid", "seriesInstanceUid", "sopInstanceUid")
_PIXELS = re.compile(rb'"pixels"\s*:\s*"([A-Za-z0-9+/=]+)"')


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError()
        value[key] = item
    return value


def _invalid_number(_):
    raise ValueError()


def _control(text: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in text)


class FrameCheck:
    def __init__(self, tenant: str, artifact: str, revision: int, digest: str):
        self._source = {"tenantId": tenant, "artifactId": artifact, "revision": revision, "sha256": digest}
        self._generation = secrets.randbelow(2**63 - 1) + 1
        self._metadata = None

    def select(self, catalog: dict) -> None:
        """Called only after full catalog accounting. Never substitute a different member on refusal."""
        self._metadata = None
        instance = min(catalog["inspection"]["discoveredInstances"], key=lambda row: row["path"].encode("utf-8"))
        path = instance["path"]
        entry = next(row for row in catalog["inventory"]["entries"] if row["path"] == path)
        modality = instance.get("reportedModality")
        frames = instance.get("reportedNumberOfFrames")
        if (entry["length"] <= 0 or len(path.encode("utf-8")) > 1024 or _control(path)
                or "\\" in path or ":" in path or any(p in ("", ".", "..") for p in path.split("/"))
                or instance.get("sopClassUid") != _SOP or instance.get("transferSyntaxUid") != _SYNTAX
                or (frames is not None and (type(frames) is not int or frames != 1))
                or (modality is not None and (not isinstance(modality, str) or _control(modality)
                                               or len(modality.encode("utf-16-le")) > 64))):
            return
        # Frame V1 freezes the metadata projection and uses numeric Verified (0).
        self._metadata = {k: instance[k] for k in ("path", "sha256", *_UIDS)}
        self._metadata.update(disposition=0, sopClassUid=_SOP, transferSyntaxUid=_SYNTAX, reportedModality=modality)

    def close(self) -> None:
        """Drop selection and binding on every exit, even if no frame reply arrived."""
        self._metadata = None
        self._source.clear()

    def request(self) -> dict | None:
        if self._metadata is None:
            return None
        return {"revision": self._source["revision"], "sourceSha256": self._source["sha256"],
                "memberPath": self._metadata["path"], "selectionGeneration": self._generation}

    def verify(self, wire: bytearray, remaining: Callable[[], float]) -> bool:
        """Check correspondence before processing samples. Drop every temporary at return."""
        if self._metadata is None or len(wire) > MAX_FRAME_BYTES:
            return False
        try:
            # Only the canonical base64 string may be large. Strip it before
            # JSON parsing so an oversized descriptor cannot amplify allocations.
            match = _PIXELS.search(wire)
            if not match:
                return False
            start, end = match.span(1)
            if len(wire) - (end - start) > 32768:
                return False
            envelope = json.loads((wire[:start] + wire[end:]).decode("utf-8"), object_pairs_hook=_unique,
                                  parse_constant=_invalid_number, parse_float=_invalid_number)
            descriptor = envelope["descriptor"]
            if not isinstance(descriptor["metadata"], dict):
                return False
            descriptor["metadata"].setdefault("reportedModality", None)
            frame = descriptor["frame"]
            width, height = frame["width"], frame["height"]
            if type(width) is not int or type(height) is not int or width < 1 or height < 1:
                return False
            count = width * height
            if count > _MAX_PIXELS or end - start != 4 * ((count + 2) // 3):
                return False
            metadata = self._metadata
            selection = {"memberPath": metadata["path"], "memberSha256": metadata["sha256"],
                         "frameIndex": 0, **{key: metadata[key] for key in _UIDS}}
            expected = {"contractVersion": "dicom-verified-local-frame-delivery-v1", "pixels": "",
                        "descriptor": {"schemaVersion": 1, "source": self._source, "metadata": metadata,
                                       "selectionGeneration": self._generation,
                                       "frame": {"schemaVersion": 1, "profileId": _PROFILE, "selection": selection,
                                                 "sopClassUid": _SOP, "transferSyntaxUid": _SYNTAX,
                                                 "width": width, "height": height, "rowStrideBytes": width,
                                                 "pixelByteCount": count, "pixelSha256": frame["pixelSha256"]}}}
            # Closed shape, including numeric types. Python equality alone
            # would allow false for frameIndex and true for schemaVersion.
            if (not re.fullmatch(r"[0-9a-f]{64}", frame["pixelSha256"])
                    or json.dumps(envelope, sort_keys=True) != json.dumps(expected, sort_keys=True)):
                return False
            digest = hashlib.sha256()
            decoded = 0
            for offset in range(start, end, 65536):
                remaining()
                block = wire[offset:min(offset + 65536, end)]
                pixels = base64.b64decode(block, validate=True)
                # Padding inside a multi-block string can pass per-block
                # decoding and still produce the expected length and digest.
                if (offset + len(block) < end and block.endswith(b"=")) or base64.b64encode(pixels) != block:
                    return False
                digest.update(pixels)
                decoded += len(pixels)
            remaining()
            return decoded == count and digest.hexdigest() == frame["pixelSha256"]
        except (ValueError, KeyError, TypeError, RecursionError, IndexError):
            return False
