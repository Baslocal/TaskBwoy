"""M4 observation sanitizer: caps, Coordinator-derived password masking,
script/style exclusion, field bounds, and screenshot handling.

Authority (``covering_target_ref``) is no longer a sanitizer concern — it is
decided transactionally against the CURRENT authorizations in
``ObservationStore.promote_running`` and is tested in ``test_m4_observations``.
"""

from __future__ import annotations

import base64

import pytest

from app.observations import (
    MAX_ATTR_CHARS,
    MAX_ELEMENTS,
    MAX_SCREENSHOT_BYTES,
    MAX_TAG_CHARS,
    MAX_TEXT_CHARS,
    MAX_TYPE_CHARS,
    MAX_URL_CHARS,
    ObservationSanitizationError,
    ObservationSanitizer,
    RawObservation,
)

SENTINEL = "s3cr3t-P@ssw0rd-sentinel"


def _raw(**kw: object) -> RawObservation:
    base: dict[str, object] = {"url": "https://example.com/", "title": "T", "text": "body"}
    base.update(kw)
    return RawObservation.model_validate(base)


def test_text_capped() -> None:
    s = ObservationSanitizer()
    res = s.sanitize(_raw(text="A" * (MAX_TEXT_CHARS + 500)))
    assert len(res.observation.text) == MAX_TEXT_CHARS
    assert res.observation.text_truncated is True


def test_elements_capped() -> None:
    s = ObservationSanitizer()
    els = [{"ref": f"e{i}", "tag": "a", "text": "x", "href": "/", "is_password": False}
           for i in range(MAX_ELEMENTS + 50)]
    res = s.sanitize(_raw(elements=els))
    assert len(res.observation.elements) == MAX_ELEMENTS
    assert res.observation.elements_truncated is True
    assert res.observation.element_count == MAX_ELEMENTS


def test_password_value_masked_and_absent() -> None:
    s = ObservationSanitizer()
    els = [{"ref": "e1", "tag": "input", "type": "password", "name": "pw",
            "value": SENTINEL, "is_password": True}]
    res = s.sanitize(_raw(elements=els))
    el = res.observation.elements[0]
    assert el.is_password is True
    assert el.value is None  # the password value never survives sanitization
    assert SENTINEL not in res.observation.model_dump_json()


def test_password_derived_despite_false_runner_flag() -> None:
    """Section 3: the Coordinator DERIVES password classification and must not
    trust an untrusted runner's is_password=false to leak a password value."""
    s = ObservationSanitizer()
    # Hostile/malformed runner observation: type=password but is_password=false,
    # with an uppercased tag/type to also exercise normalization.
    els = [{"ref": "e1", "tag": "INPUT", "type": "Password", "name": "pw",
            "value": SENTINEL, "is_password": False}]
    res = s.sanitize(_raw(elements=els))
    el = res.observation.elements[0]
    assert el.is_password is True   # derived by the Coordinator
    assert el.value is None         # masked despite the false flag
    assert SENTINEL not in res.observation.model_dump_json()
    # and absent from the exact serialized form that is persisted
    import json
    assert SENTINEL not in json.dumps(res.observation.model_dump(), separators=(",", ":"))


def test_script_style_excluded() -> None:
    s = ObservationSanitizer()
    els = [
        {"ref": "e1", "tag": "script", "text": "evil()", "is_password": False},
        {"ref": "e2", "tag": "style", "text": ".x{}", "is_password": False},
        {"ref": "e3", "tag": "button", "text": "ok", "is_password": False},
    ]
    res = s.sanitize(_raw(elements=els))
    assert [e.tag for e in res.observation.elements] == ["button"]


def test_oversized_url_rejected() -> None:
    """Section 4: the authority-critical final URL is never truncated; an
    implausibly long URL fails sanitization truthfully."""
    s = ObservationSanitizer()
    long_url = "https://example.com/" + "a" * MAX_URL_CHARS
    with pytest.raises(ObservationSanitizationError):
        s.sanitize(_raw(url=long_url))
    # a URL exactly at the bound is accepted
    at_bound = "https://e.test/" + "a" * (MAX_URL_CHARS - len("https://e.test/"))
    assert len(at_bound) == MAX_URL_CHARS
    assert s.sanitize(_raw(url=at_bound)).observation.url == at_bound


def test_malformed_ref_dropped() -> None:
    """Section 4: element refs are strictly validated; an oversized/garbage ref
    (which could never be actioned) is dropped rather than stored unbounded."""
    s = ObservationSanitizer()
    els = [
        {"ref": "x" * 5000, "tag": "a", "text": "huge", "is_password": False},
        {"ref": "has space", "tag": "a", "text": "bad", "is_password": False},
        {"ref": "", "tag": "a", "text": "empty", "is_password": False},
        {"ref": "o1-e1", "tag": "a", "text": "ok", "is_password": False},
    ]
    res = s.sanitize(_raw(elements=els))
    assert [e.ref for e in res.observation.elements] == ["o1-e1"]


def test_nonpassword_field_value_is_masked() -> None:
    """Credential opacity (docs/02 Invariant 6): a NON-password input's live value
    (e.g. a filled username/secret_text credential) must never survive sanitization
    into the persisted/model-facing observation — regression for the M8 finding that
    a filled username field value was captured into observations.sanitized_json."""
    s = ObservationSanitizer()
    els = [{"ref": "e1", "tag": "input", "type": "text", "name": "user",
            "value": SENTINEL, "is_password": False}]
    res = s.sanitize(_raw(elements=els))
    el = res.observation.elements[0]
    assert el.is_password is False
    assert el.value is None  # masked despite not being a password field
    import json as _json
    assert SENTINEL not in _json.dumps(res.observation.model_dump(), separators=(",", ":"))


def test_tag_type_and_attrs_bounded() -> None:
    """Section 4: tag, type, and attribute strings are all bounded."""
    s = ObservationSanitizer()
    els = [{"ref": "o1-e1", "tag": "a" * 5000, "type": "t" * 5000,
            "name": "n" * 5000, "href": "h" * 5000, "value": "v" * 5000,
            "text": "z" * 5000, "is_password": False}]
    res = s.sanitize(_raw(elements=els))
    el = res.observation.elements[0]
    assert len(el.tag) <= MAX_TAG_CHARS
    assert el.type is not None and len(el.type) <= MAX_TYPE_CHARS
    assert el.name is not None and len(el.name) <= MAX_ATTR_CHARS
    assert el.href is not None and len(el.href) <= MAX_ATTR_CHARS
    assert el.value is None  # field values are never emitted (credential opacity)


def test_screenshot_within_cap_decoded() -> None:
    s = ObservationSanitizer()
    data = b"\x89PNG" + b"z" * 50
    res = s.sanitize(_raw(screenshot_b64=base64.b64encode(data).decode()))
    assert res.screenshot_bytes == data
    assert res.observation.has_screenshot is True
    assert res.screenshot_rejected is False


def test_screenshot_over_cap_rejected() -> None:
    s = ObservationSanitizer()
    big = base64.b64encode(b"x" * (MAX_SCREENSHOT_BYTES + 10)).decode()
    res = s.sanitize(_raw(screenshot_b64=big))
    assert res.screenshot_bytes is None
    assert res.screenshot_rejected is True
    assert res.observation.has_screenshot is False


def test_screenshot_never_in_sanitized_json() -> None:
    s = ObservationSanitizer()
    data = base64.b64encode(b"\x89PNG" + b"q" * 100).decode()
    res = s.sanitize(_raw(screenshot_b64=data))
    assert data not in res.observation.model_dump_json()
    assert "screenshot_b64" not in res.observation.model_dump()


def test_element_href_urls_resolution() -> None:
    """The sanitizer resolves each element href (relative → absolute against the
    page URL) into a classification URL; non-http(s)/absent → None. Authorization
    matching itself happens later (promote_running), tested in test_m4_observations."""
    s = ObservationSanitizer()
    els = [
        {"ref": "o1-e1", "tag": "a", "href": "/rel", "is_password": False},
        {"ref": "o1-e2", "tag": "a", "href": "https://x.test/p", "is_password": False},
        {"ref": "o1-e3", "tag": "a", "href": "mailto:a@b.c", "is_password": False},
        {"ref": "o1-e4", "tag": "button", "is_password": False},  # no href
    ]
    res = s.sanitize(_raw(url="https://example.com/base/", elements=els))
    assert res.element_href_urls == [
        "https://example.com/rel", "https://x.test/p", None, None]
    # index-aligned with the kept elements
    assert len(res.element_href_urls) == len(res.observation.elements)
