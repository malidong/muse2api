"""Persist dashboard overrides for the browser driver's timeout settings."""

import logging
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..config import Settings
from ..core.atomic import write_atomic_text

log = logging.getLogger(__name__)

PositiveSeconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
_FILENAME = "browser-timeouts.json"


class BrowserTimeouts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    browser_evaluate_timeout: PositiveSeconds
    first_token_timeout: PositiveSeconds

    def apply(self, settings: Settings) -> None:
        settings.browser_evaluate_timeout = self.browser_evaluate_timeout
        settings.first_token_timeout = self.first_token_timeout

    def save(self, settings: Settings) -> None:
        write_atomic_text(settings.data_dir / _FILENAME, self.model_dump_json())

    @classmethod
    def restore(cls, settings: Settings) -> None:
        try:
            policy = cls.model_validate_json((settings.data_dir / _FILENAME).read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("Could not load saved browser timeouts. Using the configured defaults.", exc_info=True)
            return
        policy.apply(settings)
