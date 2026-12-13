"""Persist the dashboard override for the global browser request limit."""

import logging
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..core.atomic import write_atomic_text

log = logging.getLogger(__name__)


class BrowserConcurrency(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: Annotated[int, Field(strict=True, ge=0, le=9_007_199_254_740_991)]

    @classmethod
    def load(cls, data_dir: Path, default: int) -> int:
        try:
            return cls.model_validate_json((data_dir / "browser-concurrency.json").read_bytes()).limit
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            log.warning("Could not load the saved browser concurrency limit. Using the configured default.",
                        exc_info=True)
            return default

    def save(self, data_dir: Path) -> None:
        write_atomic_text(data_dir / "browser-concurrency.json", self.model_dump_json())
