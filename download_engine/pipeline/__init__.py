"""Modular five-stage download resolution pipeline for INFOJOY."""

from download_engine.pipeline.console_logger import format_pipeline_status_block, redact_sensitive
from download_engine.pipeline.movie_metadata import MovieMetadata, extract_movie_fields_from_meta
from download_engine.pipeline.pipeline_manager import PipelineExecutionResult, PipelineManager
from download_engine.pipeline.stage_1 import SourcePageStage
from download_engine.pipeline.stage_2 import QualityPageStage
from download_engine.pipeline.stage_3 import DownloadPageStage
from download_engine.pipeline.stage_4 import ResourceReferenceStage
from download_engine.pipeline.stage_5 import MediaValidationStage, ProviderAdapter
from download_engine.pipeline.stage_base import PipelineStage, StageResult

__all__ = [
    "PipelineManager",
    "PipelineExecutionResult",
    "PipelineStage",
    "StageResult",
    "SourcePageStage",
    "QualityPageStage",
    "DownloadPageStage",
    "ResourceReferenceStage",
    "MediaValidationStage",
    "ProviderAdapter",
    "MovieMetadata",
    "extract_movie_fields_from_meta",
    "format_pipeline_status_block",
    "redact_sensitive",
]
