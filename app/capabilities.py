"""Known media capabilities and pure helpers for declaring and negotiating them."""

MEDIA_IN_IMAGE = "media.in.image"
MEDIA_IN_AUDIO = "media.in.audio"
MEDIA_DESCRIBE = "media.describe"
MEDIA_OUT_TTS = "media.out.tts"
MEDIA_OUT_IMAGE = "media.out.image"
ALL_CAPABILITIES: frozenset[str] = frozenset({
    MEDIA_IN_IMAGE, MEDIA_IN_AUDIO, MEDIA_DESCRIBE, MEDIA_OUT_TTS, MEDIA_OUT_IMAGE,
})
MEDIA_STRIPPED_NOTICE = "[图片未能查看]"


def negotiate(*sets: frozenset[str]) -> frozenset[str]:
    """Return known capabilities supported by every participant."""
    if not sets:
        return frozenset()
    return ALL_CAPABILITIES.intersection(*(frozenset(supported) for supported in sets))


def declared_capabilities(cfg) -> frozenset[str]:
    """Return input capabilities enabled by both media and model settings."""
    media = getattr(cfg, "media", None)
    if not getattr(media, "enabled", False):
        return frozenset()
    input_ = getattr(media, "input", ())
    main_input = getattr(getattr(cfg, "models", None), "main_chat_input", ())
    allowed = set(input_) & set(main_input)
    return frozenset(
        capability for modality, capability in (("image", MEDIA_IN_IMAGE), ("audio", MEDIA_IN_AUDIO))
        if modality in allowed
    )
