"""Safe, structured console status formatter for INFOJOY pipeline runs."""

from __future__ import annotations

import re
from typing import Any

from download_engine.pipeline.movie_metadata import MovieMetadata

_SENSITIVE_PARAM_RE = re.compile(
    r"([?&](?:token|t|sig|signature|auth|authorization|cookie|key|secret|password)=)[^&\s]+",
    re.IGNORECASE,
)


def redact_sensitive(text: str) -> str:
    """Redact tokens, cookies, auth headers, and sensitive query parameters."""
    if not text:
        return ""
    cleaned = _SENSITIVE_PARAM_RE.sub(r"\1[REDACTED]", str(text))
    return cleaned


def format_pipeline_status_block(
    movie: MovieMetadata,
    stages: list[dict[str, Any]],
    *,
    reference_id: str | None = None,
) -> str:
    """Render a human-readable pipeline status block with 'Unknown' for missing values."""
    def _val(v: Any) -> str:
        if v is None or v == "" or v == []:
            return "Unknown"
        if isinstance(v, list):
            return ", ".join(str(x) for x in v)
        return redact_sensitive(str(v))

    size_str = f"{movie.file_size} bytes" if movie.file_size is not None else "Unknown"
    rating_val = movie.rating or movie.imdb_rating or movie.tmdb_rating

    lines = [
        "=" * 50,
        "INFOJOY DOWNLOAD PIPELINE",
        "=" * 50,
        "",
        "MOVIE INFORMATION",
        f"Movie Name       : {_val(movie.name)}",
        f"Original Name    : {_val(movie.original_name)}",
        f"Release Year     : {_val(movie.year)}",
        f"Language         : {_val(movie.language)}",
        f"Genre            : {_val(movie.genre)}",
        f"Quality          : {_val(movie.quality)}",
        f"Resolution       : {_val(movie.resolution)}",
        f"Rating           : {_val(rating_val)}",
        f"File Format      : {_val(movie.file_format)}",
        f"File Size        : {size_str}",
        "",
        "PIPELINE STATUS",
    ]
    for st in stages:
        num = st.get("stage")
        state = str(st.get("status") or "queued").capitalize()
        lines.append(f"Stage {num:<11}: {state}")
        if num == 4 and reference_id:
            lines.append(f"Reference ID      : {redact_sensitive(reference_id)}")

    lines.append("")
    lines.append("=" * 50)
    return "\n".join(lines)
