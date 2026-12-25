"""Targeted unit tests for Wave D1 F841 behavioral fixes in PlaywrightAutofillEngine."""

from unittest.mock import AsyncMock

import pytest

from app.services.playwright_autofill_engine import PlaywrightAutofillEngine


class _FakeLocator:
    def __init__(self, meta: dict[str, str] | None = None, text: str = "", count_val: int = 1):
        self._meta = meta or {"tag": "input", "type": "text", "role": "", "label": ""}
        self._text = text
        self._count = count_val
        self.filled_values: list[str] = []
        self.typed_values: list[str] = []
        self.clicked = False
        self.pressed: list[str] = []

    @property
    def first(self) -> "_FakeLocator":
        return self

    async def count(self) -> int:
        return self._count

    async def inner_text(self) -> str:
        return self._text

    async def evaluate(self, script: str):
        if "tagName" in script:
            return self._meta
        return None

    async def scroll_into_view_if_needed(self, timeout: int = 3000) -> None:
        return None

    async def fill(self, value: str) -> None:
        self.filled_values.append(value)

    async def focus(self) -> None:
        return None

    async def press_sequentially(self, text: str, delay: int = 40) -> None:
        self.typed_values.append(text)

    async def click(self) -> None:
        self.clicked = True

    async def press(self, key: str) -> None:
        self.pressed.append(key)

    async def get_attribute(self, name: str):
        return None

    async def all(self) -> list:
        return []


class _FakeTarget:
    def __init__(self, locators: dict[str, _FakeLocator]):
        self._locators = locators
        self.selectors_seen: list[str] = []

    def locator(self, selector: str) -> _FakeLocator:
        self.selectors_seen.append(selector)
        for key, loc in self._locators.items():
            if key in selector:
                return loc
        return _FakeLocator(count_val=0)


class _FakePage:
    def __init__(self):
        self.keyboard = AsyncMock()

    async def wait_for_timeout(self, ms: int) -> None:
        return None


@pytest.mark.asyncio
async def test_greenhouse_country_code_uses_target_country_code():
    engine = PlaywrightAutofillEngine()
    country_input = _FakeLocator(
        meta={"tag": "input", "type": "text", "role": "", "label": "country"}
    )
    country_container = _FakeLocator(text="United Kingdom (+44)")
    country_option = _FakeLocator()
    phone_input = _FakeLocator(
        meta={"tag": "input", "type": "tel", "role": "", "label": "phone"}
    )
    target = _FakeTarget(
        {
            "input#country": country_input,
            ".phone-input__country": country_container,
            "div[id*='-option-']:has-text('+1')": country_option,
            "#phone": phone_input,
        }
    )
    page = _FakePage()

    filled, _skipped, _review, _attached = await engine._populate_form(
        page=page,
        target=target,
        ats_type="greenhouse",
        safe_facts={
            "phone_country_code": "+1",
            "phone": "+1 4155550199",
        },
        pdf_path="/tmp/unused.pdf",
    )

    assert country_input.typed_values == ["+1"]
    assert country_option.clicked is True
    assert "phone" in filled
    assert phone_input.filled_values == ["4155550199"]


@pytest.mark.asyncio
async def test_forbidden_regex_blocks_submit_action_controls_but_allows_text_inputs():
    engine = PlaywrightAutofillEngine()
    forbidden_control = _FakeLocator(
        meta={
            "tag": "div",
            "type": "",
            "role": "button",
            "label": "Submit Application",
        }
    )
    safe_text_input = _FakeLocator(
        meta={
            "tag": "input",
            "type": "text",
            "role": "",
            "label": "why_apply first_name",
        }
    )
    target_blocked = _FakeTarget({"#first_name": forbidden_control})
    target_allowed = _FakeTarget({"#first_name": safe_text_input})
    page = _FakePage()

    filled_blocked, _, _, _ = await engine._populate_form(
        page=page,
        target=target_blocked,
        ats_type="greenhouse",
        safe_facts={"first_name": "Ada"},
        pdf_path="/tmp/unused.pdf",
    )
    assert "first_name" not in filled_blocked
    assert forbidden_control.filled_values == []

    filled_allowed, _, _, _ = await engine._populate_form(
        page=page,
        target=target_allowed,
        ats_type="greenhouse",
        safe_facts={"first_name": "Ada"},
        pdf_path="/tmp/unused.pdf",
    )
    assert "first_name" in filled_allowed
    assert safe_text_input.filled_values == ["Ada"]
