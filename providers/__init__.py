"""Unified modular movie provider architecture for INFOJOY."""

from providers.base_provider import (
    BaseContentProvider,
    ProviderCache,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from providers.metadata_normalizer import (
    deduplicate_media_items,
    normalize_movie,
    normalize_quality_options,
    paginate_items,
    slugify,
)
from providers.movie_provider import TMDBMovieEnricher
from providers.provider_registry import ProviderRegistry, get_registry

__all__ = [
    "BaseContentProvider",
    "ProviderCache",
    "ProviderError",
    "ProviderRegistry",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "TMDBMovieEnricher",
    "deduplicate_media_items",
    "get_registry",
    "normalize_movie",
    "normalize_quality_options",
    "paginate_items",
    "slugify",
]
