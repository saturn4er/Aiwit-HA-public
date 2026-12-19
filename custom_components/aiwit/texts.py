"""Translated texts for what Home Assistant does not translate itself."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN


async def async_text(
    hass: HomeAssistant, category: str, key: str, **placeholders: str
) -> str:
    """Return a text of the translations in the language of Home Assistant."""
    texts = await async_get_translations(
        hass, hass.config.language, category, {DOMAIN}
    )
    text = texts.get(f"component.{DOMAIN}.{category}.{key}", key)
    return text.format(**placeholders) if placeholders else text
